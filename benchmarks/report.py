"""Render ``benchmarks/results/*.json`` as Markdown and place it in ``docs/benchmarks.md``.

    python benchmarks/report.py            # rewrite the block between the markers in the docs page
    python benchmarks/report.py --print    # just print the Markdown

Nothing here is hand-edited: the tables in the docs are whatever the result files say.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "benchmarks"))

from run import summarise  # noqa: E402

RESULTS = ROOT / "benchmarks" / "results"
PAGE = ROOT / "docs" / "benchmarks.md"
START, END = "<!-- benchmarks:start -->", "<!-- benchmarks:end -->"
EXPECTED = {"large": "large saving", "some": "some saving", "none": "no saving"}


def _tokens(value: Any) -> str:
    return "n/a" if value is None else f"{value:,.0f}"


def _usd(value: Any) -> str:
    return "n/a" if value is None else f"${value:.4f}"


def _change(classic: Any, codemode: Any) -> str:
    if not classic or codemode is None:
        return "n/a"
    pct = 100 * (codemode / classic - 1)
    text = f"{pct:+.0f}%"
    return f"**{text}**" if abs(pct) >= 10 else text


def _score(side: dict[str, Any]) -> str:
    return f"{side['correct']}/{side['runs']}"


def _build(result: dict[str, Any]) -> str:
    """Which code was measured. Runs made between two releases say so instead of naming the older one."""
    version, commit = result["codemode_mcp_version"], result["commit"]
    base = commit.removesuffix("+local changes")
    if commit == base:
        return f"codemode-mcp {version} (commit `{commit}`)"
    if result.get("source"):  # the first runs: 0.2.0 with only its usage estimate changed
        return f"codemode-mcp {version} (commit `{base}`)"
    return f"a development build made after {version} (commit `{base}` plus changes not yet committed)"


def render_model(result: dict[str, Any]) -> str:
    d = result["definitions"]
    rows = result["summary"]
    with_cost = any(row[m]["cost_usd"] is not None for row in rows for m in ("classic", "codemode"))
    if result.get("stopped_early"):
        scope = (
            f"The run was stopped early: {result['completed_runs']} of {result['planned_runs']} planned runs "
            "finished. Where a task has two runs the figure is their median; the score column shows how many "
            "runs each row rests on."
        )
    else:
        reps = max(row[m]["runs"] for row in rows for m in ("classic", "codemode"))
        scope = f"{reps} repetitions per task and style, {len(result['runs'])} runs in all. Figures are medians."
    if result.get("classic_from"):
        scope += (
            f' The classic runs are the ones measured under "{result["classic_from"]}": classic tool calling '
            "does not go through codemode-mcp, so it was not run again."
        )
    lines = [
        f"#### `{result['model']}`",
        "",
        f"Run on {result['date']} through `{result['endpoint']}`, {_build(result)}. {scope}",
        "",
        f"Tool definitions sent with every request: **{d['classic_mcp_tokens']:,}** tokens for classic MCP "
        f"({d['tools']} tools from {d['servers']} servers) against **{d['codemode_tokens']:,}** for Code Mode.",
        "",
    ]
    head = (
        "| Task | We expected | Right answers<br><small>classic → Code Mode</small> "
        "| Classic tokens | Code Mode tokens | Tokens "
    )
    rule = "|---|---|:---:|---:|---:|---:"
    if with_cost:
        head += "| Classic cost | Code Mode cost | Cost "
        rule += "|---:|---:|---:"
    lines += [head + "| LLM turns |", rule + "|:---:|"]

    sums = {"ct": 0.0, "mt": 0.0, "cc": 0.0, "mc": 0.0}
    score = {"c": 0, "cn": 0, "m": 0, "mn": 0}
    comparable = True
    for row in rows:
        c, m = row["classic"], row["codemode"]
        both_right = bool(c["correct"] and m["correct"])
        comparable = comparable and both_right
        line = (
            f"| {row['title']}<br><small>{row['shape']}</small> | {EXPECTED.get(row['expectation'], '')} "
            f"| {_score(c)} → {_score(m)} | {_tokens(c['total_tokens'])} | {_tokens(m['total_tokens'])} "
            f"| {_change(c['total_tokens'], m['total_tokens']) if both_right else '—'} "
        )
        if with_cost:
            line += (
                f"| {_usd(c['cost_usd'])} | {_usd(m['cost_usd'])} "
                f"| {_change(c['cost_usd'], m['cost_usd']) if both_right else '—'} "
            )
        lines.append(line + f"| {_tokens(c['turns'])} → {_tokens(m['turns'])} |")
        score["c"] += c["correct"]
        score["cn"] += c["runs"]
        score["m"] += m["correct"]
        score["mn"] += m["runs"]
        for key, side, field in (
            ("ct", c, "total_tokens"),
            ("mt", m, "total_tokens"),
            ("cc", c, "cost_usd"),
            ("mc", m, "cost_usd"),
        ):
            sums[key] += side[field] or 0
    if rows:
        # Totals are over every run, not over the medians above, and are only shown where Code Mode
        # answered at least as many runs correctly as classic: otherwise they would reward wrong answers.
        total = f"| **All runs, total** | | **{score['c']}/{score['cn']} → {score['m']}/{score['mn']}** "
        done = [r for r in result["runs"] if not r.get("error")]
        tokens = {m: sum(r.get("total_tokens") or 0 for r in done if r["mode"] == m) for m in ("classic", "codemode")}
        cost = {m: sum(r.get("cost_usd") or 0 for r in done if r["mode"] == m) for m in ("classic", "codemode")}
        if score["m"] >= score["c"] and score["cn"] == score["mn"]:
            total += (
                f"| **{_tokens(tokens['classic'])}** | **{_tokens(tokens['codemode'])}** "
                f"| {_change(tokens['classic'], tokens['codemode'])} "
            )
            if with_cost:
                total += (
                    f"| **${cost['classic']:.2f}** | **${cost['codemode']:.2f}** "
                    f"| {_change(cost['classic'], cost['codemode'])} "
                )
        else:
            total += "| | | " + ("| | | " if with_cost else "")
        lines.append(total + "| |")
    if not comparable:
        lines += [
            "",
            "A dash in the Tokens column means one of the two styles never gave the right answer for that task. "
            "Its token count is then the price of a wrong answer, not a saving, so no percentage is shown.",
        ]
    if result.get("note"):
        lines += ["", f"<small>{result['note']}</small>"]
    failed = [r for r in result["runs"] if r.get("error")]
    if failed:
        lines += ["", f"{len(failed)} run(s) ended in an error and are excluded from the medians:"]
        lines += [f"- `{r['scenario']}` ({r['mode']}, repetition {r['rep']}): {r['error'][:160]}" for r in failed]
    return "\n".join(lines)


def load() -> dict[str, list[dict[str, Any]]]:
    """Result files grouped by label; several files for one model and label are merged."""
    merged: dict[tuple[str, str], dict[str, Any]] = {}
    for path in sorted(RESULTS.glob("*.json")):
        result = json.loads(path.read_text(encoding="utf-8"))
        if result.get("suite", "main") != "main":
            continue
        key = (result.get("label") or "", result["model"])
        if key in merged:
            first = merged[key]
            first["runs"] += result["runs"]
            for field in ("planned_runs", "completed_runs"):
                first[field] = first.get(field, 0) + result.get(field, 0)
            first["stopped_early"] = first.get("stopped_early") or result.get("stopped_early")
        else:
            merged[key] = result
    # A Code Mode-only run (a later library version measured against the same classic baseline)
    # is compared with the classic runs of the same model, which do not depend on the library.
    for (label, model), result in merged.items():
        if any(r["mode"] == "classic" for r in result["runs"]):
            continue
        donor = next(
            (d for (other, m), d in merged.items() if m == model and other != label and "source" not in d), None
        )
        if donor:
            result["runs"] = result["runs"] + [r for r in donor["runs"] if r["mode"] == "classic"]
            result["classic_from"] = donor.get("label") or "an earlier run"
    groups: dict[str, list[dict[str, Any]]] = {}
    # Newest first; results rebuilt from a console log (the first, interrupted runs) go last.
    order = sorted(merged.items(), key=lambda kv: ("source" not in kv[1], kv[1]["date"], kv[0]), reverse=True)
    for (label, _), result in order:
        result["summary"] = summarise(result["runs"])
        groups.setdefault(label, []).append(result)
    return groups


LABELS = {"Current version": "Version 0.3.0"}
"""Headings for labels stored in result files. The runs labelled "Current version" were made on the
code that was then released as 0.3.0, apart from the safety fixes, which do not touch the model."""

STYLES = {
    "classic": "Classic tool calling",
    "codemode": "Code Mode, Python agent loop",
    "proxy": "Code Mode, MCP proxy",
    "proxy-state": "Code Mode, MCP proxy with `persistent_state`",
}


def load_suite(suite: str) -> dict[str, dict[str, Any]]:
    """Runs of one extra suite (``proxy`` or ``unseen``), merged per model."""
    merged: dict[str, dict[str, Any]] = {}
    for path in sorted(RESULTS.glob("*.json")):
        result = json.loads(path.read_text(encoding="utf-8"))
        if result.get("suite") != suite:
            continue
        if result["model"] in merged:
            merged[result["model"]]["runs"] += result["runs"]
        else:
            merged[result["model"]] = result
    return merged


def _mean(runs: list[dict[str, Any]], field: str) -> float | None:
    values = [r[field] for r in runs if not r.get("error") and r.get(field) is not None]
    return sum(values) / len(values) if values else None


def _median_turns(runs: list[dict[str, Any]]) -> str:
    turns = sorted(r["turns"] for r in runs if not r.get("error") and r.get("turns"))
    if not turns:
        return "n/a"
    mid = len(turns) // 2
    return f"{turns[mid] if len(turns) % 2 else (turns[mid - 1] + turns[mid]) / 2:g}"


def _errors(runs: list[dict[str, Any]]) -> list[str]:
    failed = [r for r in runs if r.get("error")]
    if not failed:
        return []
    lines = [
        "",
        f"{len(failed)} run(s) ended in an error; they count as wrong answers and are left out of the averages:",
    ]
    return lines + [f"- `{r['scenario']}` ({r['mode']}, repetition {r['rep']}): {r['error'][:160]}" for r in failed]


def render_proxy(main: list[dict[str, Any]]) -> str:
    """The six original tasks, by how the model reaches the tools. Rows are per-run averages."""
    suite = load_suite("proxy")
    if not suite:
        return ""
    blocks = [
        "### Through the MCP proxy",
        "",
        "Most people will not write an agent loop. They will point Claude Desktop, Cursor or VS Code at "
        "`codemode-mcp serve`. These runs do the same: a new proxy is started for every run and the model gets "
        "only the proxy's tool definitions, with no system prompt. The tasks are the six above. Because the "
        "number of runs differs between rows, tokens and cost are averages per run.",
    ]
    for model in sorted(suite):
        result = suite[model]
        base = next((r for r in main if r["model"] == model), None)
        runs = (base["runs"] if base else []) + result["runs"]
        classic = [r for r in runs if r["mode"] == "classic"]
        with_cost = any(r.get("cost_usd") is not None for r in runs)
        head = "| How the model reaches the tools | Right answers | Tokens per run | vs classic "
        rule = "|---|:---:|---:|---:"
        if with_cost:
            head += "| Cost per run | vs classic "
            rule += "|---:|---:"
        lines = ["", f"#### `{model}`", "", head + "| LLM turns |", rule + "|:---:|"]
        for mode, name in STYLES.items():
            mine = [r for r in runs if r["mode"] == mode]
            if not mine:
                continue
            tokens, cost = _mean(mine, "total_tokens"), _mean(mine, "cost_usd")
            line = (
                f"| {name} | {sum(1 for r in mine if r.get('correct'))}/{len(mine)} | {_tokens(tokens)} "
                f"| {'' if mode == 'classic' else _change(_mean(classic, 'total_tokens'), tokens)} "
            )
            if with_cost:
                line += f"| {_usd(cost)} | {'' if mode == 'classic' else _change(_mean(classic, 'cost_usd'), cost)} "
            lines.append(line + f"| {_median_turns(mine)} |")
        blocks += lines + _errors(result["runs"])
    return "\n".join(blocks)


def render_unseen() -> str:
    """Tasks added after the fixes: one row per task, medians, for every style that was run."""
    suite = load_suite("unseen")
    if not suite:
        return ""
    blocks = [
        "### Tasks the fixes were not tuned on",
        "",
        "The six tasks above are the ones the instructions were improved against, so they could flatter the "
        "result. These four were written afterwards and the library was not changed in response to them. "
        "Figures are medians; the last row adds up every run.",
    ]
    for model in sorted(suite):
        result = suite[model]
        rows = summarise(result["runs"])
        modes = [m for m in STYLES if any(r["mode"] == m for r in result["runs"])]
        others = [m for m in modes if m != "classic"]
        short = {"classic": "classic", "codemode": "agent loop", "proxy": "proxy", "proxy-state": "proxy + state"}
        reps = max(row[m]["runs"] for row in rows for m in modes)
        head = f"| Task | We expected | Right answers<br><small>{' / '.join(short[m] for m in modes)}</small> "
        rule = "|---|---|:---:"
        for m in modes:
            head += f"| Tokens<br><small>{short[m]}</small> "
            rule += "|---:"
        for m in others:
            head += f"| {short[m].capitalize()}<br><small>vs classic</small> "
            rule += "|---:"
        lines = [
            "",
            f"#### `{model}`",
            "",
            f"Run on {result['date']} through `{result['endpoint']}`. {reps} repetitions per task and style, "
            f"{len(result['runs'])} runs in all.",
            "",
            head + "|",
            rule + "|",
        ]
        for row in rows:
            line = (
                f"| {row['title']}<br><small>{row['shape']}</small> | {EXPECTED.get(row['expectation'], '')} "
                f"| {' / '.join(_score(row[m]) for m in modes)} "
            )
            for m in modes:
                line += f"| {_tokens(row[m]['total_tokens'])} "
            for m in others:
                both = row["classic"]["correct"] and row[m]["correct"]
                line += f"| {_change(row['classic']['total_tokens'], row[m]['total_tokens']) if both else '—'} "
            lines.append(line + "|")
        done = [r for r in result["runs"] if not r.get("error")]
        total = {m: sum(r.get("total_tokens") or 0 for r in done if r["mode"] == m) for m in modes}
        right = {m: sum(1 for r in result["runs"] if r["mode"] == m and r.get("correct")) for m in modes}
        count = {m: sum(1 for r in result["runs"] if r["mode"] == m) for m in modes}
        line = f"| **All runs, total** | | **{' / '.join(f'{right[m]}/{count[m]}' for m in modes)}** "
        for m in modes:
            line += f"| **{_tokens(total[m])}** "
        for m in others:
            line += f"| {_change(total['classic'], total[m])} "
        lines.append(line + "|")
        cost = {m: sum(r.get("cost_usd") or 0 for r in done if r["mode"] == m) for m in modes}
        if any(cost.values()):
            lines += ["", "Cost of all runs: " + ", ".join(f"{short[m]} ${cost[m]:.2f}" for m in modes) + "."]
        blocks += lines + _errors(result["runs"])
    return "\n".join(blocks)


def render() -> str:
    groups = load()
    if not groups:
        return (
            '!!! warning "No measured results yet"\n'
            "    The suite has not been run against a live model in this checkout. Run it with the commands\n"
            "    below and this section fills in with your numbers."
        )
    blocks = []
    for position, (label, results) in enumerate(groups.items()):
        body = "\n\n".join(render_model(r) for r in sorted(results, key=lambda r: r["model"]))
        if position == 0:
            blocks.append((f"### {LABELS.get(label, label)}\n\n" if label else "") + body)
            blocks += [extra for extra in (render_proxy(results), render_unseen()) if extra]
        else:
            # Earlier states of the library stay on the page, folded away.
            indented = "\n".join(("    " + line).rstrip() for line in body.splitlines())
            blocks.append(f'??? note "Earlier: {label or "unlabelled runs"}"\n\n{indented}')
    return "\n\n".join(blocks)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--print", action="store_true", dest="just_print")
    args = ap.parse_args()
    body = render()
    if args.just_print:
        print(body)
        return
    page = PAGE.read_text(encoding="utf-8")
    if START not in page or END not in page:
        raise SystemExit(f"{PAGE} needs the markers {START} and {END}")
    head, rest = page.split(START, 1)
    tail = rest.split(END, 1)[1]
    PAGE.write_text(f"{head}{START}\n\n{body}\n\n{END}{tail}", encoding="utf-8")
    print(f"updated {PAGE.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
