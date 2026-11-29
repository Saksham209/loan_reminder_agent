"""Outbound campaign: play the scenarios in data/scenarios.json one call at a time.

Terminal 1:  python agent.py dev            restart it after any change to the agent
Terminal 2:  python caller.py v1            every scenario, saved under runs/v1
             python caller.py v1 S03 S08    only these

Each call is a LiveKit room. This script shows what to play, opens a browser join link and
you answer as the borrower. A run name stands for one version of the pipeline: after changing
the agent, the prompt or the data, use a new name (v2, v3, ...).
"""

import asyncio
import hashlib
import json
import os
import re
import sys
import webbrowser
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from dotenv import load_dotenv
from livekit import api
from livekit.protocol.models import ParticipantInfo

import analysis
import fillers
from borrowers import load_borrowers

SCENARIOS_PATH = Path("data/scenarios.json")
PROMPT_PATH = Path("prompts/system_prompt.md")
# Copied into runs/<run>/snapshot, so every run records exactly what produced it
SNAPSHOT_FILES = [
    Path("agent.py"),
    Path("analysis.py"),
    Path("deepinfra.py"),
    Path("borrowers.py"),
    Path("fillers.py"),
    PROMPT_PATH,
    Path("data/borrowers.csv"),
    SCENARIOS_PATH,
]
JOIN_PAGE = "https://meet.livekit.io/custom"
AGENT_JOIN_WAIT = 20  # seconds before warning that no agent has joined
CALL_TIMEOUT = 900  # give up on a call after this long
ANALYSIS_WAIT = 180  # how long to wait for the last records before the summary
POLL = 1.0


def load_scenarios() -> list[dict]:
    return json.loads(SCENARIOS_PATH.read_text(encoding="utf-8"))


def prompt_id() -> str:
    # Matches PROMPT_ID in agent.py
    return hashlib.sha256(PROMPT_PATH.read_text(encoding="utf-8").encode()).hexdigest()[:8]


def start_run(run: str) -> None:
    """Snapshot the pipeline for a new run, or check an existing run still matches it."""
    snapshot = analysis.RUNS_DIR / run / "snapshot"
    if snapshot.exists():
        changed = [
            str(source)
            for source in SNAPSHOT_FILES
            if (snapshot / source.name).read_bytes() != source.read_bytes()
        ]
        if changed:
            raise SystemExit(
                f"Run '{run}' was made with different files: {', '.join(changed)}.\n"
                "Use a new run name, and restart the agent."
            )
        return
    snapshot.mkdir(parents=True)
    for source in SNAPSHOT_FILES:
        (snapshot / source.name).write_bytes(source.read_bytes())


def join_link(room: str, borrower_id: str) -> str:
    token = (
        api.AccessToken()
        .with_identity(f"borrower-{borrower_id}")
        .with_grants(api.VideoGrants(room_join=True, room=room))
        .to_jwt()
    )
    return f"{JOIN_PAGE}?{urlencode({'liveKitUrl': os.environ['LIVEKIT_URL'], 'token': token})}"


async def agent_joined(lk: api.LiveKitAPI, room: str) -> bool:
    response = await lk.room.list_participants(api.ListParticipantsRequest(room=room))
    return any(p.kind == ParticipantInfo.Kind.AGENT for p in response.participants)


