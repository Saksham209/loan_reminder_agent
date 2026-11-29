"""Lets DeepEval's simulator and judge run on a DeepInfra model."""

from deepeval.models import DeepEvalBaseLLM

import deepinfra


class DeepInfraModel(DeepEvalBaseLLM):
    """A DeepInfra model as DeepEval expects one, adding up what it has cost."""

    def __init__(self, model: str, effort: str | None = None) -> None:
        super().__init__(model)
        self.model_id = model  # DeepEval shortens `name` by dropping the part before "/"
        self.effort = effort
        self.cost = 0.0

    def load_model(self):
        return self

    def generate(self, prompt: str, schema=None, **kwargs):
        reply, cost = deepinfra.ask(self.model_id, prompt, schema, effort=self.effort)
        self.cost += cost
        return reply

    async def a_generate(self, prompt: str, schema=None, **kwargs):
        reply, cost = await deepinfra.ask_async(self.model_id, prompt, schema, effort=self.effort)
        self.cost += cost
        return reply

    def get_model_name(self) -> str:
        return self.model_id
