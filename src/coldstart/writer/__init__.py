"""coldstart.writer: first-email writer, critic and new-email sender (component 5)."""
from .assemble import Email
from .critic import critique, Verdict
from .llm import FakeLLM, GeminiLLM, LLMConfigError, LLMError, from_config
from .write import write_lead, Result

__all__ = ["Email", "critique", "Verdict", "FakeLLM", "GeminiLLM", "LLMConfigError", "LLMError", "from_config",
           "write_lead", "Result"]
