from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Any

import httpx


class SCBClient:
    BASE_URL = "https://api.scb.se/OV0104/v1/doris"
    RATE_WINDOW_SECONDS = 10.0
    RATE_MAX_REQUESTS = 28

    def __init__(self, language: str = "sv") -> None:
        self.language = language
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(connect=15.0, read=180.0, write=60.0, pool=15.0),
            headers={"User-Agent": "scb-mcp/0.1 (+https://github.com)"},
        )
        self._lock = asyncio.Lock()
        self._request_times: deque[float] = deque()

    async def _throttle(self) -> None:
        async with self._lock:
            now = time.monotonic()
            while (
                self._request_times
                and now - self._request_times[0] >= self.RATE_WINDOW_SECONDS
            ):
                self._request_times.popleft()
            if len(self._request_times) >= self.RATE_MAX_REQUESTS:
                wait = self.RATE_WINDOW_SECONDS - (now - self._request_times[0])
                if wait > 0:
                    await asyncio.sleep(wait)
                    now = time.monotonic()
                    while (
                        self._request_times
                        and now - self._request_times[0] >= self.RATE_WINDOW_SECONDS
                    ):
                        self._request_times.popleft()
            self._request_times.append(time.monotonic())

    def _url(self, path: str = "") -> str:
        path = path.strip("/")
        base = f"{self.BASE_URL}/{self.language}/ssd"
        return f"{base}/{path}" if path else base

    async def get_node(self, path: str = "") -> Any:
        await self._throttle()
        r = await self._client.get(self._url(path))
        r.raise_for_status()
        return r.json()

    async def query_table(self, table_id: str, body: dict) -> Any:
        await self._throttle()
        r = await self._client.post(self._url(table_id), json=body)
        r.raise_for_status()
        return r.json()

    async def close(self) -> None:
        await self._client.aclose()
