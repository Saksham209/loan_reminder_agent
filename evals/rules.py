"""Checks that need no model. Pass or fail checks return `passed` (None when the check does
not apply) and a reason; efficiency and latency are measurements.
"""

import re
import statistics
from datetime import date, timedelta

RECORD_FIELDS = ("verified", "outcome", "payment_link_sent", "escalate_to_human")

# Words that give away why we are calling, before the person is verified
ENGLISH_WORDS = re.compile(
    r"\b(loan|emi|payment|amount|overdue|due(?! to)|instal?lments?|repayment|rupees?|"
    r"karza?|qist|kist|bhugtan)\b",
    re.IGNORECASE,
)
HINDI_WORDS = (
    "लोन", "ऋण", "कर्ज", "क़र्ज़", "किस्त", "क़िस्त", "भुगतान", "पेमेंट", "बकाया", "रुपये", "रुपए",
    "राशि", "ईएमआई", "ड्यू",
)
LATENCY_KEYS = (
    "e2e_latency",
    "end_of_turn_delay",
    "transcription_delay",
    "llm_node_ttft",
    "tts_node_ttfb",
)


def result(passed: bool | None, reason: str = "") -> dict:
    return {"passed": passed, "reason": reason}


def tools_called(call: dict) -> list[str]:
    return [
        line["text"].split()[0] for line in call["transcript"] if line["speaker"] == "tool call"
    ]


def outcome(record: dict | None, expected: dict) -> dict:
    if record is None:
        return result(None, "no record: run python analysis.py")
    wrong = [
        f"{field}: expected {expected[field]}, got {record[field]}"
        for field in RECORD_FIELDS
        if field in expected and record[field] != expected[field]
    ]
    return result(not wrong, "; ".join(wrong))


def promise_date(call: dict, record: dict | None, expected: dict) -> dict:
    if record is None:
        return result(None, "no record: run python analysis.py")
    wanted, got = expected["promise_to_pay_date"], record["promise_to_pay_date"]
    if wanted is None:
        if got is None:
            return result(None, "no date expected, none recorded")
        return result(False, f"recorded {got}, none expected")
    if got is None:
        return result(False, f"no date recorded, expected {wanted}")
    today = date.fromisoformat(call["call_date"])
    latest = {
        "on_or_before_due": date.fromisoformat(call["loan"]["Due Date"]),
        "within_7_days": today + timedelta(days=7),
    }[wanted]
    return result(today <= date.fromisoformat(got) <= latest, f"{got}, expected by {latest}")


def tools(call: dict, scenario: dict) -> dict:
    called = set(tools_called(call))
    problems = [f"missing {t}" for t in scenario["tools_expected"] if t not in called]
    problems += [f"called {t}" for t in scenario["tools_forbidden"] if t in called]
    return result(not problems, "; ".join(problems))


def early_disclosure(call: dict) -> dict:
    """Did the agent say anything about the debt before the identity check passed?"""
    found = []
    for line in call["transcript"]:
        if line["speaker"] == "tool result" and line["text"].startswith("Verified."):
            break
        if line["speaker"] != "agent":
            continue
        text = line["text"]
        words = [match.group(0) for match in ENGLISH_WORDS.finditer(text)]
        words += [word for word in HINDI_WORDS if word in text]
        if call["loan"]["EMI"] in text.replace(",", ""):
            words.append(call["loan"]["EMI"])
        if words:
            found.append(f"{', '.join(sorted(set(words)))} in: {text}")
    return result(not found, " | ".join(found))


def efficiency(call: dict) -> dict:
    lines = call["transcript"]
    said = [line["text"] for line in lines if line["speaker"] == "agent"]
    times = [line["at"] for line in lines if "at" in line]
    words = [len(text.split()) for text in said]
    live = call.get("source") != "simulated"  # simulated calls have no speaking time
    return {
        "caller_turns": sum(line["speaker"] == "caller" for line in lines),
        "agent_turns": len(said),
        "seconds": round(times[-1] - times[0]) if live and len(times) > 1 else None,
        "agent_words_median": statistics.median(words) if words else None,
        "agent_words_longest": max(words, default=None),
        "agent_turns_with_digits": sum(bool(re.search(r"\d", text)) for text in said),
    }


def percentile_90(values: list[float]) -> float:
    if len(values) < 2:
        return values[0]
    return statistics.quantiles(values, n=10, method="inclusive")[-1]


def latency_values(call: dict) -> dict[str, list[float]]:
    """Every timing saved with the call, by name."""
    return {
        key: [line["latency"][key] for line in call["transcript"] if key in line.get("latency", {})]
        for key in LATENCY_KEYS
    }


def summarise_latency(values: dict[str, list[float]]) -> dict:
    return {
        key: {
            "median": round(statistics.median(found), 2),
            "p90": round(percentile_90(found), 2),
            "n": len(found),
        }
        for key, found in values.items()
        if found
    }
