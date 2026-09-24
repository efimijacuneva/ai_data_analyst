"""Error response contract shared by every endpoint."""

from typing import Any

from pydantic import BaseModel, Field


class ErrorBody(BaseModel):
    code: str = Field(examples=["DATASET_NOT_FOUND"])
    message: str = Field(examples=["Dataset not found."])
    request_id: str | None = Field(default=None, examples=["6f1c2a0e5b8d4c1f9a7e3b2d1c0f9e8a"])
    details: Any | None = None


class ErrorResponse(BaseModel):
    error: ErrorBody
