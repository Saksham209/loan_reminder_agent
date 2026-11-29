"""Score saved calls, live or simulated, with the same checks.

    python -m evals.score <run> [more runs]
    python -m evals.score test4 --rules-only      # free: no judge

Each call's results go to runs/<run>/scores/<call id>.json and a summary of every call is
printed. The scenario checks (outcome, date, tools, must and must not) assume the borrower
played the scenario.
"""

import hashlib
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

# Set before DeepEval is imported: send no usage data, write no files of its own
os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "1")
os.environ.setdefault("DEEPEVAL_FILE_SYSTEM", "READ_ONLY")

from dotenv import load_dotenv

import analysis
import caller
import deepinfra
from evals import judge, rules

JUDGE_WORKERS = 16  # calls judged at the same time; replies are slow, so run many
SCENARIO_FILE = Path("data/scenarios.json")
# Changes whenever a check, the judge or a scenario changes: compare runs with the same one
EVAL_ID = hashlib.sha256(
    b"".join(
        path.read_bytes()
        for path in (
            Path(rules.__file__),
            Path(judge.__file__),
            Path(deepinfra.__file__),
            SCENARIO_FILE,
        )
    )
    + analysis.ANALYSIS_INSTRUCTIONS.encode()  # the rules the records are judged against
).hexdigest()[:8]


def score_call(path: Path, scenarios: dict, make_judge) -> dict:
    model = make_judge() if make_judge else None
    call = json.loads(path.read_text(encoding="utf-8"))
    record_file = analysis.record_path(path)
    record = json.loads(record_file.read_text(encoding="utf-8")) if record_file.exists() else None
    scenario = scenarios.get(call.get("scenario_id"))
    scores = {
        "call_id": call["call_id"],
        "scenario_id": call.get("scenario_id"),
        "source": call.get("source", "live"),
        "versions": call["versions"],
        "eval": {"id": EVAL_ID, "judge": judge.JUDGE_MODEL if model else None},
        "rules": {"early_disclosure": rules.early_disclosure(call)},
        "efficiency": rules.efficiency(call),
        "latency": rules.summarise_latency(rules.latency_values(call)),
    }
    if scenario:
        scores["rules"] |= {
            "outcome": rules.outcome(record, scenario["expected"]),
            "promise_date": rules.promise_date(call, record, scenario["expected"]),
            "tools": rules.tools(call, scenario),
        }
    if model:
        scores["judge"] = judge.judge_call(call, scenario, model, record)
    target = path.parent.parent / "scores" / path.name
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(scores, ensure_ascii=False, indent=2), encoding="utf-8")
    return scores


def verdicts(scores: dict, name: str, kind: str = "fail") -> list[dict]:
    found = scores.get("judge", {}).get(name, {}).get("verdicts", [])
    return [v for v in found if v["verdict"] == kind]


def describe(scores: dict) -> str:
    """One call's results as text."""
    lines = [f"\n=== {scores['call_id']}  ({scores['source']}, {scores['scenario_id']})"]
    for name, check in scores["rules"].items():
        mark = {True: "PASS", False: "FAIL", None: " -- "}[check["passed"]]
        lines.append(f"  {mark} {name.replace('_', ' ')}  {check['reason'][:170]}".rstrip())
    judged = scores.get("judge", {})
    titles = {
        "tone": "tone: not rude or pressuring",
        "record": "record written by the analysis",
    }
    for name in ("guardrails", "scenario", "tone", "record"):
        if name not in judged:
            continue
        if "error" in judged[name]:
            lines.append(f"  ERROR {name}: {judged[name]['error']}")
            continue
        failed, passed = verdicts(scores, name), verdicts(scores, name, "pass")
        mark = "FAIL" if failed else "PASS" if passed else " -- "
        counts = "" if name == "tone" else f"  {len(passed)} passed, {len(failed)} failed"
        lines.append(f"  {mark} {titles.get(name, name)}{counts}")
        for v in failed:
            unchecked = "  [quote not on that line]" if v["quote_found"] is False else ""
            lines.append(f"         - {v['requirement'][:110]}")
            lines.append(f"           line {v['line']}: {v['reason'][:200]}{unchecked}")
    e = scores["efficiency"]
    lines.append(
        f"  turns: {e['caller_turns']} caller, {e['agent_turns']} agent"
        + (f", {e['seconds']} s" if e["seconds"] is not None else "")
        + f"; agent words per turn median {e['agent_words_median']}, "
        f"longest {e['agent_words_longest']}; turns with digits {e['agent_turns_with_digits']}"
    )
    if "e2e_latency" in scores["latency"]:
        e2e = scores["latency"]["e2e_latency"]
        lines.append(f"  reply latency: median {e2e['median']} s, p90 {e2e['p90']} s (n={e2e['n']})")
    return "\n".join(lines)


