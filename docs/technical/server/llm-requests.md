---
title: LLM requests and engine adapters
tags: [server, llm]
sources: [server/app/llm/request.py, server/app/llm/ollama.py, server/app/llm/__init__.py]
updated: 2026-12-02
---

# LLM requests and engine adapters

## Neutral request — `llm/request.py`
`LLMRequest` (pydantic, `extra="forbid"`) is what a job stores in `payload_json`, independent of the engine:

| Field | Type | Rule |
|---|---|---|
| `messages` | `[Message]` ≥ 1 | `role` system/user/assistant, `content`, `images` (base64, or `page:<document>:<number>` / `zone:<id>`, rendered at lease time by `reading.attach_images`) |
| `output_schema` | JSON schema or `None` | mandatory for `generate` and `ocr` jobs (checked by `queue.enqueue`) |
| `num_ctx` | int > 0 | **always explicit**: engine defaults are far below what models support |
| `temperature` | 0–2 | optional |
| `top_p`, `top_k` | | optional |
| `think` | bool | reasoning mode |
| `max_tokens` | int | output budget (reasoning included) |

## `EmbedRequest`
For `embed` jobs: `inputs` (texts), `num_ctx` (per text) and `dimensions` (shorter vectors, when the model allows it).
`ollama.embed_to_http` makes it a `POST /api/embed`.

## Translation at lease time — `llm/__init__.py`
`translate(engine, model, request)` returns the final HTTP request `{method, path, body}` that the worker relays
unchanged. `ENGINES = ("ollama",)`; the engine is `Settings.worker_engine`. Translating at lease time (not at enqueue
time) lets the engine change without touching queued jobs.

## Ollama — `llm/ollama.py`
`to_http(model, req)` → `POST /api/chat` with
```json
{"model": "…", "messages": [{"role", "content", "images"?}], "stream": false, "think": true|false,
 "options": {"num_ctx": …, "temperature"?, "top_p"?, "top_k"?, "num_predict"?},
 "format": <output_schema>}
```
`max_tokens` becomes `options.num_predict`; `output_schema` becomes `format` (constrained decoding).

`parse_response(raw)` → `LLMResponse(content, thinking, prompt_tokens, output_tokens, done_reason, duration_ms)`;
`InvalidLLMResponse` if there is no `message.content`. `done_reason == "length"` means the output was truncated
([Generation](generation.md) treats it as an unusable answer).

## Adding an engine
1. A module `llm/<engine>.py` with `to_http` and `parse_response`.
2. Register it in `ENGINES` and `translate`, and in `Settings.worker_engine`'s `Literal`.
3. Allow its inference endpoints in the worker's `engine.ALLOWED`.
4. The response parsing used by `generation.parse_content` must handle the new format.

Planned: an OpenAI-compatible adapter (`/v1/chat/completions`, `response_format`), where the context size is a
launch option of the engine.
