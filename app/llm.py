"""LLM client: provider-agnostic free-model chain with retry, failover, timeout, caching, and degraded mode."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from typing import Any

from app.config import LLM_MOCK, LLM_TIMEOUT_SECONDS, get_llm_chain

logger = logging.getLogger(__name__)


class LLMClient:
    """Calls free OpenAI-compatible LLM providers (Groq, OpenRouter, Gemini, Ollama) with automatic failover."""

    def __init__(self) -> None:
        self._cache: dict[str, str] = {}
        self.last_usage: dict[str, Any] = {}

    def is_configured(self) -> bool:
        if LLM_MOCK:
            return True
        for _base, _model, key_env in get_llm_chain():
            if key_env == "NONE" or os.environ.get(key_env, "").strip():
                return True
        return False

    def complete(
        self,
        prompt: str,
        *,
        system: str = "",
        max_tokens: int = 450,
        temperature: float = 0.0,
        json_mode: bool = False,
    ) -> tuple[str | None, dict[str, Any]]:
        """Return (text_or_None, meta). Returns (None, meta) cleanly in no-LLM degraded mode."""
        if LLM_MOCK:
            return None, {"mode": "mock_degraded", "latency_ms": 0}

        chain = get_llm_chain()
        if not chain:
            return None, {"mode": "degraded_no_keys", "latency_ms": 0}

        cache_key = hashlib.sha256(f"{system}|{prompt}|{json_mode}|{max_tokens}".encode()).hexdigest()
        if cache_key in self._cache:
            return self._cache[cache_key], {"mode": "cache", "latency_ms": 0}

        try:
            from openai import OpenAI
        except ImportError:
            return None, {"mode": "degraded_no_openai_pkg", "latency_ms": 0}

        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        errors: list[str] = []
        t0 = time.time()
        for base_url, model, key_env in chain:
            key = os.environ.get(key_env, "").strip()
            if key_env != "NONE" and not key:
                continue
            for attempt in range(2):
                try:
                    client = OpenAI(base_url=base_url, api_key=key or "none", timeout=LLM_TIMEOUT_SECONDS)
                    kwargs: dict[str, Any] = {
                        "model": model,
                        "messages": messages,
                        "max_tokens": max_tokens,
                        "temperature": temperature,
                    }
                    if json_mode:
                        kwargs["response_format"] = {"type": "json_object"}
                    resp = client.chat.completions.create(**kwargs)
                    text = (resp.choices[0].message.content or "").strip()
                    if text:
                        self._cache[cache_key] = text
                        usage = getattr(resp, "usage", None)
                        meta = {
                            "mode": "llm",
                            "model": model,
                            "latency_ms": round((time.time() - t0) * 1000),
                            "prompt_tokens": getattr(usage, "prompt_tokens", None),
                            "completion_tokens": getattr(usage, "completion_tokens", None),
                        }
                        self.last_usage = meta
                        return text, meta
                except Exception as e:
                    errors.append(f"{model}(try {attempt+1}): {type(e).__name__}")
                    if attempt == 0 and ("429" in str(e) or "5" in type(e).__name__):
                        time.sleep(0.8)
                        continue
                    break

        return None, {
            "mode": "degraded_llm_failed",
            "errors": errors,
            "latency_ms": round((time.time() - t0) * 1000),
        }

    def complete_json(self, prompt: str, *, system: str = "", max_tokens: int = 300) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        """Call LLM requesting strict JSON and safely parse/repair."""
        raw, meta = self.complete(prompt, system=system, max_tokens=max_tokens, temperature=0.0, json_mode=True)
        if not raw:
            return None, meta
        try:
            return json.loads(raw), meta
        except json.JSONDecodeError:
            m = re.search(r"\{.*\}", raw, re.S)
            if m:
                try:
                    return json.loads(m.group(0)), meta
                except json.JSONDecodeError:
                    pass
        return None, {**meta, "json_parse_failed": True}


LLM_CLIENT = LLMClient()
