import pytest
from pydantic import ValidationError

from app import llm
from app.llm import ollama
from app.llm.request import LLMRequest

MSG = [{"role": "user", "content": "x"}]


@pytest.mark.parametrize(
    "fields",
    [
        {"messages": MSG},  # num_ctx missing
        {"messages": MSG, "num_ctx": 0},
        {"messages": [], "num_ctx": 4096},
        {"messages": [{"role": "tool", "content": "x"}], "num_ctx": 4096},
        {"messages": MSG, "num_ctx": 4096, "temperature": 3},
        {"messages": MSG, "num_ctx": 4096, "format": {}},  # engine-specific field
    ],
)
def test_request_validation(fields):
    with pytest.raises(ValidationError):
        LLMRequest(**fields)


def test_ollama_translation_minimal():
    http = ollama.to_http("m:1", LLMRequest(messages=MSG, num_ctx=4096))
    assert http == {
        "method": "POST",
        "path": "/api/chat",
        "body": {
            "model": "m:1",
            "messages": MSG,
            "stream": False,
            "think": False,
            "options": {"num_ctx": 4096},
        },
    }


def test_ollama_translation_full():
    req = LLMRequest(
        messages=[
            {"role": "system", "content": "s"},
            {"role": "user", "content": "u", "images": ["aGVsbG8="]},
        ],
        output_schema={"type": "object", "properties": {"a": {"type": "string"}}},
        num_ctx=32768,
        temperature=0.2,
        top_p=0.95,
        top_k=20,
        think=True,
        max_tokens=2048,
    )
    body = llm.translate("ollama", "m:1", req)["body"]
    assert body["think"] is True
    assert body["format"] == req.output_schema
    assert body["options"] == {"num_ctx": 32768, "temperature": 0.2, "top_p": 0.95, "top_k": 20, "num_predict": 2048}
    assert body["messages"] == [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "u", "images": ["aGVsbG8="]},
    ]


def test_translate_unknown_engine():
    with pytest.raises(ValueError):
        llm.translate("tgi", "m", LLMRequest(messages=MSG, num_ctx=1))


def test_parse_response():
    raw = {
        "model": "m:1",
        "message": {"role": "assistant", "content": '{"a": "b"}', "thinking": "hmm"},
        "done": True,
        "done_reason": "stop",
        "total_duration": 2_500_000_000,
        "prompt_eval_count": 120,
        "eval_count": 30,
    }
    r = ollama.parse_response(raw)
    assert (r.content, r.thinking, r.prompt_tokens, r.output_tokens, r.done_reason, r.duration_ms) == (
        '{"a": "b"}',
        "hmm",
        120,
        30,
        "stop",
        2500,
    )


@pytest.mark.parametrize("raw", [[], {}, {"message": {}}, {"message": {"content": 3}}])
def test_parse_response_rejects_malformed(raw):
    with pytest.raises(ollama.InvalidLLMResponse):
        ollama.parse_response(raw)
