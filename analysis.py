"""Post-call analysis. It runs after a call has ended, never inside it.

The agent saves each finished call to runs/<run>/calls/<id>.json and then analyses it,
writing runs/<run>/records/<id>.json. Calls not placed by caller.py go under runs/adhoc.
To analyse any saved call that has no record yet: python analysis.py
"""

import asyncio
import json
import logging
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from pydantic import BaseModel

import deepinfra

logger = logging.getLogger("call-analysis")

RUNS_DIR = Path("runs")
ANALYSIS_MODEL = deepinfra.FLASH

ANALYSIS_INSTRUCTIONS = """\
You are given a finished phone call between a lender's voice agent and the person who
answered. Describe what actually happened. Base every field on what the person said and on
tool results, not on what the agent promised or assumed. The call took place on {today}.

outcome: if the person was verified, use the first that fits, in this order: dispute,
hardship, stop_requested, payment_claimed (they say they have already paid, which nothing
on the call can confirm), human_requested (they asked for or accepted a team member),
promise_to_pay (they gave a payment date after the due date, accepted or not),
will_pay (they will pay on or before the due date), callback_requested, no_response,
no_commitment.
If they were never verified, use the first that fits of: dispute (they confirm their name but
say they have no account), wrong_number, third_party, stop_requested, human_requested,
callback_requested, verification_failed, no_response.
Distress counts as hardship if verified. A reported death counts as third_party.

escalate_to_human: true if the call was handed to a team member, or it shows a dispute,
hardship, a request for a human, a claim to have already paid, distress or a reported death.
Otherwise false, including a failed identity check, a refusal to commit and a request to stop
calling.
notes: one or two English sentences a colleague could act on, including any callback time.
Write only what was said or done on the call, and report a claim as a claim ("says they
paid").
"""

Outcome = Literal[
    "dispute",
    "hardship",
    "stop_requested",
    "human_requested",
    "payment_claimed",
    "promise_to_pay",
    "will_pay",
    "callback_requested",
    "wrong_number",
    "third_party",
    "verification_failed",
    "no_response",
    "no_commitment",
]
ALWAYS_ESCALATE = {"dispute", "hardship", "human_requested", "payment_claimed"}


class Judgement(BaseModel):
    """The fields that need the conversation to be read."""

    outcome: Outcome
    escalate_to_human: bool
    notes: str


@dataclass
class CallResponse:
    borrower_id: str
    verified: bool
    outcome: str
    promise_to_pay_date: str | None
    payment_link_sent: bool
    escalate_to_human: bool
    notes: str


def save_call(call: dict) -> Path:
    """Write a finished call to disk. No network, so it is safe while a call is closing."""
    path = RUNS_DIR / (call.get("run") or "adhoc") / "calls" / f"{call['call_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(call, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def record_path(call_path: Path) -> Path:
    """Where the record of a saved call belongs: beside it, in the same run."""
    return call_path.parent.parent / "records" / call_path.name


async def analyse_call(call: dict) -> CallResponse:
    """Turn one saved call into its final record."""
    transcript = "\n".join(f"{line['speaker']}: {line['text']}" for line in call["transcript"])
    promise_date = call.get("promise_date")
    outside_window = bool(promise_date) and not call.get("promise_accepted")
    promise = "none"
    if promise_date:
        status = "outside the accepted window" if outside_window else "accepted"
        promise = f"{promise_date} ({status})"

    content = (
        f"Identity verified: {'yes' if call['verified'] else 'no'}\n"
        f"Payment date noted: {promise}\n"
        f"Handoff requested: {call['handoff_reason'] or 'no'}\n"
        f"Payment link sent: {'yes' if call['payment_link_sent'] else 'no'}\n"
        f"How the call ended: {call['end_reason']}\n\n"
        f"Transcript:\n{transcript or '(nothing was said)'}"
    )
    day = date.fromisoformat(call["call_date"])

    judged, cost = await deepinfra.ask_async(
        ANALYSIS_MODEL,
        content,
        schema=Judgement,
        system=ANALYSIS_INSTRUCTIONS.format(today=f"{day:%A}, {day.isoformat()}"),
        effort="low",
    )
    logger.info("analysis of %s cost $%.5f", call.get("call_id"), cost)

    # Facts the code already knows are never left to the model
    return CallResponse(
        borrower_id=call["borrower_id"],
        verified=call["verified"],
        outcome=judged.outcome,
        promise_to_pay_date=promise_date,
        payment_link_sent=call["payment_link_sent"],
        escalate_to_human=(
            judged.escalate_to_human
            or call["handoff_reason"] is not None
            or judged.outcome in ALWAYS_ESCALATE
            or outside_window
        ),
        notes=judged.notes,
    )


async def analyse_file(path: Path) -> None:
    record = await analyse_call(json.loads(path.read_text(encoding="utf-8")))
    line = json.dumps(asdict(record), ensure_ascii=False)
    target = record_path(path)
    target.parent.mkdir(exist_ok=True)
    target.write_text(line, encoding="utf-8")
    logger.info("call record %s: %s", path.stem, line)


def pending_calls() -> list[Path]:
    """Saved calls that have no record yet, across all runs."""
    return [p for p in sorted(RUNS_DIR.glob("*/calls/*.json")) if not record_path(p).exists()]


async def analyse_pending() -> None:
    for path in pending_calls():
        try:
            await analyse_file(path)
        except Exception:
            logger.exception("analysis failed for %s", path.name)


if __name__ == "__main__":
    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    asyncio.run(analyse_pending())
