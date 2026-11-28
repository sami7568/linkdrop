#!/usr/bin/env python3
"""Loopback proxy that only forwards YouTube and Google video hosts."""

from __future__ import annotations

import select
import socket
import threading

HOST = "127.0.0.1"
PORT = 8899
ALLOWED_SUFFIXES = (
    "youtube.com",
    "youtube-nocookie.com",
    "youtu.be",
    "googlevideo.com",
    "ytimg.com",
    "ggpht.com",
    "google.com",
    "googleapis.com",
    "googleusercontent.com",
    "gstatic.com",
)


def allowed(host: str) -> bool:
    host = host.lower().strip("[]").rstrip(".")
    return any(host == suffix or host.endswith("." + suffix) for suffix in ALLOWED_SUFFIXES)


def pipe(left: socket.socket, right: socket.socket) -> None:
    sockets = [left, right]
    try:
        while True:
            readable, _, _ = select.select(sockets, [], [], 120)
            if not readable:
                break
            for source in readable:
                destination = right if source is left else left
                chunk = source.recv(65536)
                if not chunk:
                    return
                destination.sendall(chunk)
    finally:
        for item in sockets:
            try:
                item.close()
            except OSError:
                pass


def handle(client: socket.socket) -> None:
    try:
        client.settimeout(20)
        data = b""
        while b"\r\n\r\n" not in data:
            chunk = client.recv(4096)
            if not chunk:
                return
            data += chunk
            if len(data) > 65536:
                return
        head, rest = data.split(b"\r\n\r\n", 1)
        request = head.split(b"\r\n", 1)[0].decode("latin1", "replace")
        parts = request.split(" ")
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            return
        host, separator, port_text = parts[1].partition(":")
        port = int(port_text) if separator else 443
        if port not in {80, 443} or not allowed(host):
            client.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
            return
        remote = socket.create_connection((host, port), timeout=20)
        client.settimeout(None)
        remote.settimeout(None)
        client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        if rest:
            remote.sendall(rest)
        pipe(client, remote)
    except Exception:
        try:
            client.close()
        except OSError:
            pass


def main() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((HOST, PORT))
    server.listen(50)
    while True:
        client, _ = server.accept()
        threading.Thread(target=handle, args=(client,), daemon=True).start()


if __name__ == "__main__":
    main()
