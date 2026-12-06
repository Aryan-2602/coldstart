"""LLM access behind one tiny Protocol, so the writer and judge are testable offline."""
import json
import os
from typing import Protocol


class LLMError(Exception):
    pass


class LLM(Protocol):
    def complete_json(self, system: str, user: str, schema: dict) -> dict: ...


class GeminiLLM:
    """google-genai SDK with schema-constrained JSON output."""

    def __init__(self, model, api_key, temperature=0.4):
        try:
            from google import genai
        except ImportError:
            raise LLMError('google-genai is not installed: pip install -e ".[llm]"')
        self.model, self.temperature = model, temperature
        self._client = genai.Client(api_key=api_key)

    def complete_json(self, system, user, schema):
        from google.genai import types
        resp = self._client.models.generate_content(
            model=self.model, contents=user,
            config=types.GenerateContentConfig(
                system_instruction=system, temperature=self.temperature,
                response_mime_type="application/json", response_json_schema=schema))
        try:
            return json.loads(resp.text)
        except (TypeError, ValueError) as e:
            raise LLMError(f"model returned non-JSON output: {str(resp.text)[:200]!r}") from e


def from_config(cfg):
    c = cfg["llm"]
    if c["provider"] != "gemini":
        raise LLMError(f"unsupported llm.provider {c['provider']!r}")
    model, key = os.environ.get(c["model_env"]), os.environ.get(c["key_env"])
    missing = [n for n, v in ((c["model_env"], model), (c["key_env"], key)) if not v]
    if missing:
        raise LLMError(f"set {' and '.join(missing)} to use the writer")
    return GeminiLLM(model, key, c["temperature"])


class FakeLLM:
    """Scripted responses for tests: each item is a dict (returned), an Exception (raised),
    or a callable(system, user) -> dict. Records every call."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def complete_json(self, system, user, schema):
        self.calls.append({"system": system, "user": user, "schema": schema})
        if not self.responses:
            raise LLMError("FakeLLM: no scripted response left")
        r = self.responses.pop(0) if len(self.responses) > 1 else self.responses[0]
        if isinstance(r, Exception):
            raise r
        return r(system, user) if callable(r) else r
