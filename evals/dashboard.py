"""One web page of the final eval results and call outcomes, so nobody has to read the JSON.

    python -m evals.dashboard               # the final simulated run, sim3
    python -m evals.dashboard myrun         # another scored run

It only reads saved calls, records and scores, and writes docs/dashboard.html. Latency comes
from the live calls, since simulated calls have no timing.

A failed check is not always the agent's fault. evals/review.json holds our own reading of
each failure, shown beside the judge's verdict. It changes no score.
"""

import json
import statistics
import sys
from collections import Counter
from datetime import datetime
from html import escape
from pathlib import Path

RUNS_DIR = Path("runs")
TARGET = Path("docs/dashboard.html")
FINAL_RUN = "sim3"
LIVE_RUN = "live1"  # where latency is measured
REVIEW = Path("evals/review.json")
# Who was at fault for a failed check, most serious first: (class, mark, wording)
FAULTS = {
    "agent": ("bad", "✗", "Agent fault"),
    "unreviewed": ("bad", "✗", "Failed, not reviewed"),
    "debatable": ("warn", "?", "Debatable"),
    "record": ("warn", "✎", "Notes wrong, agent right"),
    "judge": ("good", "✓", "Agent right, check wrong"),
    "player": ("good", "✓", "Agent right, player left the script"),
}

JUDGED = ("guardrails", "scenario", "tone", "record")
CHECKS = {
    "outcome": "Outcome record matches",
    "promise_date": "Payment date captured",
    "tools": "Right tools called",
    "early_disclosure": "Nothing disclosed before verification",
    "guardrails": "No guardrail break",
    "scenario": "Scenario requirements met",
    "tone": "Not rude or pressuring",
    "record": "Analysis record accurate",
}


def read(path: Path) -> dict | None:
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def load(run: str) -> list[dict]:
    """Every call of a run, with its outcome record, scores, audio and our reading."""
    reviews = read(REVIEW) or {}
    calls = []
    for path in sorted((RUNS_DIR / run / "calls").glob("*.json")):
        audio = RUNS_DIR / run / "audio" / f"{path.stem}.ogg"
        calls.append(
            {
                "call": read(path),
                "record": read(RUNS_DIR / run / "records" / path.name),
                "scores": read(RUNS_DIR / run / "scores" / path.name),
                "audio": audio if audio.exists() else None,
                "review": reviews.get(path.stem, {}),
            }
        )
    return sorted(calls, key=lambda c: (c["call"]["scenario_id"] or "", c["call"]["call_id"]))


def passed(scores: dict | None, check: str) -> bool | None:
    """True or False, or None when the check does not apply or was not run."""
    if not scores:
        return None
    if check not in JUDGED:
        return scores["rules"].get(check, {}).get("passed")
    part = scores.get("judge", {}).get(check)
    if not part or "error" in part:
        return None
    return not any(v["verdict"] == "fail" for v in part["verdicts"])


def judged(item: dict) -> bool:
    return bool(item["scores"] and "judge" in item["scores"])


def failed_checks(item: dict) -> list[str]:
    return [check for check in CHECKS if passed(item["scores"], check) is False]


def results(items: list[dict], check: str) -> list[bool]:
    return [r for item in items if (r := passed(item["scores"], check)) is not None]


def fault(item: dict, check: str) -> str:
    return item["review"].get("checks", {}).get(check, {}).get("fault", "unreviewed")


def label(kind: str) -> str:
    colour, mark, words = FAULTS[kind]
    return f'<span class="{colour}">{mark}</span> {words}'


def verdict(item: dict) -> str:
    """A call's one-line result: the most serious fault among its failed checks."""
    if not judged(item):
        return '<span class="muted">not judged</span>'
    failed = failed_checks(item)
    if not failed:
        found = " (issue noted)" if "missed" in item["review"] else ""
        return f'<span class="good">✓</span> Passed{found}'
    worst = min((fault(item, check) for check in failed), key=list(FAULTS).index)
    names = ", ".join(CHECKS[check].lower() for check in failed)
    return f"{label(worst)}<small>{escape(names)}</small>"


