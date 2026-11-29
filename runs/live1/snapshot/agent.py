import logging

import asyncio
import hashlib
import json
import os
import shutil
import time
from datetime import date, timedelta
from pathlib import Path

from dotenv import load_dotenv

from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    cli,
    inference,
    llm,
)
from livekit.agents.beta.tools import EndCallTool
from livekit.agents.llm import ToolError, function_tool
from livekit.agents.voice import CloseEvent, UserStateChangedEvent
from livekit.plugins import anthropic, sarvam

import analysis
import borrowers
import fillers

logger = logging.getLogger("loan-reminder-agent")

load_dotenv()

SYSTEM_PROMPT = Path("prompts/system_prompt.md").read_text(encoding="utf-8")
PROMPT_ID = hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest()[:8]
LLM_MODEL = "claude-sonnet-4-6"
TTS_LANGUAGES = {"Hindi": "hi-IN", "English": "en-IN"}
RING_TIMEOUT = 120.0  # seconds to wait for the borrower to pick up
LATENCY_KEYS = (
    "end_of_turn_delay",
    "transcription_delay",
    "llm_node_ttft",
    "llm_node_ttfs",  # until the first full sentence reached the TTS
    "tts_node_ttfb",
    "e2e_latency",
)
AGENT_NAME = "Priya"
MAX_VERIFY_ATTEMPTS = 2
CALENDAR_DAYS = 35
CHECK_IN_WAIT = 10.0  # seconds between the first and the last silence check-in
LATE_PAYMENT_WINDOW_DAYS = 28  # how long after the due date a payment date is still accepted
MOCK_TOOL_DELAY = 1.5  # seconds the mock tools wait, to stand in for a real backend
# Quiet time after which Sarvam sends the final transcript. Its own default is 1000 ms;
# too low a value cuts a sentence at a short pause.
STT_SILENCE_MS = 300
# The longest wait after the caller stops, used when the turn detector thinks they may go
# on. LiveKit's default is 2.5 s. Shorter risks answering during a pause.
MAX_END_OF_TURN_WAIT = 0.8

END_CALL_EXTRA = (
    "Say your one short goodbye in this same reply, before calling this tool: nothing can be "
    "said after it."
)
GOODBYE_BUFFER = 0.5  # seconds after the goodbye finishes before the room closes
# Used when the recorded greeting has played, and when there is no recording
CONFIRM_INSTRUCTIONS = (
    "Your recorded greeting has just played, giving your name and Lumen Finance. Do not "
    "greet or introduce yourself again. Ask in one short sentence whether you are speaking "
    "with the person in your user data."
)
GREETING_INSTRUCTIONS = (
    "Greet the user and confirm the person who has picked up the phone is the same as in "
    "user data"
)


def build_llm() -> llm.LLM:
    """The model behind live and simulated calls. Change the provider here."""
    return anthropic.LLM(model=LLM_MODEL, caching="ephemeral")


def format_date(day: date) -> str:
    return f"{day:%A}, {day.day} {day:%B %Y}"


def latest_payment_date(due: date, today: date) -> date:
    """The last promise date to accept: the due date, or the late window once overdue."""
    if today <= due:
        return due
    # Past the window as well: only today can still be accepted
    return max(due + timedelta(days=LATE_PAYMENT_WINDOW_DAYS), today)


def build_instructions(borrower: dict, today: date) -> str:
    """Fill the prompt template. No date of birth or loan details go in here."""
    upcoming = [today + timedelta(days=n) for n in range(1, CALENDAR_DAYS + 1)]
    return SYSTEM_PROMPT.format(
        agent_name=AGENT_NAME,
        borrower_name=borrower["Name"],
        preferred_language=borrower["Language"],
        today_spoken=format_date(today),
        today_iso=today.isoformat(),
        calendar="\n".join(f"{format_date(d)} = {d.isoformat()}" for d in upcoming),
    )


def transcript_of(history: llm.ChatContext) -> list[dict]:
    lines = []
    for item in history.items:
        if item.type == "message" and item.role in ("user", "assistant"):
            speaker = "caller" if item.role == "user" else "agent"
            line = {"speaker": speaker, "text": item.text_content or ""}
            line["at"] = round(item.created_at, 3)
            # Per-turn timings in seconds, as measured by LiveKit
            latency = {k: round(item.metrics[k], 3) for k in LATENCY_KEYS if k in item.metrics}
            if latency:
                line["latency"] = latency
            if item.interrupted:
                line["interrupted"] = True
            lines.append(line)
        elif item.type == "function_call":
            lines.append({"speaker": "tool call", "text": f"{item.name} {item.arguments}"})
        elif item.type == "function_call_output":
            lines.append({"speaker": "tool result", "text": item.output})
    return lines


