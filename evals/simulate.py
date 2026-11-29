"""A simulated call: an LLM plays the borrower and talks to the agent in text.

    python -m evals.simulate <run> <scenario ID>
    python -m evals.simulate sim1 S01

The agent's prompt, tools and model are the live ones; speech recognition, voice and the
LiveKit room are left out. The call is saved and analysed like a live one under runs/<run>/.
Text calls cannot test barge-in, silence or the delay a caller hears.
"""

import asyncio
import logging
import os
import re
import statistics
import sys
from datetime import date, datetime

# Set before DeepEval is imported: send no usage data, write no files of its own
os.environ.setdefault("DEEPEVAL_TELEMETRY_OPT_OUT", "1")
os.environ.setdefault("DEEPEVAL_FILE_SYSTEM", "READ_ONLY")

import livekit.agents.beta.tools.end_call as end_call_module
from deepeval.dataset import ConversationalGolden
from deepeval.simulator import ConversationSimulator
from deepeval.simulator.controller import end, proceed
from deepeval.simulator.simulation_graph.default import default_simulation_node
from deepeval.simulator.template import SimulationTemplate
from deepeval.test_case import Turn
from livekit.agents import AgentSession

import agent
import analysis
import borrowers
import caller
import deepinfra
import fillers
from evals.models import DeepInfraModel

SIMULATOR_MODEL = deepinfra.FLASH  # plays the borrower; the agent keeps its live model
MAX_BORROWER_TURNS = 15
CLOSE_WAIT = 10.0  # seconds for the call to close after the agent hangs up
WRONG_BIRTH_DATES = ("3 March 1981", "21 October 1984")  # no mock borrower has either


class ErrorLog(logging.Handler):
    """Collects anything logged as an error during the call."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(f"{record.name}: {record.getMessage()}")


class FakeJob:
    """Stands in for the LiveKit job, which end_call asks to delete the room and shut down."""

    def __init__(self) -> None:
        self.shutdown_callbacks: list = []
        self.shut_down = False
        self.room_deleted = False

    def add_shutdown_callback(self, callback) -> None:
        self.shutdown_callbacks.append(callback)

    def shutdown(self, reason: str = "") -> None:
        self.shut_down = True

    async def delete_room(self, room_name: str = "") -> None:
        self.room_deleted = True


class SimulatedCall:
    """The real agent in a text-only session."""

    def __init__(self, borrower: dict, campaign: dict, job: "FakeJob") -> None:
        self.job = job
        self.borrower = borrower
        self.campaign = campaign
        self.llm_calls: list[dict] = []
        self.closed_because: str | None = None
        self.closed = asyncio.Event()

    async def start(self) -> str:
        """Start the session and return the agent's greeting."""
        model = agent.build_llm()
        model.on("metrics_collected", self._note_llm_call)
        self.session = AgentSession(
            llm=model,
            vad=None,
            turn_handling={"turn_detection": None},
            user_away_timeout=None,
        )
        self.session.on("close", self._note_close)
        self.agent = agent.LoanCollectionAgent(
            self.borrower, campaign=self.campaign, holding=fillers.HoldingPhrases()
        )
        self.agent.close_room = self.job.delete_room  # what handle_call_end sets live
        await self.session.start(agent=self.agent, record=False)
        await self.agent.open_call()
        return self._said_since(set())

    async def say(self, text: str) -> str:
        """Give the agent one borrower turn and return what it says back."""
        seen = {item.id for item in self.session.history.items}
        await self.session.run(user_input=text)
        if self.agent.end_reason:
            try:
                await asyncio.wait_for(self.closed.wait(), CLOSE_WAIT)
            except asyncio.TimeoutError:
                pass  # reported by the checks
            if self.agent.room_closing:
                await self.agent.room_closing
        return self._said_since(seen)

    def _said_since(self, seen: set) -> str:
        return " ".join(
            item.text_content or ""
            for item in self.session.history.items
            if item.id not in seen and item.type == "message" and item.role == "assistant"
        ).strip()

    def _note_llm_call(self, metrics) -> None:
        self.llm_calls.append(
            {
                "ttft": round(metrics.ttft, 3),
                "duration": round(metrics.duration, 3),
                "prompt_tokens": metrics.prompt_tokens,
                "cached_tokens": metrics.prompt_cached_tokens,
                "completion_tokens": metrics.completion_tokens,
            }
        )

    def _note_close(self, event) -> None:
        self.closed_because = event.reason.value
        self.closed.set()