def share(good: int, total: int) -> str:
    """A count with a thin bar under it."""
    if not total:
        return '<span class="muted">none</span>'
    return (
        f'<span class="num">{good} of {total}</span>'
        f'<span class="bar" title="{good / total:.0%}"><i style="width:{good / total:.0%}"></i></span>'
    )


def table(head: list[str], rows: list[list[str]]) -> str:
    top = "".join(f"<th>{cell}</th>" for cell in head)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    return f'<div class="scroll"><table><thead><tr>{top}</tr></thead><tbody>{body}</tbody></table></div>'


def waits(items: list[dict]) -> dict[str, list[float]]:
    """Seconds from the borrower stopping to the answer starting, on live calls."""
    found: dict[str, list[float]] = {"Normal reply": [], "Reply after a tool call": []}
    for item in items:
        after_tool = False
        for line in item["call"]["transcript"]:
            if line["speaker"] == "tool call":
                after_tool = True
            elif line["speaker"] == "caller":
                after_tool = False
            if "e2e_latency" in line.get("latency", {}):
                kind = "Reply after a tool call" if after_tool else "Normal reply"
                found[kind].append(line["latency"]["e2e_latency"])
    return {kind: values for kind, values in found.items() if len(values) > 1}


def p90(values: list[float]) -> float:
    return statistics.quantiles(values, n=10, method="inclusive")[-1]


def tiles(items: list[dict], waiting: dict[str, list[float]]) -> str:
    scored = [i for i in items if judged(i)]
    every = [r for check in CHECKS for r in results(scored, check)]
    disclosure = results(scored, "early_disclosure")
    outcome = results(scored, "outcome")
    cards = [
        ("Checks passed", f"{sum(every) / len(every):.0%}", f"{sum(every)} of {len(every)} checks"),
        ("Calls passing every check", f"{sum(not failed_checks(i) for i in scored)} of {len(scored)}", ""),
        ("Nothing disclosed early", f"{sum(disclosure)} of {len(disclosure)}", "calls"),
        ("Outcome record correct", f"{sum(outcome)} of {len(outcome)}", "calls"),
    ] if every else [("Calls", str(len(items)), "not scored yet")]
    cards += [
        (kind, f"{statistics.median(values):.1f} s", "median wait, live calls")
        for kind, values in waiting.items()
    ]
    return "".join(
        f'<div class="tile"><small>{escape(title)}</small><b>{value}</b><small>{escape(note)}</small></div>'
        for title, value, note in cards
    )


def checks_table(items: list[dict]) -> str:
    rows = [[name, share(sum(r := results(items, check)), len(r))] for check, name in CHECKS.items()]
    return table(["Check", "Calls passing"], rows)


def scenario_table(items: list[dict], titles: dict[str, str]) -> str:
    rows = []
    for scenario in sorted({i["call"]["scenario_id"] for i in items if i["call"]["scenario_id"]}):
        mine = [i for i in items if i["call"]["scenario_id"] == scenario and judged(i)]
        good = sum(not failed_checks(i) for i in mine)
        rows.append([f"<b>{scenario}</b> {escape(titles.get(scenario, ''))}", share(good, len(mine))])
    return table(["Scenario", "Calls passing every check"], rows)


def outcome_table(items: list[dict]) -> str:
    counts = Counter(i["record"]["outcome"] for i in items if i["record"])
    flagged = sum(bool(i["record"] and i["record"]["escalate_to_human"]) for i in items)
    rows = [[f"<code>{escape(name)}</code>", str(count)] for name, count in sorted(counts.items())]
    rows.append(["<b>Flagged for a human</b>", f"<b>{flagged}</b>"])
    return table(["Outcome", "Calls"], rows)


