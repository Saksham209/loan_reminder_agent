"""Pre-recorded speech, so the caller does not wait in silence: a greeting as soon as they
pick up, and holding phrases while a tool runs.

Record them once, in the agent's own voice, and again after editing a phrase:

    python fillers.py             # everything
    python fillers.py greeting    # only the named groups
"""

import asyncio
import re
import sys
import wave
from pathlib import Path

import aiohttp
from dotenv import load_dotenv
from livekit import rtc
from livekit.agents import AgentSession
from livekit.agents.llm import ChatContext
from livekit.plugins import sarvam

AUDIO_DIR = Path(__file__).parent / "assets" / "fillers"
# Shared with the live agent, so a clip never sounds like a different person
VOICE = {"model": "bulbul:v4-flash", "speaker": "ishita_enhi_customer_expressive"}
SAMPLE_RATE = 24000
PAUSE_AFTER = 0.5  # seconds of silence after a phrase, so the reply does not run into it
LANGUAGE_CODES = {"hi": "hi-IN", "en": "en-IN"}
DEVANAGARI = re.compile(r"[ऀ-ॿ]")

# One of these can play before verification, so none may mention a loan. None may claim
# success either: the tool has not answered yet.
PHRASES = {
    # Played when the person picks up. The model then asks who it is speaking to.
    "greeting": {
        "en": ["Hello, I am Priya, talking on behalf of Lumen Finance."],
        "hi": ["नमस्ते, मैं Priya हूँ, Lumen Finance की तरफ़ से बात कर रही हूँ।"],
    },
    "verify_identity": {
        "en": ["One moment, let me check that.", "Thanks, just a second while I verify."],
        "hi": ["एक second, मैं check करती हूँ।", "जी, एक पल, मैं verify करती हूँ।"],
    },
    "record_promise_to_pay": {
        "en": ["Sure, let me look at that date.", "Okay, one moment while I check the date."],
        "hi": ["जी, मैं वो date देखती हूँ।", "ठीक है, एक second, date check करती हूँ।"],
    },
    "send_payment_link": {
        "en": ["Okay, one moment while I send it.", "Sure, just a second."],
        "hi": ["ठीक है, एक second, भेज रही हूँ।", "जी, बस एक पल।"],
    },
    "transfer_to_human": {
        "en": ["Sure, let me arrange that.", "Okay, one moment."],
        "hi": ["जी बिल्कुल, एक second।", "ठीक है, मैं arrange करती हूँ।"],
    },
}


def audio_path(tool: str, language: str, number: int) -> Path:
    return AUDIO_DIR / f"{tool}_{language}_{number}.wav"


def missing_audio() -> list[Path]:
    return [
        path
        for tool, languages in PHRASES.items()
        for language, texts in languages.items()
        for number in range(1, len(texts) + 1)
        if not (path := audio_path(tool, language, number)).exists()
    ]


def current_language(history: ChatContext, preferred: str) -> str:
    """The language the agent is speaking now, which follows a switch made mid-call."""
    for item in reversed(history.items):
        if item.type == "message" and item.role == "assistant" and item.text_content:
            return "hi" if DEVANAGARI.search(item.text_content) else "en"
    return "hi" if preferred == "Hindi" else "en"


def _read_frames(path: Path) -> list[rtc.AudioFrame]:
    """The recorded clip followed by the pause, in 20 ms frames."""
    with wave.open(str(path), "rb") as file:
        rate, channels = file.getframerate(), file.getnchannels()
        frames = []
        while data := file.readframes(rate // 50):  # 20 ms at a time
            frames.append(rtc.AudioFrame(data, rate, channels, len(data) // (2 * channels)))
    silence = rtc.AudioFrame(bytes(rate // 50 * 2 * channels), rate, channels, rate // 50)
    return frames + [silence] * round(PAUSE_AFTER * 50)


async def _stream(frames: list[rtc.AudioFrame]):
    for frame in frames:
        yield frame


class HoldingPhrases:
    """The recorded clips, loaded once and played in rotation."""

    def __init__(self) -> None:
        self._clips = {
            (tool, language): [
                (text, _read_frames(path))
                for number, text in enumerate(texts, 1)
                if (path := audio_path(tool, language, number)).exists()
            ]
            for tool, languages in PHRASES.items()
            for language, texts in languages.items()
        }
        self._played = 0

    def greet(self, session: AgentSession, preferred_language: str) -> str | None:
        """Play the greeting. It joins the chat history, so the model knows it was said."""
        return self.play(session, "greeting", preferred_language, remember=True)

    def play(
        self, session: AgentSession, tool: str, preferred_language: str, remember: bool = False
    ) -> str | None:
        """Start a clip and return at once, so the tool and the reply run underneath it."""
        language = current_language(session.history, preferred_language)
        clips = self._clips.get((tool, language))
        if not clips:
            return None
        text, frames = clips[self._played % len(clips)]
        self._played += 1
        # Holding phrases stay out of the chat history, so the model never sees or imitates them
        session.say(text, audio=_stream(frames), add_to_chat_ctx=remember)
        return text


async def record(only: list[str] | None = None) -> None:
    """Synthesize the phrases with Sarvam and save each as a WAV file. `only` names groups."""
    unknown = set(only or []) - set(PHRASES)
    if unknown:
        raise SystemExit(f"No such group: {', '.join(unknown)}. Groups: {', '.join(PHRASES)}")
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    async with aiohttp.ClientSession() as http:
        for language, code in LANGUAGE_CODES.items():
            voice = sarvam.TTS(
                **VOICE,
                target_language_code=code,
                speech_sample_rate=SAMPLE_RATE,
                http_session=http,
            )
            for tool, languages in PHRASES.items():
                if only and tool not in only:
                    continue
                for number, text in enumerate(languages[language], 1):
                    frames = [event.frame async for event in voice.synthesize(text)]
                    audio = rtc.combine_audio_frames(frames)
                    path = audio_path(tool, language, number)
                    with wave.open(str(path), "wb") as file:
                        file.setnchannels(audio.num_channels)
                        file.setsampwidth(2)
                        file.setframerate(audio.sample_rate)
                        file.writeframes(bytes(audio.data))
                    print(f"{path.name:36} {audio.duration:.1f} s  {text if language == 'en' else ''}")


if __name__ == "__main__":
    load_dotenv()
    asyncio.run(record(sys.argv[1:] or None))
