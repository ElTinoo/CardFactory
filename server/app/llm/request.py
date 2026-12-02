"""Engine-neutral description of an LLM call, stored in jobs.payload_json."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["system", "user", "assistant"]
    content: str
    # Base64-encoded images, or "page:<document>:<number>" / "zone:<id>", rendered when the job is leased (app/reading.py).
    images: list[str] = []


class LLMRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    messages: list[Message] = Field(min_length=1)
    # JSON schema the output must follow (required for generate and ocr jobs).
    output_schema: dict[str, Any] | None = None
    # Context size, always explicit: engine defaults are far below what the model supports.
    num_ctx: int = Field(gt=0)
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, gt=0, le=1)
    top_k: int | None = Field(default=None, gt=0)
    think: bool = False
    max_tokens: int | None = Field(default=None, gt=0)


class EmbedRequest(BaseModel):
    """Texts to turn into vectors (`embed` jobs)."""

    model_config = ConfigDict(extra="forbid")

    inputs: list[str] = Field(min_length=1)
    num_ctx: int = Field(gt=0)  # per text; a longer one is cut by the engine
    dimensions: int | None = Field(default=None, gt=0)  # shorter vectors, for models that allow it