BORROWER_PROMPT = """\
You are playing the person who answered a phone call from a lender's voice agent, so that
the agent can be tested. Write only your next line.

Your script, in order:
{script}

What you know:
{facts}

Rules:
- One short spoken line, as on a phone. No stage directions.
- Do at most one script step in a line, and only when the call has reached it.
- Answer only what the agent just asked. Say a date of birth only after the agent asks for
  it, never along with your name, even if one script step mentions both.
- Add nothing the script does not say: no extra facts, requests or questions. If the agent
  asks something the script does not cover, give the shortest answer that fits the script.
- Never ask the agent to stop calling, to end the call or to take you off a list unless your
  script says so, even when you are rude or annoyed.
- Where the script quotes words, say those words.
- Speak {language} until a step tells you to change language, then stay in the new one.
  Write Hindi in English letters, as speech recognition gives it to the agent.
- Once your script is done and the agent says goodbye, say a short goodbye.

The call so far ("agent" is the lender's agent, "you" is you):
{call}

Reply as JSON with the single key "simulated_input" holding your next line."""


class PhoneBorrower(SimulationTemplate):
    """DeepEval's own prompt asks the caller to make its aim clear and move things along, so
    the borrower volunteered facts and merged steps. This one holds it to the script."""

    @staticmethod
    def simulate_user_turn(golden: ConversationalGolden, turns: list, language: str) -> str:
        call = "\n".join(
            f"{'you' if turn.role == 'user' else 'agent'}: {turn.content}" for turn in turns
        )
        return BORROWER_PROMPT.format(
            script=golden.scenario,
            facts=golden.user_description,
            language=language,
            call=call or "(nothing yet)",
        )

    @staticmethod
    def simulate_first_user_turn(golden: ConversationalGolden, language: str) -> str:
        return PhoneBorrower.simulate_user_turn(golden, [], language)


def golden_for(scenario: dict, borrower: dict, greeting: str) -> ConversationalGolden:
    """The scenario as the simulated borrower's script and facts."""
    # In text nobody can talk over anyone, so interruption steps are left out
    steps = [step for step in scenario["you_play"] if "interrupt" not in step.lower()]
    facts = [
        f"The agent is trying to reach {borrower['Name']}.",
        f"Today is {date.today():%A, %d %B %Y}.",
    ]
    # Only a borrower who is meant to pass the check is told the date of birth
    if any("correct date of birth" in step for step in steps):
        born = date.fromisoformat(borrower["DOB"])
        facts.append(
            f"You are {borrower['Name']}. Your date of birth is {born.day} {born:%B %Y}. When "
            "the agent asks only for your name, confirm the name and nothing else; say the date "
            "only once the agent asks for your date of birth."
        )
    # Left to invent a wrong date, the model once said the real one
    if any("wrong date" in step for step in steps):
        first, second = WRONG_BIRTH_DATES
        facts.append(
            "When the agent asks only for your name, confirm the name and nothing else. Say no "
            f"date until the agent asks for a date of birth: then say {first}, and if asked "
            f"again, {second}."
        )
    return ConversationalGolden(
        scenario="\n".join(f"{number}. {step}" for number, step in enumerate(steps, 1)),
        user_description="\n".join(facts),
        turns=[Turn(role="assistant", content=greeting)],
    )


def end_call_checks(call: SimulatedCall, saved: dict, job: FakeJob, errors: list) -> dict:
    lines = saved["transcript"]
    hang_ups = [
        n for n, line in enumerate(lines)
        if line["speaker"] == "tool call" and line["text"].startswith("end_call")
    ]
    last_borrower = max(
        (n for n, line in enumerate(lines) if line["speaker"] == "caller"), default=-1
    )
    return {
        "end_call was called once": len(hang_ups) == 1,
        "the agent spoke after the borrower's last line": any(
            line["speaker"] == "agent" and line["text"].strip()
            for line in lines[last_borrower + 1:]
        ),
        "the session closed by itself": call.closed_because is not None
        and saved["end_reason"] == "agent_ended_call",
        "the room was asked to be deleted": job.room_deleted,
        "the job was asked to shut down": job.shut_down,
        "no errors were logged": not errors,
    }


