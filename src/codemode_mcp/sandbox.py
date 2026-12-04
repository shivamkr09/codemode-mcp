"""Host side of the Deno + Pyodide sandbox."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import os
import shutil
import subprocess
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from importlib import resources
from pathlib import Path
from typing import Any

log = logging.getLogger("codemode_mcp")

ToolHandler = Callable[[str, str, dict[str, Any]], Awaitable[Any]]


class SandboxError(RuntimeError):
    pass


class _OverMemory(Exception):
    pass


@dataclass
class ToolCallRecord:
    server: str
    tool: str
    args: dict[str, Any]
    ok: bool
    error: str | None = None


@dataclass
class ExecResult:
    ok: bool
    stdout: str = ""
    result: Any = None
    has_result: bool = False
    error: str | None = None
    calls: list[ToolCallRecord] = field(default_factory=list)


def find_deno(explicit: str | None = None) -> str:
    candidates = [explicit, os.environ.get("CODEMODE_DENO")]
    for c in candidates:
        if c:
            return c
    try:
        import deno  # the `deno` wheel from PyPI ships the binary

        return deno.find_deno_bin()
    except Exception:  # pragma: no cover - fall back to PATH
        pass
    found = shutil.which("deno")
    if not found:
        raise SandboxError("Deno executable not found. Run `pip install deno` or set CODEMODE_DENO.")
    return found


def _npm_cache_dir(deno: str) -> str:
    out = subprocess.run([deno, "info", "--json"], capture_output=True, text=True, timeout=60, check=True)
    path = json.loads(out.stdout)["npmCache"]
    # Fresh machines have no cache yet; it must exist to be the working dir / read allow-list.
    os.makedirs(path, exist_ok=True)
    return path


def process_memory_mb(pid: int) -> float | None:
    """Resident memory of a process in MB, or None where it cannot be read."""
    try:
        if sys.platform.startswith("linux"):
            with open(f"/proc/{pid}/statm") as f:
                return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1048576
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                    (name, ctypes.c_size_t)
                    for name in (
                        "PeakWorkingSetSize",
                        "WorkingSetSize",
                        "QuotaPeakPagedPoolUsage",
                        "QuotaPagedPoolUsage",
                        "QuotaPeakNonPagedPoolUsage",
                        "QuotaNonPagedPoolUsage",
                        "PagefileUsage",
                        "PeakPagefileUsage",
                    )
                ]

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined]
            kernel32.OpenProcess.restype = wintypes.HANDLE
            handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
            if not handle:
                return None
            try:
                counters = Counters()
                counters.cb = ctypes.sizeof(counters)
                kernel32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD]
                if not kernel32.K32GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                    return None
                return counters.WorkingSetSize / 1048576
            finally:
                kernel32.CloseHandle(handle)
        out = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=5)
        return int(out.stdout.strip()) / 1024
    except Exception:  # noqa: BLE001 - never let the check itself break a run
        return None


def _runner_path() -> Path:
    return Path(str(resources.files("codemode_mcp").joinpath("sandbox_runner.ts")))


class DenoSandbox:
    """A warm Pyodide interpreter in a locked-down Deno process.

    Each ``execute`` gets a fresh Python namespace. If an execution exceeds its timeout or its
    memory limit the process is killed and transparently restarted on the next call.

    ``memory_mb`` is enforced twice. Inside the sandbox, Python's heap cannot grow past it (the
    script gets a ``MemoryError``). From outside, the whole process is killed if it grows more than
    ``RUNTIME_OVERHEAD_MB`` beyond it, which also covers memory taken outside Python's heap.
    """

    RUNTIME_OVERHEAD_MB = 384
    """What Deno and Pyodide themselves may use on top of ``memory_mb`` (about 180 MB at rest)."""
    MEMORY_CHECK_SECONDS = 0.5

    def __init__(self, *, deno_path: str | None = None, memory_mb: int = 512, startup_timeout: float = 120.0):
        self.deno = find_deno(deno_path)
        self.memory_mb = memory_mb
        self.startup_timeout = startup_timeout
        self._proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._specs: list[dict[str, Any]] = []
        self._ready: asyncio.Future[None] | None = None
        self._installed: asyncio.Future[dict[str, Any]] | None = None
        self._done: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._handler: ToolHandler | None = None
        self._records: list[ToolCallRecord] = []
        self._max_calls = 0
        self._current_exec: str | None = None
        self._call_tasks: set[asyncio.Task[None]] = set()
        self._ids = itertools.count(1)
        self._lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._npm_cache: str | None = None
        self._paused_total = 0.0
        self._pausing = 0

    def command(self) -> list[str]:
        if self._npm_cache is None:
            self._npm_cache = _npm_cache_dir(self.deno)
        return [
            self.deno,
            "run",
            "--quiet",
            "--no-prompt",
            "--no-config",
            "--no-lock",
            f"--allow-read={self._npm_cache}",
            "--deny-net",
            "--deny-env",
            "--deny-run",
            "--deny-write",
            "--deny-ffi",
            "--deny-sys",
            f"--v8-flags=--max-old-space-size={self.memory_mb}",
            str(_runner_path()),
            str(self.memory_mb),
        ]

    async def start(self, specs: list[dict[str, Any]] | None = None) -> None:
        if specs is not None:
            self._specs = specs
        if self._proc is not None and self._proc.returncode is None:
            return
        loop = asyncio.get_running_loop()
        cmd = await asyncio.to_thread(self.command)
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024,
            cwd=self._npm_cache,
        )
        self._ready = loop.create_future()
        self._reader = asyncio.create_task(self._read_loop(self._proc))
        self._stderr_task = asyncio.create_task(self._drain_stderr(self._proc))
        try:
            await asyncio.wait_for(asyncio.shield(self._ready), self.startup_timeout)
            self._installed = loop.create_future()
            await self._send({"type": "install", "specs": self._specs})
            installed = await asyncio.wait_for(asyncio.shield(self._installed), self.startup_timeout)
            if installed.get("error"):
                raise SandboxError(f"Failed to install tool stubs: {installed['error']}")
        except BaseException:
            await self._kill()
            raise

    async def _drain_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        chunks: list[str] = []
        while line := await proc.stderr.readline():
            text = line.decode(errors="replace").rstrip()
            chunks.append(text)
            log.debug("sandbox stderr: %s", text)
        self._last_stderr = "\n".join(chunks[-20:])

    async def _read_loop(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        try:
            while line := await proc.stdout.readline():
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    log.debug("sandbox noise: %r", line[:200])
                    continue
                kind = msg.get("type")
                if kind == "ready" and self._ready and not self._ready.done():
                    self._ready.set_result(None)
                elif kind == "installed" and self._installed and not self._installed.done():
                    self._installed.set_result(msg)
                elif kind == "call":
                    task = asyncio.create_task(self._handle_call(msg))
                    self._call_tasks.add(task)
                    task.add_done_callback(self._call_tasks.discard)
                elif kind == "done":
                    fut = self._done.get(msg.get("id"))
                    if fut and not fut.done():
                        fut.set_result(msg)
        finally:
            await proc.wait()
            stderr_task = self._stderr_task
            if stderr_task is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(stderr_task, 2)
            err = SandboxError(
                f"sandbox process exited (code {proc.returncode})"
                + (f": {getattr(self, '_last_stderr', '')[-2000:]}" if getattr(self, "_last_stderr", "") else "")
            )
            for fut in [self._ready, self._installed, *self._done.values()]:
                if fut is not None and not fut.done():
                    fut.set_exception(err)

    async def _handle_call(self, msg: dict[str, Any]) -> None:
        server, tool, args = msg.get("server", ""), msg.get("tool", ""), msg.get("args") or {}
        reply: dict[str, Any] = {"type": "call_result", "call_id": msg.get("call_id")}
        if msg.get("exec_id") != self._current_exec or self._handler is None:
            reply.update(ok=False, error="no active execution")
        elif len(self._records) >= self._max_calls:
            reply.update(ok=False, error=f"tool call limit ({self._max_calls}) reached for this execution")
        else:
            record = ToolCallRecord(server, tool, args, ok=True)
            self._records.append(record)
            try:
                value = await self._handler(server, tool, args)
                json.dumps(value)
                reply.update(ok=True, value=value)
            except Exception as e:
                record.ok, record.error = False, str(e)
                reply.update(ok=False, error=str(e))
        with contextlib.suppress(Exception):
            await self._send(reply)

    async def _send(self, msg: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise SandboxError("sandbox is not running")
        data = (json.dumps(msg, ensure_ascii=False, default=str) + "\n").encode()
        async with self._write_lock:
            proc.stdin.write(data)
            await proc.stdin.drain()

    async def execute(
        self, code: str, handler: ToolHandler, *, timeout: float = 30.0, max_calls: int = 200, persist: bool = False
    ) -> ExecResult:
        async with self._lock:
            await self.start()
            exec_id = f"e{next(self._ids)}"
            fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
            self._done[exec_id] = fut
            self._handler, self._records, self._max_calls = handler, [], max_calls
            self._current_exec = exec_id
            loop = asyncio.get_running_loop()
            self._paused_total, self._pausing = 0.0, 0
            deadline = loop.time() + timeout
            try:
                await self._send({"type": "exec", "id": exec_id, "code": code, "persist": persist})
                while True:
                    remaining = deadline + self._paused_total - loop.time()
                    if remaining <= 0 and not self._pausing:
                        raise TimeoutError
                    tick = self.MEMORY_CHECK_SECONDS
                    done, _ = await asyncio.wait({fut}, timeout=tick if self._pausing else min(remaining, tick))
                    if done:
                        msg = fut.result()
                        break
                    if await self._over_memory():
                        raise _OverMemory
            except _OverMemory:
                await self._kill()
                note = " Persistent state was lost." if persist else ""
                return ExecResult(
                    ok=False,
                    error=f"The script used more than {self.memory_mb} MB of memory (sandbox was reset).{note} "
                    "Process data in smaller pieces, or raise memory_mb.",
                    calls=self._records,
                )
            except TimeoutError:
                await self._kill()
                note = " Persistent state was lost." if persist else ""
                return ExecResult(
                    ok=False,
                    error=f"Execution timed out after {timeout:g}s (sandbox was reset).{note}",
                    calls=self._records,
                )
            except SandboxError as e:
                await self._kill()
                return ExecResult(ok=False, error=str(e), calls=self._records)
            finally:
                self._done.pop(exec_id, None)
                if fut.done() and not fut.cancelled():
                    fut.exception()  # a killed sandbox fails the future; mark that as seen
                self._current_exec = None
                self._handler = None
            if await self._over_memory():
                # WebAssembly memory never shrinks, so give it back by starting a new process.
                await self._kill()
            raw = msg.get("result")
            return ExecResult(
                ok=bool(msg.get("ok")),
                stdout=msg.get("stdout") or "",
                result=json.loads(raw) if raw is not None else None,
                has_result=raw is not None,
                error=msg.get("error"),
                calls=self._records,
            )

    async def _over_memory(self) -> bool:
        proc = self._proc
        if proc is None or proc.returncode is not None or self.memory_mb <= 0:
            return False
        used = await asyncio.to_thread(process_memory_mb, proc.pid)
        return used is not None and used > self.memory_mb + self.RUNTIME_OVERHEAD_MB

    @contextlib.asynccontextmanager
    async def paused(self) -> Any:
        """Stop the execution clock (e.g. while a human approves a tool call)."""
        loop = asyncio.get_running_loop()
        start = loop.time()
        self._pausing += 1
        try:
            yield
        finally:
            self._pausing -= 1
            self._paused_total += loop.time() - start

    async def reset_state(self) -> None:
        """Drop persistent Python variables (no-op if the sandbox isn't running)."""
        async with self._lock:
            if self._proc is not None and self._proc.returncode is None:
                await self._send({"type": "reset"})

    async def _kill(self) -> None:
        proc, self._proc = self._proc, None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), 5)
        for task in list(self._call_tasks):
            task.cancel()
        if self._reader is not None:
            with contextlib.suppress(BaseException):
                await asyncio.wait_for(self._reader, 5)
            self._reader = None

    async def close(self) -> None:
        proc = self._proc
        if proc is not None and proc.stdin is not None:
            with contextlib.suppress(Exception):
                proc.stdin.close()
        await self._kill()
