from __future__ import annotations

"""Isolated real UDP DNS and destination-counting HTTP/TLS fixtures."""

import asyncio
import gzip
import json
import socket
import ssl
import struct
import subprocess
from collections import Counter
from pathlib import Path


def name_bytes(name):
    return b"".join(bytes([len(part)]) + part.encode() for part in name.split(".")) + b"\0"


class DNS(asyncio.DatagramProtocol):
    def __init__(self):
        self.records = {}
        self.queries = Counter()
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def datagram_received(self, data, peer):
        offset = 12
        parts = []
        while data[offset]:
            size = data[offset]
            parts.append(data[offset + 1:offset + size + 1].decode())
            offset += size + 1
        offset += 1
        host = ".".join(parts)
        kind = struct.unpack("!H", data[offset:offset + 2])[0]
        self.queries[host] += 1
        values = self.records.get(host, [])
        if callable(values):
            values = values(self.queries[host])
        answers = []
        for value in values:
            if value.startswith("alias:"):
                payload = name_bytes(value[6:])
                record_kind = 5
            else:
                record_kind = 28 if ":" in value else 1
                if kind != record_kind:
                    continue
                payload = socket.inet_pton(socket.AF_INET6 if record_kind == 28 else socket.AF_INET, value)
            answers.append(b"\xc0\x0c" + struct.pack("!HHIH", record_kind, 1, 0, len(payload)) + payload)
        self.transport.sendto(data[:2] + struct.pack("!HHHHH", 0x8180, 1, len(answers), 0, 0)
                              + data[12:offset + 4] + b"".join(answers), peer)


def resolve_dns(host, port):
    """Real UDP query/response, never a fabricated resolver return value."""
    addresses = []
    for kind in (1, 28):
        query = b"\x32\x32" + struct.pack("!HHHHH", 0x100, 1, 0, 0, 0) + name_bytes(host) + struct.pack("!HH", kind, 1)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as connection:
            connection.settimeout(2)
            connection.sendto(query, ("127.0.0.1", port))
            data = connection.recv(4096)
        count = struct.unpack("!H", data[6:8])[0]
        offset = len(query)
        for _ in range(count):
            record_kind, _, _, size = struct.unpack("!HHIH", data[offset + 2:offset + 12])
            payload = data[offset + 12:offset + 12 + size]
            offset += 12 + size
            if record_kind == 5:
                labels = []
                position = 0
                while payload[position]:
                    length = payload[position]
                    labels.append(payload[position + 1:position + 1 + length].decode())
                    position += length + 1
                addresses.extend(resolve_dns(".".join(labels), port))
            elif record_kind in (1, 28):
                addresses.append(socket.inet_ntop(socket.AF_INET if record_kind == 1 else socket.AF_INET6, payload))
    return sorted(set(addresses))


def tls_context(folder):
    cert, key = Path(folder) / "leaf.pem", Path(folder) / "leaf.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-keyout", str(key), "-out", str(cert), "-subj", "/CN=normal.fixture.test",
                    "-addext", "subjectAltName=DNS:*.fixture.test", "-addext", "basicConstraints=critical,CA:FALSE",
                    "-addext", "extendedKeyUsage=serverAuth"], check=True, capture_output=True)
    store = Path.home() / ".pki" / "nssdb"
    store.mkdir(parents=True, exist_ok=True)
    subprocess.run(["certutil", "-N", "-d", "sql:" + str(store), "--empty-password"], check=True)
    # Trust this exact server leaf only. No custom CA, TLS interception or ignore-errors flag.
    subprocess.run(["certutil", "-A", "-d", "sql:" + str(store), "-n", "offline-fixture-leaf",
                    "-t", "P,,", "-i", str(cert)], check=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    return context


class Destinations:
    def __init__(self):
        self.connections = Counter()
        self.sent = Counter()

    async def serve(self, reader, writer, *, prohibited=False):
        label = "prohibited" if prohibited else "allowed"
        self.connections[label] += 1  # Count accepted sockets before parsing any request.
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            path = request.split(b" ")[1].decode().split("?")[0]
            if path == "/redirect":
                writer.write(b"HTTP/1.1 302 Found\r\nLocation: http://denied.fixture.test/\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            if path == "/children":
                body = b"<html><body>" + b"safe page " * 100 + b"<script>Promise.all([fetch('/bomb'),fetch('/bomb?two')]).catch(()=>{});</script></body></html>"
            elif path == "/cumulative":
                body = b"<html><body>" + b"safe page " * 100 + b"<script>Promise.all([fetch('/medium'),fetch('/medium?two'),fetch('/medium?three')]).catch(()=>{});</script></body></html>"
            else:
                body = b"<html><body><h1>Local business fixture</h1><p>" + b"safe fixture " * 100 + b"</p></body></html>"
            if path in {"/bomb", "/chunked", "/missing", "/misleading", "/slow"}:
                body = b"<html><body>" + b"x" * 8_000_000 + b"</body></html>"
            if path == "/medium":
                body = b"m" * 90_000
            encoded = gzip.compress(body)
            header = b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Encoding: gzip\r\nConnection: close\r\n"
            if path == "/chunked":
                header += b"Transfer-Encoding: chunked\r\n"
            elif path == "/misleading":
                header += b"Content-Length: 2\r\n"
            elif path != "/missing":
                header += b"Content-Length: " + str(len(encoded)).encode() + b"\r\n"
            writer.write(header + b"\r\n")
            await writer.drain()
            for index in range(0, len(encoded), 128):
                chunk = encoded[index:index + 128]
                packet = (f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n") if path == "/chunked" else chunk
                writer.write(packet)
                await writer.drain()
                self.sent[path] += len(packet)
                await asyncio.sleep(.03 if path == "/slow" else .001)
            if path == "/chunked":
                writer.write(b"0\r\n\r\n")
                await writer.drain()
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass
