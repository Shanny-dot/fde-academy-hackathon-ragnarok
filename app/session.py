"""Session state store per conversation_id with TTL and bounded turn history.

Never lets session state widen access: permissions are re-checked every turn.
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from app.config import SESSION_TTL_SECONDS


@dataclass
class SessionTurn:
    question: str
    standalone_question: str
    intent: str
    answer_summary: str


@dataclass
class SessionState:
    user_id: str
    role: str
    last_claim_no: str | None = None
    last_policy_no: str | None = None
    last_garage_id: str | None = None
    last_intent: str | None = None
    last_topic: str | None = None
    turns: list[SessionTurn] = field(default_factory=list)
    updated_at: float = field(default_factory=time.time)


class SessionStore:
    def __init__(self, ttl_seconds: int = SESSION_TTL_SECONDS) -> None:
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._sessions: dict[str, SessionState] = {}

    def _evict_expired(self) -> None:
        now = time.time()
        expired = [k for k, v in self._sessions.items() if now - v.updated_at > self._ttl]
        for k in expired:
            del self._sessions[k]

    def get(self, conversation_id: str | None, user_id: str, role: str) -> SessionState | None:
        if not conversation_id:
            return None
        with self._lock:
            self._evict_expired()
            state = self._sessions.get(conversation_id)
            if state is None:
                return None
            # Security invariant: if the user_id or role changes on the same conversation_id, reset!
            if state.user_id != user_id or state.role != role:
                del self._sessions[conversation_id]
                return None
            return state

    def update(
        self,
        conversation_id: str | None,
        user_id: str,
        role: str,
        *,
        question: str,
        standalone_question: str,
        intent: str,
        answer_summary: str,
        claim_no: str | None = None,
        policy_no: str | None = None,
        garage_id: str | None = None,
        topic: str | None = None,
    ) -> None:
        if not conversation_id:
            return
        with self._lock:
            self._evict_expired()
            state = self._sessions.get(conversation_id)
            if state is None or state.user_id != user_id or state.role != role:
                state = SessionState(user_id=user_id, role=role)
                self._sessions[conversation_id] = state
            if claim_no:
                state.last_claim_no = claim_no
            if policy_no:
                state.last_policy_no = policy_no
            if garage_id:
                state.last_garage_id = garage_id
            if intent:
                state.last_intent = intent
            if topic:
                state.last_topic = topic
            state.turns.append(
                SessionTurn(
                    question=question,
                    standalone_question=standalone_question,
                    intent=intent,
                    answer_summary=answer_summary[:300],
                )
            )
            state.turns = state.turns[-3:]
            state.updated_at = time.time()


SESSION_STORE = SessionStore()
