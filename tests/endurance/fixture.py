"""Run only in the disposable gateway, using its built-in fixture.test listener."""
from __future__ import annotations

import asyncio
import re

from src.net import egress_gateway as gateway


async def fixture(reader, writer):
    try:
        header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 4)
        path = header.split(b" ")[1].split(b"?")[0]
        kind = "text/html"
        if path == b"/robots.txt":
            kind = "text/plain"
            body = b"User-agent: *\nDisallow: /denied\n"
        else:
            if path == b"/drop":
                return
            if path.startswith(b"/slow"):
                await asyncio.sleep(2)
            number = re.sub(rb"[^0-9]", b"", path)[:8] or b"0"
            body = (b'<html><head><title>Endurance</title></head><body><div id="root"></div>'
                    b'<script>document.getElementById("root").textContent="Verified fixture " + '
                    + repr(number.decode()).encode() +
                    b' + " " + "Public local sample for isolated browser testing. ".repeat(5)</script></body></html>')
            if path == b"/shell":
                body = b'<html><body><div id="root"></div></body></html>'
        length = len(body) + (4096 if path == b"/truncated" else 0)
        writer.write((f"HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Length: {length}"
                      "\r\nConnection: close\r\n\r\n").encode() + body)
        await writer.drain()
    finally:
        writer.close()
        await writer.wait_closed()


if __name__ == "__main__":
    assert gateway.TEST_FIXTURE_PORT == 80
    gateway._fixture = fixture
    asyncio.run(gateway.main())