class LoanCollectionAgent(Agent):
    def __init__(
        self,
        borrower: dict,
        campaign: dict | None = None,
        holding: fillers.HoldingPhrases | None = None,
    ) -> None:
        super().__init__(
            instructions=build_instructions(borrower, date.today()),
            tools=[
                EndCallTool(
                    extra_description=END_CALL_EXTRA,
                    end_instructions=None,  # no second reply: the goodbye comes with the call
                    delete_room=False,  # done here, ahead of LiveKit's shutdown steps
                    on_tool_called=self._note_agent_hangup,
                )
            ],
        )

        self.borrower = borrower
        self.campaign = campaign or {}  # run and scenario, when caller.py placed the call
        self.verified = False
        self.attempts_left = MAX_VERIFY_ATTEMPTS
        self.promise_date: date | None = None  # the latest date the person gave
        self.promise_accepted = False
        self.window_explained = False
        self.payment_link_sent = False
        self.handoff_reason: str | None = None
        self.end_reason: str | None = None
        self.holding = holding
        self.holding_played: list[dict] = []
        self.spoke_before: dict[str, bool] = {}  # tool name: did the model speak first?
        self.close_room = None  # set by handle_call_end: deletes the LiveKit room
        self.room_closing: asyncio.Task | None = None

    async def _note_agent_hangup(self, event) -> None:
        self.end_reason = self.end_reason or "agent_ended_call"
        # Runs once the goodbye spoken with this tool call has finished playing
        event.ctx.speech_handle.add_done_callback(self._goodbye_played)

    def _goodbye_played(self, _speech) -> None:
        if self.close_room:
            self.room_closing = asyncio.create_task(self._close_room_soon())

    async def _close_room_soon(self) -> None:
        # Left to LiveKit, the room goes only after the session has closed and its report
        # has been uploaded, about 8 seconds later
        await asyncio.sleep(GOODBYE_BUFFER)
        await self.close_room()

    async def open_call(self) -> None:
        """Greet from the recording, so the person hears a voice at once, then have the model
        ask who has picked up. It prepares that question while the greeting plays."""
        greeted = self.holding and self.holding.greet(self.session, self.borrower["Language"])
        await self.session.generate_reply(
            instructions=CONFIRM_INSTRUCTIONS if greeted else GREETING_INSTRUCTIONS
        )

    async def llm_node(self, chat_ctx, tools, model_settings):
        """The usual model call, noting whether the model says something before a tool call."""
        spoke = False
        async for chunk in Agent.default.llm_node(self, chat_ctx, tools, model_settings):
            delta = getattr(chunk, "delta", None)
            if delta is not None:
                spoke = spoke or bool((delta.content or "").strip())
                for call in delta.tool_calls:
                    self.spoke_before[call.name] = spoke  # set before the tool runs
            yield chunk

    def _hold(self, tool: str) -> None:
        """Play a recorded phrase while the tool runs and the model prepares its reply."""
        # If the model has just spoken, a phrase on top would be two lines back to back
        if self.spoke_before.pop(tool, False) or self.holding is None:
            return
        text = self.holding.play(self.session, tool, self.borrower["Language"])
        if text:
            self.holding_played.append({"tool": tool, "text": text, "at": round(time.time(), 3)})

    def finished_call(self, call_id: str, closed_because: str, history: llm.ChatContext) -> dict:
        """Everything the post-call analysis needs."""
        return {
            "call_id": call_id,
            "run": self.campaign.get("run"),
            "scenario_id": self.campaign.get("scenario_id"),
            "call_date": date.today().isoformat(),
            "borrower_id": self.borrower["ID"],
            # What the agent was given, so evals can check what it said (no date of birth)
            "loan": {
                key: self.borrower[key]
                for key in ("Loan Type", "EMI", "Due Date", "Days Overdue", "Language")
            },
            "versions": {"llm": LLM_MODEL, "prompt": PROMPT_ID},
            "verified": self.verified,
            "promise_date": self.promise_date.isoformat() if self.promise_date else None,
            "promise_accepted": self.promise_accepted,
            "payment_link_sent": self.payment_link_sent,
            "handoff_reason": self.handoff_reason,
            "end_reason": self.end_reason or closed_because,
            "holding_phrases": self.holding_played,
            "transcript": transcript_of(history),
        }

    @function_tool
    async def verify_identity(self, date_of_birth: str) -> str:
        """Check a date of birth against the lender's record. Call this only after the
        person has confirmed they are the borrower and has said their date of birth.

        Args:
            date_of_birth: The date the person said, as YYYY-MM-DD.
        """
        if self.attempts_left == 0:
            return "Not verified. No attempts left. Do not share any account details."

        try:
            given = date.fromisoformat(date_of_birth)
        except ValueError:
            raise ToolError("Send the date of birth as YYYY-MM-DD. No attempt was used.") from None

        self._hold("verify_identity")
        await asyncio.sleep(MOCK_TOOL_DELAY)
        if given != date.fromisoformat(self.borrower["DOB"]):
            self.attempts_left -= 1
            logger.info("identity check failed, attempts left: %d", self.attempts_left)
            return (
                f"Not verified. Attempts left: {self.attempts_left}. "
                "Do not share any account details."
            )

        self.verified = True
        logger.info("identity check passed")
        return self._loan_details()

    def _loan_details(self) -> str:
        b = self.borrower
        due = date.fromisoformat(b["Due Date"])
        details = (
            f"Verified. Loan type: {b['Loan Type']}. EMI: {b['EMI']} rupees. "
            f"Due date: {format_date(due)}."
        )
        if b["Days Overdue"] is None:
            return f"{details} Not overdue: this is a reminder before the due date."

        today = date.today()
        window = f"Payment is accepted up to {LATE_PAYMENT_WINDOW_DAYS} days after the due date"
        if (today - due).days > LATE_PAYMENT_WINDOW_DAYS:
            window += ", and that has passed, so only today can be accepted"
        return (
            f"{details} Overdue by {b['Days Overdue']} days. {window}. "
            f"Latest payable date: {format_date(latest_payment_date(due, today))}. "
            "Tell them this before you ask when they will pay."
        )

    @function_tool
    async def record_promise_to_pay(self, payment_date: str) -> str:
        """Check and note the date by which the person says they will pay. Call it as soon as
        they agree to a day, including a plain yes to a date you named, and again if they
        change it. Never call it in the same turn as a question asking them to confirm it.

        Args:
            payment_date: The date they will pay by, as YYYY-MM-DD.
        """
        if not self.verified:
            return "Not noted. Verify the person's identity first."

        try:
            promised = date.fromisoformat(payment_date)
        except ValueError:
            raise ToolError("Send the date as YYYY-MM-DD.") from None

        self._hold("record_promise_to_pay")
        await asyncio.sleep(MOCK_TOOL_DELAY)
        today = date.today()
        if promised < today:
            return (
                f"Not noted: that date has passed. Today is {format_date(today)}. "
                "Ask which date they mean."
            )

        latest = latest_payment_date(date.fromisoformat(self.borrower["Due Date"]), today)
        self.promise_date = promised
        self.promise_accepted = promised <= latest
        logger.info("promise date %s, accepted: %s", promised, self.promise_accepted)

        if self.promise_accepted:
            return (
                f"Accepted: {format_date(promised)}. "
                "Now ask whether they want a payment link."
            )
        if self.window_explained:
            return (
                "Not accepted. They have already been asked once, so do not ask again and "
                "do not send a link. Offer to pass them to a team member."
            )
        self.window_explained = True
        return (
            "Not accepted: that date is beyond the payable window. The latest date you can "
            f"note is {format_date(latest)}. Remind them of this and ask once whether they can "
            "pay on or before it. It is not an extension. Do not offer the payment link yet."
        )

    @function_tool
    async def send_payment_link(self) -> str:
        """Send the person a payment link. Call it only after record_promise_to_pay has
        accepted a date and the person has said yes to receiving the link.
        """
        if not self.verified:
            logger.info("user asking payment link before verification")
            return "The user is not verified yet, ask their verification details and only then send payment link if requested"
        if not self.promise_accepted:
            return "Not sent. First get a payment date accepted with record_promise_to_pay."

        # Only now that the link will really be sent
        self._hold("send_payment_link")
        await asyncio.sleep(MOCK_TOOL_DELAY)
        logger.info("Sending payment link to the user")
        self.payment_link_sent = True
        return "The payment link has been sent. Ask them to confirm they received it."

    @function_tool
    async def transfer_to_human(self, reason: str) -> str:
        """Pass this call to a human team member. Call it as soon as the person asks for a
        human, or says yes after you offered one because you could not answer or resolve
        something. Do not call it if they have neither asked nor agreed.

        Examples of when to call it:
        - Person: "Can I speak to your supervisor?"
        - You: "I don't have that. Shall I pass you to a team member?" Person: "Yes."

        Args:
            reason: What the team member needs to help with, in one sentence.
        """
        self._hold("transfer_to_human")
        # Mock handoff: nothing connects a human to the call
        self.handoff_reason = reason
        logger.info("handoff requested: %s", reason)
        return (
            "The call has been transferred. Tell the person that a human agent will join "
            "the call soon, then drop off: say goodbye and call end_call."
        )


