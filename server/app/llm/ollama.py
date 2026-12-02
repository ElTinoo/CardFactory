"""Ollama adapter: neutral request → /api/chat request, and response parsing."""

from dataclasses import dataclass
from typing import Any

from app.llm.request import EmbedRequest, LLMRequest


class InvalidLLMResponse(ValueError):
    pass


@dataclass(frozen=True)
class LLMResponse:
    content: str
    thinking: str | None
    prompt_tokens: int | None
    output_tokens: int | None
    done_reason: str | None
    duration_ms: int | None


def to_http(model: str, req: LLMRequest) -> dict[str, Any]:
    options: dict[str, Any] = {"num_ctx": req.num_ctx}
    for key, value in (
        ("temperature", req.temperature),
        ("top_p", req.top_p),
        ("top_k", req.top_k),
        ("num_predict", req.max_tokens),
    ):
        if value is not None:
            options[key] = value

    messages = []
    for m in req.messages:
        msg: dict[str, Any] = {"role": m.role, "content": m.content}
        if m.images:
            msg["images"] = list(m.images)
        messages.append(msg)

    body: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": False,
        "think": req.think,
        "options": options,
    }
    if req.output_schema is not None:
        body["format"] = req.output_schema
    return {"method": "POST", "path": "/api/chat", "body": body}


def embed_to_http(model: str, req: EmbedRequest) -> dict[str, Any]:
    body: dict[str, Any] = {"model": model, "input": list(req.inputs), "truncate": True, "options": {"num_ctx": req.num_ctx}}
    if req.dimensions is not None:
        body["dimensions"] = req.dimensions
    return {"method": "POST", "path": "/api/embed", "body": body}


def parse_response(raw: Any) -> LLMResponse:
    if not isinstance(raw, dict):
        raise InvalidLLMResponse("response is not a JSON object")
    message = raw.get("message")
    if not isinstance(message, dict) or not isinstance(message.get("content"), str):
        raise InvalidLLMResponse("response has no message.content")
    total = raw.get("total_duration")
    return LLMResponse(
        content=message["content"],
        thinking=message.get("thinking") or None,
        prompt_tokens=raw.get("prompt_eval_count"),
        output_tokens=raw.get("eval_count"),
        done_reason=raw.get("done_reason"),
        duration_ms=total // 1_000_000 if isinstance(total, int) else None,
    )