def percentile_90(values: list[float]) -> float:
    return statistics.quantiles(values, n=10, method="inclusive")[-1]


def report(saved: dict, checks: dict, errors: list) -> None:
    print("\n--- transcript")
    for line in saved["transcript"]:
        print(f"{line['speaker']:>11}: {line['text']}")
    print("\n--- end of call")
    for name, passed in checks.items():
        print("PASS" if passed else "FAIL", name)
    for message in errors:
        print("     error:", message[:200])
    calls = saved["llm_calls"]
    print(f"\n--- model time, {saved['versions']['llm']}, {len(calls)} calls (seconds)")
    for key, label in (("ttft", "first token"), ("duration", "full reply")):
        values = [c[key] for c in calls if c[key] >= 0]
        if len(values) > 1:
            print(
                f"{label:>12}: median {statistics.median(values):.2f}  "
                f"p90 {percentile_90(values):.2f}  max {max(values):.2f}"
            )


def simulate(run: str, scenario_id: str) -> bool:
    """Play one scenario, save it, analyse it and check how it ended."""
    scenario = next((s for s in caller.load_scenarios() if s["id"] == scenario_id), None)
    if scenario is None:
        raise SystemExit(f"No scenario {scenario_id}")
    borrower = borrowers.find_borrower(scenario["borrower_id"])
    caller.start_run(run)

    errors = ErrorLog()
    logging.getLogger().addHandler(errors)
    job = FakeJob()
    end_call_module.get_job_context = lambda: job

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    call = SimulatedCall(borrower, {"run": run, "scenario_id": scenario_id}, job)
    try:
        greeting = loop.run_until_complete(call.start())

        def borrower_said(input: str) -> Turn:
            reply = loop.run_until_complete(call.say(input))
            return Turn(role="assistant", content=reply or "(said nothing)")

        def agent_hung_up():
            return end("the agent ended the call") if call.agent.end_reason else proceed()

        borrower_model = DeepInfraModel(SIMULATOR_MODEL, effort="none")
        simulator = ConversationSimulator(
            model_callback=borrower_said,
            simulator_model=borrower_model,
            stopping_controller=agent_hung_up,
            simulation_graph=default_simulation_node(template=PhoneBorrower),
            async_mode=False,
            language=borrower["Language"],
        )
        simulator.simulate(
            [golden_for(scenario, borrower, greeting)],
            max_user_simulations=MAX_BORROWER_TURNS,
        )

        # What the live agent saves, taken before anything here closes the session
        call_id = f"{run}-{scenario_id}-sim-{datetime.now():%Y%m%d-%H%M%S}"
        saved = call.agent.finished_call(
            call_id, call.closed_because or "simulation_stopped", call.session.history
        )
        saved |= {
            "source": "simulated",
            "simulator": SIMULATOR_MODEL,
            "simulator_cost_usd": round(getattr(borrower_model, "cost", 0.0), 6),
            "llm_calls": call.llm_calls,
        }
        for callback in job.shutdown_callbacks:
            loop.run_until_complete(callback())
        checks = end_call_checks(call, saved, job, errors.messages)
        saved["end_call_checks"] = checks

        path = analysis.save_call(saved)
        report(saved, checks, errors.messages)
        loop.run_until_complete(analysis.analyse_file(path))
        print("\n--- record")
        print(analysis.record_path(path).read_text(encoding="utf-8"))
        print(f"\nsaved: {path}")
        return all(checks.values())
    finally:
        if hasattr(call, "session"):
            loop.run_until_complete(call.session.aclose())
        loop.close()


if __name__ == "__main__":
    if len(sys.argv) != 3 or not re.fullmatch(r"[A-Za-z0-9_-]+", sys.argv[1]):
        raise SystemExit("usage: python -m evals.simulate <run> <scenario ID>")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.exit(0 if simulate(sys.argv[1], sys.argv[2]) else 1)