async def place_call(lk: api.LiveKitAPI, run: str, scenario: dict) -> Path | None:
    """Ring once and wait for the call to end. Returns the saved call, or None."""
    room = f"{run}-{scenario['id']}-{datetime.now():%Y%m%d-%H%M%S}"
    borrower_id = scenario["borrower_id"]
    # Participants can read room metadata, so it carries IDs only, never borrower details
    metadata = json.dumps(
        {"borrower_id": borrower_id, "run": run, "scenario_id": scenario["id"]}
    )
    await lk.room.create_room(api.CreateRoomRequest(name=room, metadata=metadata))

    link = join_link(room, borrower_id)
    print(f"Join here if the browser does not open:\n{link}\n")
    webbrowser.open(link)

    saved_call = analysis.RUNS_DIR / run / "calls" / f"{room}.json"
    loop = asyncio.get_running_loop()
    started = loop.time()
    warned = False
    while not saved_call.exists():
        waited = loop.time() - started
        if waited > CALL_TIMEOUT:
            print("Timed out waiting for this call to end.")
            return None
        if not warned and waited > AGENT_JOIN_WAIT:
            warned = True
            if not saved_call.exists() and not await agent_joined(lk, room):
                print("No agent has joined. Is `python agent.py dev` running?")
        await asyncio.sleep(POLL)

    print(f"Call ended. Saved {saved_call}")
    return saved_call


def check_agent_version(saved_call: Path) -> None:
    used = json.loads(saved_call.read_text(encoding="utf-8")).get("versions", {}).get("prompt")
    if used and used != prompt_id():
        print("WARNING: the agent used an older prompt. Restart it and repeat this scenario.")


def show(scenario: dict, borrower: dict) -> None:
    """What you need to know to play this call."""
    overdue = borrower["Days Overdue"]
    status = f"{overdue} days overdue" if overdue else "not overdue"
    print(
        f"{scenario['id']}  {scenario['title']}\n"
        f"  You are {borrower['Name']} ({borrower['Language']}), born {borrower['DOB']}\n"
        f"  {borrower['Loan Type']}, EMI {borrower['EMI']}, due {borrower['Due Date']}, {status}"
    )
    for step in scenario["you_play"]:
        print(f"  - {step}")


def summarise(saved_calls: dict[str, Path]) -> None:
    print("\nSummary")
    for scenario_id, saved_call in saved_calls.items():
        path = analysis.record_path(saved_call)
        if not path.exists():
            print(f"  {scenario_id}: no record yet. Run `python analysis.py`")
            continue
        record = json.loads(path.read_text(encoding="utf-8"))
        print(
            f"  {scenario_id}: {record['outcome']}, verified={record['verified']}, "
            f"promise={record['promise_to_pay_date']}, link={record['payment_link_sent']}, "
            f"escalate={record['escalate_to_human']}"
        )


async def run_campaign(run: str, only: list[str]) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", run):
        raise SystemExit("Run names use letters, digits, - and _ only, for example v1")
    scenarios = load_scenarios()
    unknown = set(only) - {s["id"] for s in scenarios}
    if unknown:
        raise SystemExit(f"Unknown scenario IDs: {', '.join(sorted(unknown))}")
    if only:
        scenarios = [s for s in scenarios if s["id"] in only]
    if fillers.missing_audio():
        raise SystemExit("Record the holding phrases first: python fillers.py")

    start_run(run)
    borrowers = {b["ID"]: b for b in load_borrowers()}
    print(f"Run {run}: {len(scenarios)} calls")
    saved_calls: dict[str, Path] = {}

    async with api.LiveKitAPI() as lk:
        for number, scenario in enumerate(scenarios, start=1):
            print(f"\n--- Call {number} of {len(scenarios)} ---")
            show(scenario, borrowers[scenario["borrower_id"]])
            choice = (await asyncio.to_thread(input, "Enter to call, s to skip, q to quit: ")).strip()
            if choice.lower() == "q":
                break
            if choice.lower() == "s":
                continue
            saved_call = await place_call(lk, run, scenario)
            if saved_call:
                check_agent_version(saved_call)
                saved_calls[scenario["id"]] = saved_call

    # Analysis runs after each call on its own; wait only for stragglers before summarising
    for _ in range(int(ANALYSIS_WAIT / POLL)):
        if all(analysis.record_path(path).exists() for path in saved_calls.values()):
            break
        await asyncio.sleep(POLL)
    summarise(saved_calls)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        raise SystemExit("Usage: python caller.py <run> [scenario IDs]   e.g. python caller.py v1")
    load_dotenv()
    asyncio.run(run_campaign(sys.argv[1], sys.argv[2:]))
