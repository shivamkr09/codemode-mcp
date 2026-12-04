"""Local web dashboard for Code Mode token savings (``codemode-mcp dashboard``)."""

from __future__ import annotations

import time
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route

from .usage import UsageStore

RANGES = {"1d": 86_400, "7d": 7 * 86_400, "30d": 30 * 86_400, "all": None}


def _since(request: Request) -> float | None:
    seconds = RANGES.get(request.query_params.get("range", "7d"), RANGES["7d"])
    return None if seconds is None else time.time() - seconds


def dashboard_routes(store: UsageStore, prefix: str = "") -> list[Route]:
    async def page(request: Request) -> HTMLResponse:
        return HTMLResponse(_PAGE.replace("__PREFIX__", prefix))

    async def summary(request: Request) -> JSONResponse:
        return JSONResponse(store.summary(since=_since(request)))

    async def events(request: Request) -> JSONResponse:
        limit = min(int(request.query_params.get("limit", "50")), 500)
        return JSONResponse(store.recent(limit))

    routes = [
        Route(f"{prefix}/", page),
        Route(f"{prefix}/api/summary", summary),
        Route(f"{prefix}/api/events", events),
    ]
    if prefix:
        routes.append(Route(prefix, page))
    return routes


def dashboard_app(store: UsageStore) -> Starlette:
    return Starlette(routes=dashboard_routes(store))


def dashboard_server(store: UsageStore, host: str = "127.0.0.1", port: int = 8765, token: str | None = None) -> Any:
    import uvicorn

    app: Any = dashboard_app(store)
    if token:
        from .httpauth import TokenGate

        app = TokenGate(app, token, browser_prefixes=("/",))
    config = uvicorn.Config(app, host=host, port=port, log_level="warning", lifespan="off")
    return uvicorn.Server(config)


async def serve_dashboard(
    store: UsageStore, host: str = "127.0.0.1", port: int = 8765, token: str | None = None
) -> None:
    await dashboard_server(store, host, port, token).serve()


_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>codemode-mcp · token savings</title>
<style>
:root{--bg:#0d1117;--panel:#161b22;--border:#30363d;--fg:#e6edf3;--muted:#8b949e;--cm:#3fb950;--cl:#f85149;--accent:#58a6ff}
@media (prefers-color-scheme: light){:root{--bg:#f6f8fa;--panel:#fff;--border:#d0d7de;--fg:#1f2328;--muted:#656d76}}
*{box-sizing:border-box}body{margin:0;font:14px/1.5 -apple-system,Segoe UI,Helvetica,Arial,sans-serif;background:var(--bg);color:var(--fg)}
header{display:flex;align-items:center;justify-content:space-between;padding:16px 24px;border-bottom:1px solid var(--border)}
h1{font-size:18px;margin:0}h2{font-size:15px;margin:0 0 12px}main{padding:20px 24px;max-width:1200px;margin:auto}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:16px}
.card,.panel{background:var(--panel);border:1px solid var(--border);border-radius:8px;padding:14px}
.panel{margin-bottom:16px;overflow-x:auto}.k{color:var(--muted);font-size:12px}.v{font-size:24px;font-weight:600;margin-top:2px}
.good{color:var(--cm)}.bad{color:var(--cl)}table{border-collapse:collapse;width:100%}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--border);white-space:nowrap}
th{color:var(--muted);font-weight:500;font-size:12px}td.n,th.n{text-align:right;font-variant-numeric:tabular-nums}
select,button{background:var(--panel);color:var(--fg);border:1px solid var(--border);border-radius:6px;padding:4px 8px}
.legend span{display:inline-block;width:10px;height:10px;border-radius:2px;margin:0 4px 0 12px}
.note{color:var(--muted);font-size:12px}.two{display:grid;grid-template-columns:1fr 1fr;gap:16px}@media(max-width:800px){.two{grid-template-columns:1fr}}
svg text{fill:var(--muted);font-size:11px}
</style></head><body>
<header><h1>codemode-mcp · token savings</h1>
<div><select id="range"><option value="1d">Last 24h</option><option value="7d" selected>Last 7 days</option>
<option value="30d">Last 30 days</option><option value="all">All time</option></select>
<button id="refresh">Refresh</button></div></header>
<main>
<div class="grid" id="kpis"></div>
<div class="panel"><h2>Tokens per day <span class="legend"><span style="background:var(--cl)"></span>classic MCP (estimate)<span style="background:var(--cm)"></span>Code Mode</span></h2><div id="chart"></div></div>
<div class="two">
<div class="panel"><h2>By call type</h2><table id="kinds"></table></div>
<div class="panel"><h2>Most used upstream tools</h2><table id="tools"></table></div>
</div>
<div class="panel"><h2>Benchmarks (measured with a real LLM)</h2><table id="bench"></table>
<p class="note">Run <code>codemode-mcp benchmark -c mcp.json -m MODEL "your task"</code> to add one. Both styles run the same prompt; token counts come from the provider.</p></div>
<div class="panel"><h2>Recent activity</h2><table id="events"></table></div>
<p class="note"><b>How estimates work.</b> Code Mode tokens = Code Mode tool definitions + code/query + output returned to the model.
Classic MCP estimate = all classic tool definitions once per run_code (as if its upstream calls were made in parallel in one LLM turn) + each call's arguments + its full raw result.
History re-sent on later turns is not counted, so real classic usage is usually higher. Only counts and tool names are stored — never code, arguments or results.</p>
</main>
<script>
const P="__PREFIX__";const $=id=>document.getElementById(id);
const fmt=n=>(n||0).toLocaleString();
const esc=s=>String(s??"").replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
function table(el,head,rows){el.innerHTML="<tr>"+head.map(h=>`<th class="${h[1]||""}">${esc(h[0])}</th>`).join("")+"</tr>"+
 (rows.length?rows.map(r=>"<tr>"+r.map((c,i)=>`<td class="${head[i][1]||""}">${c}</td>`).join("")+"</tr>").join(""):`<tr><td colspan="${head.length}" class="note">No data yet</td></tr>`);}
