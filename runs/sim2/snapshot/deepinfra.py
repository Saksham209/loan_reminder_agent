"""DeepSeek models on DeepInfra, for the work no caller waits for: the simulated borrower,
the call analysis and the eval judge. DeepInfra serves them serverlessly through an
OpenAI-style API, so a slow answer is expected and fine. The live agent stays on Claude
(agent.build_llm).

Needs DEEPINFRA_API_KEY in .env.
"""

import os

from openai import AsyncOpenAI, OpenAI
from pydantic import BaseModel

BASE_URL = "https://api.deepinfra.com/v1/openai"
FLASH = "deepseek-ai/DeepSeek-V4-Flash-0731"  # simulated borrower and call analysis
PRO = "deepseek-ai/DeepSeek-V4-Pro-0813"  # eval judge
TIMEOUT = 600.0  # seconds for one request; reasoning replies have taken over 200 s
RETRIES = 2  # after errors and timeouts; the SDK waits longer each time
ATTEMPTS = 2  # asked again when a reply does not fit the schema
MAX_TOKENS = 16000  # room for reasoning as well as the answer


def client_settings() -> dict:
    key = os.getenv("DEEPINFRA_API_KEY") or os.getenv("DEEPINFRA_TOKEN")
    if not key:
        raise RuntimeError("Set DEEPINFRA_API_KEY in .env")
    return {
        "api_key": key,
        "base_url": os.getenv("DEEPINFRA_BASE_URL", BASE_URL),
        "timeout": TIMEOUT,
        "max_retries": RETRIES,
    }


def request(model: str, prompt: str, schema, system: str | None, effort: str | None) -> dict:
    messages = [{"role": "system", "content": system}] if system else []
    messages.append({"role": "user", "content": prompt})
    arguments = {"model": model, "messages": messages, "max_tokens": MAX_TOKENS}
    if effort:  # how much the model reasons first: none, low or high
        arguments["reasoning_effort"] = effort
    if schema:
        arguments["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema.__name__,
                "strict": True,
                "schema": schema.model_json_schema(),
            },
        }
    return arguments


def cost_of(completion) -> float:
    """Dollars, as DeepInfra estimates it on each reply."""
    usage = completion.usage
    return ((usage.model_extra or {}).get("estimated_cost") or 0.0) if usage else 0.0


def read(completion, schema: type[BaseModel] | None):
    """The reply as text, or as the schema. Raises ValueError if it does not fit."""
    choice = completion.choices[0]
    if choice.finish_reason == "length":
        raise ValueError("reply cut off at MAX_TOKENS")
    text = choice.message.content or ""
    return schema.model_validate_json(text) if schema else text


def ask(
    model: str,
    prompt: str,
    schema: type[BaseModel] | None = None,
    system: str | None = None,
    effort: str | None = None,
):
    """(reply, cost in dollars)."""
    cost = 0.0
    with OpenAI(**client_settings()) as client:
        for attempt in range(1, ATTEMPTS + 1):
            completion = client.chat.completions.create(
                **request(model, prompt, schema, system, effort)
            )
            cost += cost_of(completion)
            try:
                return read(completion, schema), cost
            except ValueError:
                if attempt == ATTEMPTS:
                    raise


async def ask_async(
    model: str,
    prompt: str,
    schema: type[BaseModel] | None = None,
    system: str | None = None,
    effort: str | None = None,
):
    """The same as ask, without blocking the event loop."""
    cost = 0.0
    async with AsyncOpenAI(**client_settings()) as client:
        for attempt in range(1, ATTEMPTS + 1):
            completion = await client.chat.completions.create(
                **request(model, prompt, schema, system, effort)
            )
            cost += cost_of(completion)
            try:
                return read(completion, schema), cost
            except ValueError:
                if attempt == ATTEMPTS:
                    raise
