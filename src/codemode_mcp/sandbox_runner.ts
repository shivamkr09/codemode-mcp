// Sandbox worker: runs model-written Python inside Pyodide (WebAssembly) under Deno.
//
// The host launches this with no network, env, write, run, ffi or sys permissions (read
// access is limited to Deno's npm cache so Pyodide can load). The only way out of the
// sandbox is this line-delimited JSON protocol on stdin/stdout:
//
//   host -> sandbox  {"type":"install","specs":[...]}                 (tool stubs, once)
//   host -> sandbox  {"type":"exec","id":..,"code":..}
//   sandbox -> host  {"type":"call","exec_id":..,"call_id":..,"server":..,"tool":..,"args":{..}}
//   host -> sandbox  {"type":"call_result","call_id":..,"ok":true,"value":..} | {..,"ok":false,"error":".."}
//   sandbox -> host  {"type":"done","id":..,"ok":..,"stdout":..,"result":..,"error":..}
import { loadPyodide } from "npm:pyodide@314.0.8";

const D = (globalThis as any).Deno;
const stdout = D.stdout;
const stdinReadable: ReadableStream<Uint8Array> = D.stdin.readable;
const encoder = new TextEncoder();
function send(msg: unknown) {
  const data = encoder.encode(JSON.stringify(msg) + "\n");
  let off = 0;
  while (off < data.length) off += stdout.writeSync(data.subarray(off));
}

const pending = new Map<number, { resolve: (v: string) => void; reject: (e: Error) => void }>();
let nextCallId = 1;
let currentExec: string | null = null;
let outBuf: string[] = [];

// Memory cap. Python's heap is WebAssembly memory, which V8's heap flags do not limit, so refuse
// to grow it past the limit the host passed as the first argument. Emscripten treats a failed
// grow as "out of memory" and Python raises MemoryError. The host also watches the process size.
const limitMb = Number(D.args?.[0] ?? 0);
if (limitMb > 0) {
  const limit = limitMb * 1024 * 1024;
  const grow = WebAssembly.Memory.prototype.grow;
  Object.defineProperty(WebAssembly.Memory.prototype, "grow", {
    value: function (this: WebAssembly.Memory, delta: number) {
      if (this.buffer.byteLength + delta * 65536 > limit) throw new RangeError("sandbox memory limit reached");
      return grow.call(this, delta);
    },
    writable: false,
    configurable: false,
  });
}

const pyodide = await loadPyodide({
  stdout: (s: string) => outBuf.push(s),
  stderr: (s: string) => outBuf.push(s),
});

const bridge = (server: string, tool: string, argsJson: string) => {
  if (currentExec === null) return Promise.reject(new Error("no active execution"));
  const call_id = nextCallId++;
  return new Promise<string>((resolve, reject) => {
    pending.set(call_id, { resolve, reject });
    send({ type: "call", exec_id: currentExec, call_id, server, tool, args: JSON.parse(argsJson) });
  });
};

// Defence in depth: Python can reach JS globals through the `js` module, so remove Deno's
// API surface (Deno's permission flags are the primary barrier) and pass the bridge in
// directly instead of exposing it as a global.
for (const name of ["Deno", "fetch", "WebSocket", "XMLHttpRequest", "EventSource", "Worker"]) {
  try {
    delete (globalThis as any)[name];
  } catch { /* non-configurable */ }
  try {
    Object.defineProperty(globalThis, name, { value: undefined, configurable: false, writable: false });
  } catch { /* ignore */ }
}

