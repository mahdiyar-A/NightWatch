"""Pick the LLM implementation from settings. Model ids always come from config."""
from __future__ import annotations

from ..config import Settings
from .base import LLM


def build_llm(s: Settings) -> LLM:
    p = s.llm_provider
    if p == "anthropic":
        from .anthropic_llm import AnthropicLLM
        return AnthropicLLM(default_model=s.model_investigator)
    if p == "openai":
        from .openai_compat import OpenAICompatLLM
        if not s.llm_base_url:
            raise ValueError("LLM_PROVIDER=openai needs LLM_BASE_URL (Ollama, Groq, OpenRouter, ...)")
        return OpenAICompatLLM(s.llm_base_url, s.llm_api_key, default_model=s.model_investigator)
    from .fake import FakeLLM
    return FakeLLM()
