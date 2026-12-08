"""LLM access behind one tiny Protocol, so the writer and judge are testable offline."""
import json
import os
from typing import Protocol


class LLMError(Exception):
    pass


class LLMConfigError(LLMError):
    """A non-retryable API error (model not found, bad or unauthorized key, invalid argument).
    Retrying or rewriting can't fix it, so the whole compose run stops. `env_var` names the
    setting to fix."""

    def __init__(self, message, env_var=None, code=None):
        super().__init__(message)
        self.env_var, self.code = env_var, code


class LLMTransientError(LLMError):
    """A temporary API failure (5xx, 429, network) that survived every retry. Not a verdict on
    the content: the lead's draft is stored as `error` and the run moves on to the next lead."""


def is_transient(e):
    """5xx, 429 (rate limit / quota) and network errors are worth retrying; nothing else is."""
    if isinstance(e, (TimeoutError, ConnectionError)):
        return True
    try:
        from google.genai import errors
        if isinstance(e, errors.ServerError) or (isinstance(e, errors.ClientError) and e.code == 429):
            return True
    except ImportError:
        pass
    try:
        import httpx
        return isinstance(e, httpx.TransportError)
    except ImportError:
        return False


class RetryingLLM:
    """Wraps an LLM: retries transient errors with exponential backoff inside one call, so a 503
    never spends a rewrite attempt. Raises LLMTransientError when retries run out; everything
    else (content, LLMConfigError) passes straight through."""

    def __init__(self, llm, retries=3, base_delay=2.0, sleep=None, fallback=None, jitter=False, rng=None):
        import random
        import time
        self.llm, self.retries, self.base_delay = llm, retries, base_delay
        self.sleep = sleep or time.sleep
        self.fallback, self.jitter = fallback, jitter
        self.rng = rng or random.Random()
        self.used_fallback = 0

    def _delay(self, i):
        d = self.base_delay * 2 ** i
        return d + (self.rng.uniform(0, d / 2) if self.jitter else 0.0)   # jitter: don't retry in lockstep

    def complete_json(self, system, user, schema):
        for i in range(self.retries + 1):
            try:
                return self.llm.complete_json(system, user, schema)
            except Exception as e:
                if not is_transient(e):
                    raise
                if i == self.retries:
                    if self.fallback is not None:     # one try on the fallback model (GEMINI_FALLBACK_MODEL)
                        try:
                            out = self.fallback.complete_json(system, user, schema)
                            self.used_fallback += 1
                            return out
                        except Exception as fe:
                            if not is_transient(fe):
                                raise
                    raise LLMTransientError(f"{type(e).__name__} after {self.retries + 1} tries"
                                            + (" and the fallback model" if self.fallback is not None else "")
                                            + f": {str(e)[:160]}") from e
                self.sleep(self._delay(i))


def classify_api_error(e, *, model, model_env, key_env):
    """LLMConfigError for non-retryable google-genai errors, else None (content/transient)."""
    try:
        from google.genai import errors
    except ImportError:
        return None
    if not isinstance(e, errors.ClientError):
        return None
    code, status, msg = e.code, (e.status or ""), (e.message or str(e))
    if code in (401, 403) or "api key" in msg.lower():
        return LLMConfigError(f"Gemini rejected the API key ({code} {status}): check {key_env}", key_env, code)
    if code == 404:
        return LLMConfigError(f"Gemini model {model!r} not found (404): set {model_env} to a valid model name",
                              model_env, code)
    if code == 400 or status == "INVALID_ARGUMENT":
        return LLMConfigError(f"Gemini rejected the request as invalid ({code} {status}: {msg[:120]}): "
                              f"check that {model_env}={model!r} supports JSON-schema output", model_env, code)
    return None


class LLM(Protocol):
    def complete_json(self, system: str, user: str, schema: dict) -> dict: ...


class GeminiLLM:
    """google-genai SDK with schema-constrained JSON output."""

    def __init__(self, model, api_key, temperature=0.4, model_env="GEMINI_MODEL", key_env="GEMINI_API_KEY",
                 seed=None):
        try:
            from google import genai
        except ImportError:
            raise LLMError('google-genai is not installed: pip install -e ".[llm]"')
        self.model, self.temperature, self.seed = model, temperature, seed
        self.model_env, self.key_env = model_env, key_env
        self._client = genai.Client(api_key=api_key)

    def complete_json(self, system, user, schema):
        from google.genai import types
        try:
            resp = self._client.models.generate_content(
                model=self.model, contents=user,
                config=types.GenerateContentConfig(
                    system_instruction=system, temperature=self.temperature,
                    **({"seed": self.seed} if getattr(self, "seed", None) is not None else {}),
                    response_mime_type="application/json", response_json_schema=schema))
        except Exception as e:
            fatal = classify_api_error(e, model=self.model, model_env=self.model_env, key_env=self.key_env)
            if fatal:
                raise fatal from e
            raise
        try:
            return json.loads(resp.text)
        except (TypeError, ValueError) as e:
            raise LLMError(f"model returned non-JSON output: {str(resp.text)[:200]!r}") from e


EVAL_KEY_ENV = "GEMINI_EVAL_API_KEY"


def eval_key_env(cfg):
    """`coldstart eval` uses GEMINI_EVAL_API_KEY when it is set, so evals can't use up the production
    quota; otherwise the production key ([llm] key_env)."""
    return EVAL_KEY_ENV if os.environ.get(EVAL_KEY_ENV) else cfg["llm"]["key_env"]


def from_config(cfg, *, temperature=None, seed=None, key_env=None):
    """The configured model. temperature / seed override llm.temperature (tailoring uses 0 and a seed
    so the same lead + bank gives the same resume); key_env overrides [llm] key_env (evals)."""
    c = cfg["llm"]
    if c["provider"] != "gemini":
        raise LLMError(f"unsupported llm.provider {c['provider']!r}")
    key_env = key_env or c["key_env"]
    model, key = os.environ.get(c["model_env"]), os.environ.get(key_env)
    missing = [n for n, v in ((c["model_env"], model), (key_env, key)) if not v]
    if missing:
        raise LLMError(f"set {' and '.join(missing)} to use the writer")
    return GeminiLLM(model, key, c["temperature"] if temperature is None else temperature,
                     model_env=c["model_env"], key_env=key_env, seed=seed)


def writer_from_config(cfg, key_env=None):
    """The first-email writer (and its judge): temperature 0 and the tailoring seed, so one lead gets the
    same email and the same verdict run after run. llm.temperature no longer applies to the writer."""
    return from_config(cfg, temperature=0.0, seed=cfg.get("resume", {}).get("llm_seed"), key_env=key_env)


def fallback_from_config(cfg, *, temperature=None, seed=None, key_env=None):
    """The GEMINI_FALLBACK_MODEL model (same key), or None when it isn't set."""
    c = cfg["llm"]
    key_env = key_env or c["key_env"]
    model, key = os.environ.get("GEMINI_FALLBACK_MODEL"), os.environ.get(key_env)
    if not model or not key:
        return None
    return GeminiLLM(model, key, c["temperature"] if temperature is None else temperature,
                     model_env="GEMINI_FALLBACK_MODEL", key_env=key_env, seed=seed)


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
