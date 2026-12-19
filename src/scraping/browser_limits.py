from __future__ import annotations

"""Observed Chromium network budgets; these are not pre-decompression guards."""

import asyncio
import time


class BrowserResourceBudget:
    def __init__(self, *, encoded: int, decoded: int, navigation: int) -> None:
        self.encoded_limit = encoded
        self.decoded_limit = decoded
        self.navigation_limit = navigation
        self.requests: dict[str, list[int]] = {}
        self.encoded = 0
        self.decoded = 0
        self.reason: str | None = None
        self.exceeded_at: float | None = None
        self.close_task: asyncio.Task | None = None
        self._close = None

    def _check(self, request_id: str) -> None:
        wire, decoded = self.requests[request_id]
        reason = ("response_encoded_bytes" if wire > self.encoded_limit else
                  "response_decoded_bytes" if decoded > self.decoded_limit else
                  "navigation_encoded_bytes" if self.encoded > self.navigation_limit else
                  "navigation_decoded_bytes" if self.decoded > self.navigation_limit else None)
        if reason and not self.reason:
            self.reason = reason
            self.exceeded_at = time.monotonic()
            if self._close:
                self.close_task = asyncio.create_task(self._close())

    def received(self, event: dict) -> None:
        request_id = event["requestId"]
        values = self.requests.setdefault(request_id, [0, 0])
        wire = max(0, event.get("encodedDataLength", 0))
        decoded = max(0, event.get("dataLength", 0))
        values[0] += wire
        values[1] += decoded
        self.encoded += wire
        self.decoded += decoded
        self._check(request_id)

    def finished(self, event: dict) -> None:
        request_id = event["requestId"]
        values = self.requests.setdefault(request_id, [0, 0])
        # loadingFinished includes framing/headers absent from dataReceived.
        difference = max(0, event.get("encodedDataLength", 0) - values[0])
        values[0] += difference
        self.encoded += difference
        self._check(request_id)

    async def attach(self, context, page) -> None:
        self._close = context.close
        session = await context.new_cdp_session(page)
        session.on("Network.dataReceived", self.received)
        session.on("Network.loadingFinished", self.finished)
        await session.send("Network.enable", {"maxTotalBufferSize": 0, "maxResourceBufferSize": 0})
        await session.send("Network.setCacheDisabled", {"cacheDisabled": True})

    async def finish(self) -> None:
        if self.close_task:
            await asyncio.gather(self.close_task, return_exceptions=True)