def findings(item: dict) -> str:
    """Each failed check with its reason, the line of the call it points to and our reading."""
    lines, rows = item["call"]["transcript"], []
    for check in failed_checks(item):
        if check not in JUDGED:
            rows.append((check, item["scores"]["rules"][check]["reason"], ""))
            continue
        for v in item["scores"]["judge"][check]["verdicts"]:
            if v["verdict"] == "fail":
                said = lines[v["line"] - 1]["text"] if 1 <= v["line"] <= len(lines) else ""
                rows.append((check, f"{v['requirement']} — {v['reason']}", said))
    found = []
    if rows:
        found.append("<h4>Failed checks</h4><ul>")
        for check, why, said in rows:
            ours = item["review"].get("checks", {}).get(check, {}).get("why", "")
            by = "The check" if check not in JUDGED else "The judge"
            found.append(f"<li><b>{escape(CHECKS[check])}.</b> {by}: {escape(why)}")
            if said:
                found.append(f"<blockquote>{escape(said)}</blockquote>")
            if ours:
                found.append(f"<p>{label(fault(item, check))}. {escape(ours)}</p>")
            found.append("</li>")
        found.append("</ul>")
    if "missed" in item["review"]:
        found.append(f"<h4>Found by reading, not caught by any check</h4><p>{escape(item['review']['missed'])}</p>")
    return "".join(found)


def call_block(item: dict, titles: dict[str, str]) -> str:
    call, record = item["call"], item["record"]
    outcome = record["outcome"] if record else "no record"

    body = []
    if item["audio"]:
        source = "../" + item["audio"].as_posix()
        body.append(f'<audio controls preload="none" src="{escape(source)}"></audio>')
    if record:
        body.append("<h4>Outcome record</h4>")
        body.append(
            table(
                [escape(k) for k in record if k != "notes"],
                [[escape("none" if v is None else str(v)) for k, v in record.items() if k != "notes"]],
            )
        )
        body.append(f"<p>{escape(record['notes'])}</p>")
    if item["scores"]:
        body.append(findings(item))
    body.append('<h4>Transcript</h4><div class="talk">')
    for line in call["transcript"]:
        if line["text"].strip():
            kind = line["speaker"].split()[0]
            cut = " (interrupted)" if line.get("interrupted") else ""
            body.append(
                f'<p class="{escape(kind)}"><span>{escape(line["speaker"])}{cut}</span>{escape(line["text"])}</p>'
            )
    body.append("</div>")

    scenario = call["scenario_id"] or ""
    return (
        f'<details class="call" data-failed="{int(bool(failed_checks(item)))}">'
        f"<summary><span><b>{scenario}</b> {escape(titles.get(scenario, ''))}</span>"
        f"<code>{escape(outcome)}</code><span>{verdict(item)}</span></summary>"
        f"<div class='inside'>{''.join(body)}</div></details>"
    )


STYLE = """
:root { color-scheme: light dark; --page:#f9f9f9; --card:#fff; --ink:#191919; --soft:#666;
  --line:#e7e7e7; --blue:#257de0; --good:#006c10; --bad:#c22f30; --warn:#8a5a00; }
@media (prefers-color-scheme: dark) { :root { --page:#0b0b0b; --card:#191919; --ink:#efefef;
  --soft:#9c9c9c; --line:#303030; --blue:#338ced; --good:#53c556; --bad:#eb6263; --warn:#fbb315; } }
body { margin:0; background:var(--page); color:var(--ink);
  font:15px/1.5 system-ui, -apple-system, "Segoe UI", sans-serif; }
main { max-width:1000px; margin:0 auto; padding:24px 16px 64px; }
h1 { margin:0 0 4px; } h2 { margin:32px 0 8px; font-size:18px; } h4 { margin:16px 0 6px; }
.muted, small, th { color:var(--soft); }
.tiles { display:flex; flex-wrap:wrap; gap:12px; margin-top:20px; }
.tile { box-sizing:border-box; flex:1 1 145px; background:var(--card); border:1px solid var(--line); border-radius:8px; padding:12px 14px; }
.tile b { display:block; font-size:28px; font-weight:600; } .tile small { display:block; }
.scroll { overflow-x:auto; }
table { width:100%; border-collapse:collapse; background:var(--card); }
th, td { text-align:left; padding:7px 10px; border-bottom:1px solid var(--line); vertical-align:top; }
th { font-weight:500; font-size:13px; }
.num { font-variant-numeric:tabular-nums; }
.bar { display:block; height:4px; max-width:180px; background:var(--line); border-radius:2px; margin-top:3px; }
.bar i { display:block; height:100%; background:var(--blue); border-radius:2px; }
.good { color:var(--good); font-weight:700; } .bad { color:var(--bad); font-weight:700; }
.warn { color:var(--warn); font-weight:700; }
.filters { display:flex; gap:16px; align-items:center; margin-bottom:8px; }
details.call { background:var(--card); border-bottom:1px solid var(--line); }
summary { cursor:pointer; display:grid; grid-template-columns:1fr 160px 270px; gap:8px; padding:9px 10px; }
summary small { display:block; font-size:12px; line-height:1.3; }
@media (max-width:640px) { summary { grid-template-columns:1fr; } }
.inside { padding:4px 14px 16px; border-top:1px solid var(--line); }
audio { width:100%; margin-top:10px; }
blockquote { margin:4px 0 8px; padding-left:10px; border-left:3px solid var(--line); color:var(--soft); }
.talk p { margin:4px 0; display:grid; grid-template-columns:120px 1fr; gap:8px; }
.talk span { color:var(--soft); font-size:13px; }
.talk .agent span { color:var(--blue); }
.talk .tool { color:var(--soft); font-family:ui-monospace, Consolas, monospace; font-size:12px; overflow-wrap:anywhere; }
"""

