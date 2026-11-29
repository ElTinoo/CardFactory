"""Engine-neutral LLM requests and their translation for each engine."""

from typing import Any

from app.llm import ollama
from app.llm.request import LLMRequest

ENGINES = ("ollama",)


def translate(engine: str, model: str, request: LLMRequest) -> dict[str, Any]:
    """Final HTTP request ({method, path, body}) the worker relays as-is."""
    if engine == "ollama":
        return ollama.to_http(model, request)
    raise ValueError(f"unknown engine: {engine!r}")
