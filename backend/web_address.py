"""Shared address validation for the native launcher and web origin checks."""

from __future__ import annotations

from ipaddress import ip_address
import os
import re
import socket


DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8000


def configured_host(value: str | None = None) -> str:
    host = (value if value is not None else os.getenv("VIDEO_TRANSLATOR_HOST") or DEFAULT_HOST).strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    try:
        if "%" not in host:
            return str(ip_address(host))
    except ValueError:
        pass
    if len(host) <= 253 and all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", part)
                                for part in host.split(".")):
        return host.lower()
    raise ValueError("VIDEO_TRANSLATOR_HOST phải là địa chỉ IP hoặc tên máy hợp lệ.")


def configured_port(value: str | int | None = None) -> int:
    try:
        port = int(value if value is not None else os.getenv("VIDEO_TRANSLATOR_PORT") or DEFAULT_PORT)
    except (ValueError, TypeError):
        port = 0
    if not 1 <= port <= 65535:
        raise ValueError("VIDEO_TRANSLATOR_PORT phải là số nguyên từ 1 đến 65535.")
    return port


def http_url(host: str, port: int) -> str:
    address = f"[{host}]" if ":" in host else host
    return f"http://{address}:{port}"


def local_probe_host(host: str) -> str:
    return {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)


def browser_origins(host: str, port: int) -> set[str]:
    actual = os.getenv("VIDEO_TRANSLATOR_BOUND_IP") or host
    names = {DEFAULT_HOST, "localhost", "::1", host, actual}
    if actual in {"0.0.0.0", "::"}:
        import psutil

        family = socket.AF_INET if actual == "0.0.0.0" else socket.AF_INET6
        try:
            names.update(entry.address for addresses in psutil.net_if_addrs().values() for entry in addresses
                         if entry.family == family and "%" not in entry.address)
        except OSError:
            pass
    return {http_url(name, port) for name in names - {"0.0.0.0", "::"}}