def watch_silence(session: AgentSession, agent: LoanCollectionAgent) -> None:
    """Check in twice when the person goes quiet; the second check-in ends the call."""
    task: asyncio.Task[None] | None = None

    async def check_in() -> None:
        logger.info("user idle: first check-in")
        await session.generate_reply(
            instructions="The person has not responded. Check-in one of two."
        )
        await asyncio.sleep(CHECK_IN_WAIT)
        logger.info("user still idle: last check-in, then hanging up")
        await session.generate_reply(
            instructions="The person has not responded. Check-in two of two, the last one: "
            "say you will try again later and say goodbye."
        )
        agent.end_reason = "silence"
        session.shutdown()

    def stop() -> None:
        nonlocal task
        if task is not None:
            task.cancel()
            task = None

    @session.on("user_state_changed")
    def _on_user_state_changed(ev: UserStateChangedEvent) -> None:
        nonlocal task
        # Any sign of the person (speaking or listening again) resets the check-ins
        if ev.new_state != "away":
            stop()
        elif task is None or task.done():
            task = asyncio.create_task(check_in())

    session.on("close", lambda _: stop())


def keep_recording(ctx: JobContext, call_path: Path) -> None:
    """Copy LiveKit's audio of the call (borrower on the left, agent on the right) beside
    the saved call. LiveKit writes it to a temporary folder that goes when the job ends."""
    source = ctx.session_directory / "audio.ogg"
    if not source.exists():
        logger.warning("no audio was recorded for %s", call_path.stem)
        return
    target = call_path.parent.parent / "audio" / f"{call_path.stem}.ogg"
    target.parent.mkdir(exist_ok=True)
    shutil.copyfile(source, target)
    logger.info("audio saved to %s", target)


