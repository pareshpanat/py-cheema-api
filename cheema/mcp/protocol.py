"""Model Context Protocol wire details: versions, JSON-RPC envelopes and header checks.

Everything that depends on the MCP specification revision lives here, so a new revision
is a change to this module. Two eras are spoken:

- ``2026-07-28``: stateless; every request carries its protocol version in ``params._meta``
  and the Streamable HTTP headers ``MCP-Protocol-Version``, ``Mcp-Method`` and ``Mcp-Name``.
- ``2025-11-25`` and earlier: an ``initialize`` handshake first. No session ids are issued.
"""

from __future__ import annotations

import base64
from typing import Any, Optional

MODERN_VERSIONS: tuple[str, ...] = ("2026-07-28",)
"""Revisions that use the per-request envelope (no handshake)."""

HANDSHAKE_VERSIONS: tuple[str, ...] = ("2025-03-26", "2025-06-18", "2025-11-25")
"""Revisions reached through the ``initialize`` handshake, oldest first."""

SUPPORTED_VERSIONS: tuple[str, ...] = (*HANDSHAKE_VERSIONS, *MODERN_VERSIONS)
LATEST_HANDSHAKE_VERSION = HANDSHAKE_VERSIONS[-1]

META_PROTOCOL_VERSION = "io.modelcontextprotocol/protocolVersion"
META_SERVER_INFO = "io.modelcontextprotocol/serverInfo"

# JSON-RPC and MCP error codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
HEADER_MISMATCH = -32020
UNSUPPORTED_PROTOCOL_VERSION = -32022

# Methods whose ``Mcp-Name`` header mirrors ``params.name`` or ``params.uri``.
_NAMED_METHODS = {"tools/call": "name", "prompts/get": "name", "resources/read": "uri"}


class ProtocolError(Exception):
    """A request the endpoint refuses before running it: a JSON-RPC error plus its HTTP status."""

    def __init__(self, code: int, message: str, *, status: int = 400, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.data = data


def error_body(request_id: Any, code: int, message: str, data: Any = None) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    body: dict[str, Any] = {"jsonrpc": "2.0", "error": error}
    if request_id is not None:
        body["id"] = request_id
    return body


def result_body(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def decode_header_value(value: str) -> str:
    """Undo the ``=?base64?...?=`` form clients use for values that aren't plain ASCII."""
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[len("=?base64?"):-2], validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as exc:
            raise ProtocolError(HEADER_MISMATCH, "Malformed base64 header value") from exc
    return value


def requested_version(message: dict[str, Any]) -> Optional[str]:
    """The version a 2026-07-28 style request names in ``params._meta``, or ``None``."""
    params = message.get("params")
    if not isinstance(params, dict):
        return None
    meta = params.get("_meta")
    if not isinstance(meta, dict):
        return None
    version = meta.get(META_PROTOCOL_VERSION)
    return version if isinstance(version, str) else None


def check_modern_headers(message: dict[str, Any], headers: dict[str, str], version: str) -> None:
    """Apply the Streamable HTTP header rules of the stateless revision."""
    if version not in MODERN_VERSIONS:
        raise ProtocolError(
            UNSUPPORTED_PROTOCOL_VERSION,
            f"Unsupported protocol version: {version}",
            data={"requested": version, "supported": list(SUPPORTED_VERSIONS)},
        )
    header_version = headers.get("mcp-protocol-version")
    if header_version is None:
        raise ProtocolError(HEADER_MISMATCH, "Missing MCP-Protocol-Version header")
    if header_version != version:
        raise ProtocolError(HEADER_MISMATCH, f"MCP-Protocol-Version header {header_version!r} does not match body version {version!r}")
    method = message.get("method")
    header_method = headers.get("mcp-method")
    if header_method is None:
        raise ProtocolError(HEADER_MISMATCH, "Missing Mcp-Method header")
    if header_method != method:
        raise ProtocolError(HEADER_MISMATCH, f"Mcp-Method header {header_method!r} does not match body method {method!r}")
    field = _NAMED_METHODS.get(str(method))
    if field is not None:
        raw_params = message.get("params")
        params: dict[str, Any] = raw_params if isinstance(raw_params, dict) else {}
        body_name = params.get(field)
        header_name = headers.get("mcp-name")
        if header_name is None:
            raise ProtocolError(HEADER_MISMATCH, "Missing Mcp-Name header")
        if decode_header_value(header_name) != body_name:
            raise ProtocolError(HEADER_MISMATCH, f"Mcp-Name header does not match body {field}")


def request_headers(message: dict[str, Any]) -> dict[str, str]:
    """The ``MCP-Protocol-Version``, ``Mcp-Method`` and ``Mcp-Name`` headers that go with a
    2026-07-28 request, worked out from its body (none for an older-style request)."""
    version = requested_version(message)
    if version is None:
        return {}
    headers = {"mcp-protocol-version": version, "mcp-method": str(message.get("method"))}
    field = _NAMED_METHODS.get(str(message.get("method")))
    if field is not None:
        raw_params = message.get("params")
        value = raw_params.get(field) if isinstance(raw_params, dict) else None
        if isinstance(value, str):
            if value.isascii() and value.isprintable():
                headers["mcp-name"] = value
            else:
                headers["mcp-name"] = "=?base64?" + base64.b64encode(value.encode("utf-8")).decode("ascii") + "?="
    return headers


def negotiate_handshake_version(requested: Any) -> str:
    """The version an ``initialize`` answer names: the client's when supported, else the newest."""
    if isinstance(requested, str) and requested in HANDSHAKE_VERSIONS:
        return requested
    return LATEST_HANDSHAKE_VERSION
