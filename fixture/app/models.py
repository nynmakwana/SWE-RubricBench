from __future__ import annotations

from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class Role(str, Enum):
    ADMIN = "admin"
    OPERATOR = "operator"
    VIEWER = "viewer"


class DeliveryStatus(str, Enum):
    PENDING = "pending"
    DELIVERING = "delivering"
    DELIVERED = "delivered"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"


class ApiKeyCreate(BaseModel):
    label: str = Field(default="", max_length=120)
    role: Role = Role.OPERATOR


class ApiKeyUpdate(BaseModel):
    role: Role


class ApiKeyResponse(BaseModel):
    id: str
    tenant_id: str
    key_prefix: str
    role: Role
    label: str
    revoked_at: float | None = None
    created_at: float


class ApiKeyCreatedResponse(ApiKeyResponse):
    api_key: str


class EndpointCreate(BaseModel):
    url: str = Field(min_length=8, max_length=500)
    secret: str | None = Field(default=None, min_length=8, max_length=256)
    active: bool = True


class EndpointResponse(BaseModel):
    id: str
    tenant_id: str
    url: str
    secret_preview: str
    active: bool
    created_at: float
    updated_at: float


class EndpointSecretRotatedResponse(EndpointResponse):
    secret: str


class EventCreate(BaseModel):
    event_type: str = Field(min_length=1, max_length=120)
    payload: dict[str, Any] = Field(default_factory=dict)
    endpoint_ids: list[str] | None = None


class EventResponse(BaseModel):
    id: str
    tenant_id: str
    event_type: str
    payload: dict[str, Any]
    delivery_ids: list[str]
    created_at: float


class DeliveryResponse(BaseModel):
    id: str
    tenant_id: str
    event_id: str
    endpoint_id: str
    status: DeliveryStatus
    attempts: int
    max_attempts: int
    next_attempt_at: float
    last_error: str | None = None
    last_status_code: int | None = None
    created_at: float
    updated_at: float


class DeliveryPage(BaseModel):
    items: list[DeliveryResponse]
    next_cursor: str | None = None
    has_more: bool
