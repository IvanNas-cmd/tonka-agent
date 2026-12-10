#!/usr/bin/env python3
"""
Minimal stdlib allowlist egress proxy + loopback ingress forwarder for AI Station.
- Port 3128: HTTP CONNECT proxy permitting ONLY host:port entries in MODEL_API_ALLOWLIST.
- Port 8787: TCP forwarder from host loopback (127.0.0.1:8787) to internal `station:8787`.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
from urllib.parse import unquote, urlsplit

logging.basicConfig(level=logging.INFO, format="%(asctime)s [egress-proxy] %(levelname)s %(message)s")
logger = logging.getLogger("egress_proxy")


def _parse_allowlist(raw: str) -> set[tuple[str, int]]:
    allowed: set[tuple[str, int]] = set()
    for item in (raw or "").split(","):
        item = item.strip().lower()
        if not item:
            continue
        if ":" in item:
            host, port_s = item.rsplit(":", 1)
            try:
                allowed.add((host.strip(), int(port_s)))
            except ValueError:
                continue
        else:
            allowed.add((item, 443))
    return allowed


ALLOWLIST = _parse_allowlist(os.environ.get("MODEL_API_ALLOWLIST", "generativelanguage.googleapis.com:443"))
UPSTREAM_PROXY = os.environ.get("UPSTREAM_PROXY", "").strip()
UPSTREAM_STATION_HOST = os.environ.get("UPSTREAM_STATION_HOST", "station")
UPSTREAM_STATION_PORT = int(os.environ.get("UPSTREAM_STATION_PORT", "8787"))


async def _open_allowlisted_upstream(host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """Open TCP tunnel to allowlisted host:port, optionally chaining via HTTP UPSTREAM_PROXY."""
    if not UPSTREAM_PROXY:
        return await asyncio.wait_for(asyncio.open_connection(host, port), timeout=15.0)

    u = urlsplit(UPSTREAM_PROXY)
    if u.scheme.lower() not in ("http", "https") or not u.hostname:
        raise RuntimeError(f"Unsupported UPSTREAM_PROXY scheme: {u.scheme}")
    p_host = u.hostname
    p_port = u.port or (443 if u.scheme.lower() == "https" else 80)

    up_reader, up_writer = await asyncio.wait_for(asyncio.open_connection(p_host, p_port), timeout=15.0)
    hdrs = [
        f"CONNECT {host}:{port} HTTP/1.1",
        f"Host: {host}:{port}",
    ]
    if u.username is not None:
        user = unquote(u.username)
        pwd = unquote(u.password or "")
        tok = base64.b64encode(f"{user}:{pwd}".encode("utf-8")).decode("ascii")
        hdrs.append(f"Proxy-Authorization: Basic {tok}")
    hdrs.append("Proxy-Connection: Keep-Alive")
    req = ("\r\n".join(hdrs) + "\r\n\r\n").encode("latin-1")
    up_writer.write(req)
    await up_writer.drain()

    resp = await asyncio.wait_for(up_reader.readuntil(b"\r\n\r\n"), timeout=15.0)
    status_line = resp.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
    if " 200 " not in status_line:
        up_writer.close()
        raise RuntimeError(f"Upstream proxy CONNECT rejected: {status_line}")
    return up_reader, up_writer


async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            chunk = await reader.read(65536)
            if not chunk:
                break
            writer.write(chunk)
            await writer.drain()
    except Exception:
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


async def _handle_proxy(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
    try:
        header_bytes = await asyncio.wait_for(client_reader.readuntil(b"\r\n\r\n"), timeout=15.0)
    except Exception:
        client_writer.close()
        return

    first_line = header_bytes.split(b"\r\n", 1)[0].decode("latin-1", errors="replace")
    parts = first_line.split()
    if len(parts) < 2:
        client_writer.write(b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return

    method, target = parts[0].upper(), parts[1]
    if method != "CONNECT":
        logger.warning("BLOCKED_EGRESS non-CONNECT method=%s target=%s", method, target)
        client_writer.write(
            b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n"
            b"Only HTTPS CONNECT to allowlisted model API hosts is permitted.\n"
        )
        await client_writer.drain()
        client_writer.close()
        return

    if ":" in target:
        host, port_s = target.rsplit(":", 1)
        try:
            port = int(port_s)
        except ValueError:
            port = 443
    else:
        host, port = target, 443

    host_low = host.strip().lower()
    if (host_low, port) not in ALLOWLIST:
        logger.warning("BLOCKED_EGRESS host=%s port=%s allowlist=%s", host_low, port, ALLOWLIST)
        client_writer.write(
            b"HTTP/1.1 403 Forbidden\r\nContent-Type: text/plain\r\nConnection: close\r\n\r\n"
            b"Blocked by AI Station egress allowlist.\n"
        )
        await client_writer.drain()
        client_writer.close()
        return

    try:
        up_reader, up_writer = await _open_allowlisted_upstream(host_low, port)
    except Exception as exc:
        logger.error("UPSTREAM_ERROR %s:%s -> %s", host_low, port, exc)
        client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return

    logger.info("ALLOWED_EGRESS %s:%s", host_low, port)
    client_writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
    await client_writer.drain()

    await asyncio.gather(
        _pipe(client_reader, up_writer),
        _pipe(up_reader, client_writer),
    )


async def _handle_ingress(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
    try:
        up_reader, up_writer = await asyncio.wait_for(
            asyncio.open_connection(UPSTREAM_STATION_HOST, UPSTREAM_STATION_PORT),
            timeout=10.0,
        )
    except Exception as exc:
        logger.error("INGRESS_ERROR %s:%s -> %s", UPSTREAM_STATION_HOST, UPSTREAM_STATION_PORT, exc)
        client_writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
        await client_writer.drain()
        client_writer.close()
        return

    await asyncio.gather(
        _pipe(client_reader, up_writer),
        _pipe(up_reader, client_writer),
    )


async def main() -> None:
    logger.info("Starting egress proxy on :3128 (allowlist=%s) and ingress on :8787 -> %s:%s",
                sorted(ALLOWLIST), UPSTREAM_STATION_HOST, UPSTREAM_STATION_PORT)
    proxy_srv = await asyncio.start_server(_handle_proxy, "0.0.0.0", 3128)
    ingress_srv = await asyncio.start_server(_handle_ingress, "0.0.0.0", 8787)
    async with proxy_srv, ingress_srv:
        await asyncio.gather(proxy_srv.serve_forever(), ingress_srv.serve_forever())


if __name__ == "__main__":
    asyncio.run(main())
