"""OpenAI-compatible & IVO Gateway request schemas."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..accounts.combos import ComboStrategy
from ..core.models import ModelKind


class _Lenient(BaseModel):
    model_config = ConfigDict(extra="allow")


class ChatMessage(_Lenient):
    role: str
    content: str | list[dict[str, Any]] | None = None
    name: str | None = None
    tool_calls: list[dict[str, Any]] | None = None
    tool_call_id: str | None = None


class ChatCompletionRequest(_Lenient):
    model: str | None = None
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    stream_options: dict[str, Any] | None = None
    user: str | None = None
    temperature: float | None = None
    top_p: float | None = None
    max_tokens: int | None = None
    tools: list[dict[str, Any]] | None = None
    tool_choice: Any = None


class ImageGenerationRequest(_Lenient):
    prompt: str = Field(min_length=1)
    model: str | None = None
    n: int = Field(default=1, ge=1, le=4)
    size: str | None = None
    response_format: Literal["url", "b64_json"] = "url"
    background: Literal["auto", "opaque", "transparent"] | None = None
    image: str | list[str] | None = Field(
        default=None, description="Reference image(s) as data URL, http(s) URL or base64 (max 4)")
    async_: bool = Field(default=False, alias="async")
    user: str | None = None


class VideoCreateRequest(_Lenient):
    prompt: str = Field(min_length=1)
    model: str | None = None
    size: str | None = None
    duration: int | None = Field(default=None, ge=1, le=60)
    seconds: int | None = Field(default=None, ge=1, le=60)
    image: str | None = Field(default=None, description="First frame as data URL or http(s) URL")
    input_reference: str | None = None
    webhook_url: str | None = None
    webhook_secret: str | None = None
    idempotency_key: str | None = None


class TaskCreateRequest(_Lenient):
    """General async task payload for ``POST /v1/tasks`` (chat, image, video, brand combos)."""

    model: str | None = None
    prompt: str = Field(default="", description="Task prompt (required unless messages are supplied)")
    messages: list[ChatMessage] | None = None
    duration: int | None = Field(default=None, ge=1, le=60)
    seconds: int | None = Field(default=None, ge=1, le=60)
    ratio: str | None = None
    size: str | None = None
    n: int = Field(default=1, ge=1, le=4)
    images: list[str] | None = None
    image: str | list[str] | None = None
    new_chat: bool = False
    user: str | None = None
    webhook_url: str | None = None
    webhook_secret: str | None = None
    idempotency_key: str | None = None


class AccountCreate(BaseModel):
    label: str = ""
    cookies: dict[str, str] | str | list[dict[str, Any]]
    cookie_expires: dict[str, int] = Field(default_factory=dict)
    enabled: bool = True


class AccountsImportRequest(BaseModel):
    accounts: list[AccountCreate] = Field(min_length=1)


class AccountUpdate(BaseModel):
    label: str | None = None
    enabled: bool | None = None
    cookies: dict[str, str] | list[dict[str, Any]] | str | None = None
    cookie_expires: dict[str, int] | None = None


class ComboCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    account_ids: list[str] = Field(min_length=1)
    strategy: ComboStrategy = "affinity"
    kind: ModelKind = "chat"
    allow_fusion: bool = False


class ComboUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    account_ids: list[str] | None = None
    strategy: ComboStrategy | None = None
    kind: ModelKind | None = None
    allow_fusion: bool = False


class KeyCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    note: str = Field(default="", max_length=500)
    allow: list[str] = Field(default_factory=list)


class KeyUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    note: str | None = Field(default=None, max_length=500)
    revoked: bool | None = None
    allow: list[str] | None = None