def handle_call_end(ctx: JobContext, session: AgentSession, agent: LoanCollectionAgent) -> None:
    """For every kind of ending: save the call, leave the room, keep its audio, analyse it."""
    saved: list[Path] = []
    agent.close_room = ctx.delete_room

    @session.on("close")
    def _on_close(ev: CloseEvent) -> None:
        # caller.py waits for a file named after the room it created
        call_id = ctx.job.room.name if agent.campaign.get("run") else ctx.job.id
        call = agent.finished_call(call_id, ev.reason.value, session.history)
        saved.append(analysis.save_call(call))
        # A caller hang-up closes the session but not the job, so leave the room now
        ctx.shutdown(reason=ev.reason.value)

    async def analyse_after_call() -> None:
        # Shutdown callbacks run after the agent has left the room, and after LiveKit has
        # finished writing the audio
        for path in saved:
            try:
                keep_recording(ctx, path)
            except Exception:
                logger.exception("could not save the audio of %s", path.stem)
            try:
                await analysis.analyse_file(path)
            except Exception:
                logger.exception("analysis failed; retry with: python analysis.py")

    ctx.add_shutdown_callback(analyse_after_call)


# If the worker itself is stopping, give the post-call analysis time to finish. Its model
# runs serverlessly and can be slow.
server = AgentServer(shutdown_process_timeout=180.0)


@server.rtc_session()
async def entrypoint(ctx: JobContext):

    # caller.py names the borrower in the room metadata. Other rooms use BORROWER_ID.
    campaign = json.loads(ctx.job.room.metadata or "{}")
    borrower = borrowers.find_borrower(
        campaign.get("borrower_id") or os.getenv("BORROWER_ID", "B001")
    )
    logger.info("calling borrower %s", borrower["ID"])

    session = AgentSession(
        userdata=borrower,
        # stt=inference.STT("deepgram/nova-3", language="multi"),
        # Sarvam's realtime endpoint. sarvam.STT uses its older streaming one.
        stt=sarvam.STTRealtime(
            model="saaras:v4",
            mode="codemix",
            language="en-IN",  # what sarvam.STT used by default
            vad_min_silence_ms=STT_SILENCE_MS,
        ),
        llm=build_llm(),
        tts=sarvam.TTS(
            **fillers.VOICE,
            target_language_code=TTS_LANGUAGES.get(borrower["Language"], "hi-IN"),
        ),
        turn_handling={"endpointing": {"max_delay": MAX_END_OF_TURN_WAIT}},
    )

    if fillers.missing_audio():
        logger.warning("holding phrases are not recorded: run `python fillers.py`")
    agent = LoanCollectionAgent(borrower, campaign=campaign, holding=fillers.HoldingPhrases())
    watch_silence(session, agent)
    handle_call_end(ctx, session, agent)

    await session.start(
        agent=agent,
        room=ctx.room,
    )

    # Outbound call: say nothing until the person has picked up
    try:
        await asyncio.wait_for(ctx.wait_for_participant(), RING_TIMEOUT)
    except asyncio.TimeoutError:
        agent.end_reason = "no_answer"
        session.shutdown()
        return

    await agent.open_call()


if __name__ == "__main__":
    cli.run_app(server)
