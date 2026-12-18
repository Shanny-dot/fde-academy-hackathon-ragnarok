"""Pydantic request/response schemas aligned with hackathon/API.md."""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class UserInfo(BaseModel):
    id: str = ""
    role: str = "customer"


class AskRequest(BaseModel):
    question: str
    user: UserInfo = Field(default_factory=UserInfo)
    conversation_id: str | None = None
    # Optional aliases for compatibility with alternative clients
    user_id: str | None = None
    role: str | None = None
    session_id: str | None = None

    def effective_user_id(self) -> str:
        return (self.user.id or self.user_id or "").strip()

    def effective_role(self) -> str:
        return (self.user.role or self.role or "customer").strip().lower()

    def effective_conversation_id(self) -> str | None:
        cid = self.conversation_id or self.session_id
        return cid.strip() if isinstance(cid, str) and cid.strip() else None


class Citation(BaseModel):
    doc_id: str
    title: str
    locator: str = ""
    quote_snippet: str = ""


class AskResponse(BaseModel):
    answer: str
    value: Any = None
    sources: list[str] = Field(default_factory=list)
    refused: bool = False
    refusal_reason: str | None = None
    trace_id: str | None = None
    citations: list[Citation] = Field(default_factory=list)