pyodide.runPython(`
import ast, inspect, json, sys

for _m in ("pyodide.http", "pyodide_js", "micropip"):
    sys.modules.pop(_m, None)

class ToolError(Exception):
    """Raised inside sandboxed code when an upstream tool call fails."""

_bridge = None

async def _codemode_call(server, tool, args):
    try:
        raw = await _bridge(server, tool, json.dumps(args, default=str))
    except Exception as e:
        msg = str(e)
        for prefix in ("Error: ", "JsException: "):
            if msg.startswith(prefix):
                msg = msg[len(prefix):]
        raise ToolError(f"{server}.{tool}: {msg}") from None
    return json.loads(raw)

class _Namespace:
    def __init__(self, name, funcs):
        self.__dict__.update(funcs)
        self._name = name
    def __repr__(self):
        return f"<tools of server {self._name!r}: {', '.join(k for k in self.__dict__ if not k.startswith('_'))}>"
    def __getattr__(self, item):
        raise AttributeError(f"server {self._name!r} has no tool {item!r}; use search_tools to find tool names")

_MISSING = object()

def _make_tool(spec):
    server, tool, params = spec["server"], spec["tool"], spec["params"]
    py_to_orig = {py: orig for py, orig, _ in params}
    order = [py for py, _, _ in params]
    required = [py for py, _, req in params if req]
    qual = f"{spec['py_server']}.{spec['py_name']}"

    async def call(*args, **kwargs):
        if len(args) > len(order):
            raise TypeError(f"{qual}() takes at most {len(order)} positional arguments")
        given = dict(zip(order, args))
        for k, v in kwargs.items():
            if k in given:
                raise TypeError(f"{qual}() got multiple values for argument {k!r}")
            given[k] = v
        missing = [r for r in required if given.get(r, _MISSING) is _MISSING]
        if missing:
            raise TypeError(f"{qual}() missing required argument(s): {', '.join(missing)}")
        payload = {py_to_orig.get(k, k): v for k, v in given.items() if v is not None or k in required}
        return await _codemode_call(server, tool, payload)

    call.__name__ = spec["py_name"]
    call.__qualname__ = qual
    call.__doc__ = spec.get("doc") or None
    return call

_servers = {}

def _codemode_install(specs_json):
    global _servers
    grouped = {}
    for spec in json.loads(specs_json):
        grouped.setdefault(spec["py_server"], {})[spec["py_name"]] = _make_tool(spec)
    _servers = grouped

_SENTINEL = object()
_persistent_ns = None

class _Resources:
    """Read MCP resources exposed by the upstream servers."""
    async def list(self, server=None):
        return await _codemode_call("__codemode__", "list_resources", {"server": server})
    async def read(self, uri, server=None):
        return await _codemode_call("__codemode__", "read_resource", {"uri": uri, "server": server})
    def __repr__(self):
        return "<resources: await resources.list(server=None), await resources.read(uri, server=None)>"

def _fresh_ns():
    ns = {"ToolError": ToolError, "__name__": "__main__", "resources": _Resources()}
    for name, funcs in _servers.items():
        ns[name] = _Namespace(name, funcs)
    return ns

def _codemode_reset():
    global _persistent_ns
    _persistent_ns = None

async def _codemode_run(code, persist=False):
    """Run model code; a trailing expression becomes the result."""
    global _persistent_ns
    if persist:
        if _persistent_ns is None:
            _persistent_ns = _fresh_ns()
        ns = _persistent_ns
        ns.pop("__codemode_result__", None)
    else:
        ns = _fresh_ns()
    tree = ast.parse(code, "<code>", "exec")
    if tree.body and isinstance(tree.body[-1], ast.Expr):
        last = tree.body[-1]
        tree.body[-1] = ast.Assign(targets=[ast.Name("__codemode_result__", ast.Store())], value=last.value)
        ast.fix_missing_locations(tree)
    compiled = compile(tree, "<code>", "exec", flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT)
    ret = eval(compiled, ns)
    if inspect.iscoroutine(ret):
        await ret
    value = ns.get("__codemode_result__", _SENTINEL)
    if value is _SENTINEL or value is None:
        return None
    try:
        return json.dumps(value, default=str, ensure_ascii=False)
    except Exception:
        return json.dumps(repr(value))
`);

pyodide.globals.set("_bridge", bridge);
const runPy = pyodide.globals.get("_codemode_run");
const installPy = pyodide.globals.get("_codemode_install");
const resetPy = pyodide.globals.get("_codemode_reset");

function cleanError(e: unknown): string {
  let err = String((e as Error)?.message ?? e);
  const idx = err.indexOf('File "<code>"');
  if (idx >= 0) err = "Traceback (most recent call last):\n  " + err.slice(idx);
  return err.trim();
}

async function runExec(msg: { id: string; code: string; persist?: boolean }) {
  currentExec = msg.id;
  outBuf = [];
  try {
    const result = await runPy(msg.code, !!msg.persist);
    send({ type: "done", id: msg.id, ok: true, stdout: outBuf.join("\n"), result: result ?? null });
  } catch (e) {
    send({ type: "done", id: msg.id, ok: false, stdout: outBuf.join("\n"), error: cleanError(e) });
  } finally {
    currentExec = null;
    for (const [, p] of pending) p.reject(new Error("execution finished"));
    pending.clear();
  }
}

send({ type: "ready" });

const decoder = new TextDecoder();
let buf = "";
let queue: Promise<void> = Promise.resolve();
for await (const chunk of stdinReadable) {
  buf += decoder.decode(chunk, { stream: true });
  let nl: number;
  while ((nl = buf.indexOf("\n")) >= 0) {
    const line = buf.slice(0, nl).trim();
    buf = buf.slice(nl + 1);
    if (!line) continue;
    const msg = JSON.parse(line);
    if (msg.type === "install") {
      queue = queue.then(() => {
        try {
          installPy(JSON.stringify(msg.specs));
          send({ type: "installed", count: msg.specs.length });
        } catch (e) {
          send({ type: "installed", error: cleanError(e) });
        }
      });
    } else if (msg.type === "exec") {
      queue = queue.then(() => runExec(msg));
    } else if (msg.type === "reset") {
      queue = queue.then(() => {
        resetPy();
        send({ type: "reset_done" });
      });
    } else if (msg.type === "call_result") {
      const p = pending.get(msg.call_id);
      if (!p) continue;
      pending.delete(msg.call_id);
      if (msg.ok) p.resolve(JSON.stringify(msg.value ?? null));
      else p.reject(new Error(msg.error ?? "tool call failed"));
    }
  }
}
