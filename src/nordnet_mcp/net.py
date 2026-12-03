"""Shared HTTP client factory with an optional request allowlist.

Every outgoing request in this package goes through `client()`. The MCP
server leaves the allowlist off (upstream behaviour). The `nordnet-export`
command turns it on with `enforce()`, so a session token held by the export
can only be used for the handful of calls the export needs: any other
method/host/path combination raises `BlockedRequest` before it is sent.
"""
from __future__ import annotations

import re

import httpx

# (method, host regex, path regex); host and path are matched in full.
Rule = tuple[str, str, str]

_rules: list[tuple[str, re.Pattern, re.Pattern]] | None = None


class BlockedRequest(RuntimeError):
    pass


def enforce(rules: list[Rule]) -> None:
    global _rules
    _rules = [(m.upper(), re.compile(h), re.compile(p)) for m, h, p in rules]


def disable() -> None:
    global _rules
    _rules = None


def allowed(method: str, host: str, path: str) -> bool:
    if _rules is None:
        return True
    return any(
        m == method.upper() and h.fullmatch(host) and p.fullmatch(path)
        for m, h, p in _rules
    )


async def _check(request: httpx.Request) -> None:
    if not allowed(request.method, request.url.host, request.url.path):
        # Never include query, headers or body: they may carry the token.
        raise BlockedRequest(
            f"blocked by allowlist: {request.method} {request.url.host}{request.url.path}"
        )


def client(**kwargs) -> httpx.AsyncClient:
    hooks = kwargs.pop("event_hooks", {}) or {}
    hooks = {**hooks, "request": [*hooks.get("request", []), _check]}
    kwargs.setdefault("timeout", 30.0)
    return httpx.AsyncClient(event_hooks=hooks, **kwargs)
