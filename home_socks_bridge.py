#!/usr/bin/env python3
"""Local SOCKS5 (no auth) -> remote home SOCKS5 (user/pass) for Playwright."""

from __future__ import annotations

import os
import select
import socket
import threading
import traceback
import urllib.parse

import socks

LISTEN_HOST = os.environ.get("HOME_BRIDGE_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("HOME_BRIDGE_PORT", "11081"))
REMOTE = os.environ.get("HOME_PROXY", "")
if not REMOTE:
    raise SystemExit("HOME_PROXY is required, e.g. socks5://user:pass@host:port")


def parse_remote(url: str):
    u = urllib.parse.urlparse(url)
    return (
        u.hostname or "127.0.0.1",
        int(u.port or 1080),
        urllib.parse.unquote(u.username or ""),
        urllib.parse.unquote(u.password or ""),
    )


REMOTE_HOST, REMOTE_PORT, REMOTE_USER, REMOTE_PASS = parse_remote(REMOTE)


def recv_exact(conn: socket.socket, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = conn.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("eof")
        buf += chunk
    return buf


def pipe(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            r, _, _ = select.select([a, b], [], [], 300)
            if not r:
                break
            for s in r:
                other = b if s is a else a
                data = s.recv(65536)
                if not data:
                    return
                other.sendall(data)
    except Exception:
        pass
    finally:
        for s in (a, b):
            try:
                s.close()
            except Exception:
                pass


def handle(client: socket.socket) -> None:
    remote = None
    try:
        header = recv_exact(client, 2)
        ver, nmethods = header[0], header[1]
        if ver != 5:
            return
        recv_exact(client, nmethods)
        client.sendall(b"\x05\x00")  # no auth

        req = recv_exact(client, 4)
        ver, cmd, _, atyp = req
        if ver != 5 or cmd != 1:
            client.sendall(b"\x05\x07\x00\x01\x00\x00\x00\x00\x00\x00")
            return
        if atyp == 1:
            addr = socket.inet_ntoa(recv_exact(client, 4))
        elif atyp == 3:
            ln = recv_exact(client, 1)[0]
            addr = recv_exact(client, ln).decode()
        elif atyp == 4:
            addr = socket.inet_ntop(socket.AF_INET6, recv_exact(client, 16))
        else:
            client.sendall(b"\x05\x08\x00\x01\x00\x00\x00\x00\x00\x00")
            return
        port = int.from_bytes(recv_exact(client, 2), "big")

        remote = socks.socksocket()
        remote.set_proxy(
            socks.SOCKS5,
            REMOTE_HOST,
            REMOTE_PORT,
            username=REMOTE_USER or None,
            password=REMOTE_PASS or None,
        )
        remote.settimeout(45)
        remote.connect((addr, port))
        client.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        t = threading.Thread(target=pipe, args=(client, remote), daemon=True)
        t.start()
        return
    except Exception:
        try:
            client.sendall(b"\x05\x01\x00\x01\x00\x00\x00\x00\x00\x00")
        except Exception:
            pass
        try:
            client.close()
        except Exception:
            pass
        try:
            if remote:
                remote.close()
        except Exception:
            pass


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((LISTEN_HOST, LISTEN_PORT))
    srv.listen(128)
    print(
        f"home_socks_bridge listen={LISTEN_HOST}:{LISTEN_PORT} -> {REMOTE_HOST}:{REMOTE_PORT}",
        flush=True,
    )
    while True:
        c, _ = srv.accept()
        threading.Thread(target=handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