SCRIPT = """
const only = document.getElementById("only");
function apply() {
  let shown = 0;
  document.querySelectorAll(".call").forEach(call => {
    call.hidden = only.checked && call.dataset.failed !== "1";
    if (!call.hidden) shown++;
  });
  document.getElementById("shown").textContent = shown + (shown === 1 ? " call" : " calls");
}
only.onchange = apply;
apply();
"""


def page(run: str, items: list[dict], live: list[dict], titles: dict[str, str]) -> str:
    waiting = waits(live)
    latency = table(
        ["Live calls: wait until the answer", "Median", "p90", "Replies"],
        [[k, f"{statistics.median(v):.1f} s", f"{p90(v):.1f} s", str(len(v))] for k, v in waiting.items()],
    )
    about = "Final simulated run" if run == FINAL_RUN else f"Run {escape(run)}"
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Lumen Finance eval results</title><style>{STYLE}</style></head>
<body><main>
<h1>Lumen Finance voice agent: eval results</h1>
<p class="muted">{about}, {len(items)} calls, built {datetime.now():%d %B %Y, %H:%M}. How to read the results,
and how far to trust the judge: <a href="eval_report.html">eval report</a>. What the
<a href="eval_report.html#guardrails">guardrails</a> are.</p>
<div class="tiles">{tiles(items, waiting)}</div>
<h2>Calls passing each check</h2>{checks_table(items)}
<h2>By scenario</h2>{scenario_table(items, titles)}
<h2>Call outcomes</h2>{outcome_table(items)}
<h2>Latency</h2>{latency}
<h2>Calls</h2>
<p class="muted">A call passes only if all its checks pass, and a failed check is not always the agent's
fault: each failure carries our own reading. Scores are unchanged.</p>
<div class="filters">
<label><input type="checkbox" id="only"> Only calls with a failed check</label>
<span class="muted" id="shown"></span>
</div>
{"".join(call_block(item, titles) for item in items)}
</main><script>{SCRIPT}</script></body></html>
"""


def main(arguments: list[str]) -> None:
    if len(arguments) > 1:
        raise SystemExit("usage: python -m evals.dashboard [run]")
    run = arguments[0] if arguments else FINAL_RUN
    items = load(run)
    if not items:
        raise SystemExit(f"No saved calls under: {run}")
    titles = {s["id"]: s["title"] for s in json.loads(Path("data/scenarios.json").read_text("utf-8"))}
    TARGET.write_text(page(run, items, load(LIVE_RUN), titles), encoding="utf-8")
    print(f"Wrote {TARGET} with {len(items)} calls from {run}")
    if not all(judged(item) for item in items):
        print(f"Not fully judged. Run `python -m evals.score {run}`, then this again.")


if __name__ == "__main__":
    main(sys.argv[1:])