function kpi(label,value,cls=""){return `<div class="card"><div class="k">${esc(label)}</div><div class="v ${cls}">${value}</div></div>`;}
function chart(days){
 const el=$("chart");if(!days.length){el.innerHTML='<p class="note">No data yet</p>';return;}
 const W=Math.max(600,el.clientWidth||900),H=220,pad=50,bw=Math.min(28,(W-pad*2)/days.length/2.5);
 const max=Math.max(1,...days.map(d=>Math.max(d.cl||0,d.cm||0)));const step=(W-pad*2)/days.length;
 let s=`<svg width="${W}" height="${H+30}" role="img" aria-label="tokens per day">`;
 for(let i=0;i<=4;i++){const y=H-(H-20)*i/4;s+=`<line x1="${pad}" x2="${W-10}" y1="${y}" y2="${y}" stroke="var(--border)"/><text x="${pad-6}" y="${y+4}" text-anchor="end">${fmt(Math.round(max*i/4))}</text>`;}
 days.forEach((d,i)=>{const x=pad+i*step+step/2;const h1=(H-20)*(d.cl||0)/max,h2=(H-20)*(d.cm||0)/max;
  s+=`<rect x="${x-bw-1}" y="${H-h1}" width="${bw}" height="${h1}" fill="var(--cl)"><title>classic ≈ ${fmt(d.cl)}</title></rect>`;
  s+=`<rect x="${x+1}" y="${H-h2}" width="${bw}" height="${h2}" fill="var(--cm)"><title>Code Mode ${fmt(d.cm)}</title></rect>`;
  s+=`<text x="${x}" y="${H+16}" text-anchor="middle">${esc(d.day.slice(5))}</text>`;});
 el.innerHTML=s+"</svg>";}
async function load(){
 const r=$("range").value;const [s,ev]=await Promise.all([fetch(`${P}/api/summary?range=${r}`).then(x=>x.json()),fetch(`${P}/api/events?limit=25`).then(x=>x.json())]);
 $("kpis").innerHTML=kpi("Tokens saved (est.)",fmt(s.saved_tokens),s.saved_tokens>=0?"good":"bad")+kpi("Saved",`${s.saved_pct}%`,s.saved_pct>=0?"good":"bad")+
  kpi("Code Mode tokens",fmt(s.codemode_tokens))+kpi("Classic MCP estimate",fmt(s.classic_tokens_estimate))+
  kpi("Code Mode calls",fmt(s.calls))+kpi("Upstream tool calls",fmt(s.upstream_calls))+kpi("Errors",fmt(s.errors),s.errors?"bad":"");
 chart(s.by_day);
 table($("kinds"),[["Type"],["Calls","n"],["Code Mode","n"],["Classic est.","n"],["Saved","n"]],s.by_kind.map(k=>[esc(k.kind),fmt(k.n),fmt(k.cm),fmt(k.cl),k.cl?`${(100*(k.cl-k.cm)/k.cl).toFixed(1)}%`:"–"]));
 table($("tools"),[["Tool"],["Calls","n"]],s.top_tools.map(t=>[esc(t[0]),fmt(t[1])]));
 table($("bench"),[["When"],["Task"],["Model"],["Classic","n"],["Code Mode","n"],["Saved","n"],["Turns (classic→CM)","n"]],
  s.benchmarks.map(b=>[new Date(b.ts*1000).toLocaleString(),esc((b.prompt||"").slice(0,60)),esc(b.model),fmt(b.classic_tokens),fmt(b.codemode_tokens),
   `<span class="${b.saved_pct>=0?"good":"bad"}">${b.saved_pct}%</span>`,`${b.classic_turns??"?"} → ${b.codemode_turns??"?"}`]));
 table($("events"),[["Time"],["Type"],["Tools"],["Upstream calls","n"],["Code Mode","n"],["Classic est.","n"],["ms","n"],["OK"]],
  ev.map(e=>[new Date(e.ts*1000).toLocaleTimeString(),esc(e.kind)+(e.measured?" (measured)":""),esc(e.tools.slice(0,3).join(", ")+(e.tools.length>3?" …":"")),
   fmt(e.upstream_calls),fmt(e.codemode_tokens),e.kind==="llm"?"–":fmt(e.classic_tokens),fmt(e.duration_ms),e.ok?"✓":'<span class="bad">✗</span>']));
}
$("range").onchange=load;$("refresh").onclick=load;load();setInterval(load,10000);
</script></body></html>
"""
