from pydantic import BaseModel, EmailStr, Field, field_validator, model_validator
import os
from urllib.parse import urlsplit
from versioning import MAX_VERSION_LENGTH
from datetime import datetime
from uuid import UUID
from typing import Literal, Optional


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=8)

    @field_validator('password')
    @classmethod
    def password_bytes(cls, value):
        if len(value.encode('utf-8')) > 72:
            raise ValueError('Password must not exceed 72 UTF-8 bytes')
        return value


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"


class ApiKeyCreate(BaseModel):
    rate_limit_per_min: int = Field(default=60, ge=1, le=1000)


class ApiKeyResponse(BaseModel):
    key: str
    rate_limit_per_min: int


class ApiKeyListItem(BaseModel):
    id: UUID
    created_at: datetime | None
    rate_limit_per_min: int
    revoked: bool


DEFAULT_WORKER_ENDPOINTS = ('http://doc-ocr-worker:8001/infer,http://asr-worker:8002/infer,'
                            'doc-ocr-worker:50051,asr-worker:50051')


class ModelRoute(BaseModel):
    worker_name: str = Field(min_length=1)
    protocol: Literal["http", "grpc"]
    endpoint: str
    supports_streaming: bool = False
    canary_percent: int = Field(default=0, ge=0, le=100)
    description: Optional[str] = None

    @model_validator(mode='after')
    def validate_route(self):
        if not self.worker_name.strip() or self.worker_name != self.worker_name.strip():
            raise ValueError('A nonempty worker identifier is required')
        allowed = os.getenv('MODEL_MESH_WORKER_ENDPOINTS', DEFAULT_WORKER_ENDPOINTS).split(',')
        endpoint = self.endpoint
        if (endpoint not in allowed or any(c.isspace() for c in endpoint)
                or any(c in endpoint for c in ('@', '#', '?', '\\'))):
            raise ValueError('Worker destination is not approved')
        try:
            parsed = urlsplit(endpoint if self.protocol == 'http' else '//' + endpoint)
            if self.protocol == 'http':
                valid = (parsed.scheme in ('http', 'https') and parsed.hostname and parsed.port
                         and parsed.path and not parsed.username and not parsed.password)
            else:
                valid = (not parsed.scheme and parsed.hostname and parsed.port
                         and not parsed.path and not parsed.username and not parsed.password)
            if not valid:
                raise ValueError
        except ValueError:
            raise ValueError('Worker destination is incompatible with protocol') from None
        if (self.protocol == 'grpc' and self.supports_streaming
                and (self.worker_name == 'doc-ocr-worker' or parsed.hostname == 'doc-ocr-worker')):
            raise ValueError('OCR worker supports unary RPC only')
        return self


class ModelRegistration(ModelRoute):
    name: str = Field(min_length=1)
    version: str = Field(default="v1", max_length=MAX_VERSION_LENGTH, pattern=r"^v(0|[1-9][0-9]*)$")


class ModelUpdate(BaseModel):
    worker_name: Optional[str] = None
    protocol: Optional[Literal["http", "grpc"]] = None
    endpoint: Optional[str] = None
    status: Optional[Literal["active", "disabled"]] = None
    supports_streaming: Optional[bool] = None
    canary_percent: Optional[int] = Field(default=None, ge=0, le=100)
    description: Optional[str] = None

    @model_validator(mode='after')
    def reject_null_fields(self):
        if any(getattr(self, name) is None for name in self.model_fields_set - {'description'}):
            raise ValueError('Only description may be null')
        return self
