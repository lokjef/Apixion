"""Клиент KoboldCpp."""
from __future__ import annotations

import asyncio
import httpx
from array import array
from typing import Any, Callable, Optional

from config import (
    KOBOLD,
    KOBOLD_KEY,
    LLM_TIMEOUT,
    MAX_NEW,
    MIN_P,
    PRESENCE,
    TEMP,
    TOP_K,
    TOP_P,
    clip,
    log,
    normalize,
)


class Kobold:
    def __init__(self) -> None:
        headers = {"Authorization": f"Bearer {KOBOLD_KEY}"} if KOBOLD_KEY else {}
        self.http = httpx.AsyncClient(
            base_url=KOBOLD, headers=headers, timeout=httpx.Timeout(LLM_TIMEOUT, connect=10.0)
        )
        self.gate = asyncio.Semaphore(1)  # KoboldCpp обрабатывает по одному запросу: остальные ждут здесь

    async def chat(self, messages: list[dict], tools: Optional[list] = None,
                   max_tokens: int = MAX_NEW, temperature: Optional[float] = None,
                   genkey: str = "", cancelled: Optional[Callable[[], bool]] = None) -> dict:
        payload: dict[str, Any] = {
            "model": "koboldcpp",
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": TEMP if temperature is None else temperature,
            "top_p": TOP_P,
            "top_k": TOP_K,
            "min_p": MIN_P,
            "presence_penalty": PRESENCE,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
        if genkey:
            payload["genkey"] = genkey  # по нему KoboldCpp прерывает именно эту генерацию
        async with self.gate:
            if cancelled and cancelled():  # отменили, пока ждали очереди
                return {"message": {"content": ""}, "finish_reason": "abort"}
            r = await self.http.post("/v1/chat/completions", json=payload)
        if r.status_code >= 400:
            raise RuntimeError(f"Kobold {r.status_code}: {r.text[:500]}")
        return r.json()["choices"][0]

    async def abort(self, genkey: str) -> None:
        try:
            await self.http.post("/api/extra/abort", json={"genkey": genkey}, timeout=10.0)
        except Exception as e:  # noqa: BLE001
            log.warning("не удалось прервать генерацию: %s", e)

    async def embed(self, texts: list[str]) -> list[array]:
        last: Exception | None = None
        for path in ("/v1/embeddings", "/api/extra/embeddings"):
            try:
                async with self.gate:
                    r = await self.http.post(path, json={"input": texts, "model": "koboldcpp"})
                r.raise_for_status()
                data = r.json()["data"]
                data = [x[0] if isinstance(x, list) else x for x in data]
                data.sort(key=lambda x: x.get("index", 0))
                return [normalize(x["embedding"]) for x in data]
            except Exception as e:  # пробуем следующий путь
                last = e
        raise RuntimeError(f"embeddings недоступны: {last}")

    async def websearch(self, query: str, limit: int = 5) -> str:
        r = await self.http.post("/api/extra/websearch", json={"q": query}, timeout=90.0)
        r.raise_for_status()
        data = r.json()
        items = data if isinstance(data, list) else data.get("results", [])
        if not items:
            return "No results found."
        out = []
        for i, it in enumerate(items[:limit], 1):
            body = (it.get("desc") or it.get("content") or "").strip()
            out.append(f"[{i}] {it.get('title', '')}\n{it.get('url', '')}\n{clip(body, 700)}")
        return "\n\n".join(out)