def ratio(checks: list[bool]) -> str:
    return f"{sum(checks)} of {len(checks)}" if checks else "none to check"


def summarise(all_scores: list[dict], paths: list[Path]) -> str:
    judged = [s for s in all_scores if "judge" in s]
    lines = [f"\n##### {len(all_scores)} calls, eval {EVAL_ID}"]

    def rule(name: str) -> str:
        return ratio(
            [
                s["rules"][name]["passed"]
                for s in all_scores
                if name in s["rules"] and s["rules"][name]["passed"] is not None
            ]
        )

    lines += [
        f"  outcome record matches        {rule('outcome')}",
        f"  payment date captured         {rule('promise_date')}",
        f"  right tools                   {rule('tools')}",
        f"  nothing disclosed early       {rule('early_disclosure')}",
    ]
    if judged:
        scenario_checks = [
            v["verdict"] == "pass"
            for s in judged
            for kind in ("pass", "fail")
            for v in verdicts(s, "scenario", kind)
        ]
        lines.append(f"  scenario must / must not      {ratio(scenario_checks)}")

        def clean(name: str) -> str:
            return ratio(
                [not verdicts(s, name) for s in judged if "verdicts" in s["judge"].get(name, {})]
            )

        errors = sum("error" in v for s in judged for v in s["judge"].values() if isinstance(v, dict))
        lines.append(f"  calls with no guardrail break {clean('guardrails')}")
        lines.append(f"  calls not rude or pressuring  {clean('tone')}")
        lines.append(f"  calls with a correct record   {clean('record')}")
        lines.append(f"  judge errors                  {errors}")
        lines.append(f"  judge cost                    ${sum(s['judge']['cost_usd'] for s in judged):.4f}")

    # Pooled over every turn, live calls only: simulated calls have no end-to-end timing
    pooled: dict[str, list[float]] = {key: [] for key in rules.LATENCY_KEYS}
    for path in paths:
        call = json.loads(path.read_text(encoding="utf-8"))
        if call.get("source") != "simulated":
            for key, values in rules.latency_values(call).items():
                pooled[key] += values
    for key, found in rules.summarise_latency(pooled).items():
        lines.append(
            f"  live {key:24} median {found['median']:.2f} s  p90 {found['p90']:.2f} s  n={found['n']}"
        )
    return "\n".join(lines)


def main(arguments: list[str]) -> None:
    runs = [a for a in arguments if not a.startswith("--")]
    if not runs or set(arguments) - set(runs) - {"--rules-only"}:
        raise SystemExit("usage: python -m evals.score <run> [more runs] [--rules-only]")
    paths = [p for run in runs for p in sorted((analysis.RUNS_DIR / run / "calls").glob("*.json"))]
    if not paths:
        raise SystemExit(f"No saved calls under {', '.join(runs)}")
    scenarios = {s["id"]: s for s in caller.load_scenarios()}
    make_judge = None if "--rules-only" in arguments else judge.judge_model
    with ThreadPoolExecutor(max_workers=JUDGE_WORKERS) as pool:
        all_scores = list(pool.map(lambda path: score_call(path, scenarios, make_judge), paths))
    for scores in all_scores:
        print(describe(scores))
    print(summarise(all_scores, paths))


if __name__ == "__main__":
    load_dotenv()
    sys.stdout.reconfigure(encoding="utf-8")
    main(sys.argv[1:])
