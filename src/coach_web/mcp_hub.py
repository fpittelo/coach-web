"""MCP client hub for the single coach-mcp tool server (MADR-0033, #442).

The hub owns exactly one :class:`~coach_web.mcp_client.MCPClient` — the
Intervals.icu sidecar — namespaces its catalogue into an OpenAI/OpenRouter-
compatible schema list, and routes tool executions back to it. Plan storage is
Intervals.icu-only (MADR-0033): no second tool server is wired, every runtime
error is surfaced to the agent loop as a structured JSON string, and an
unreachable coach-mcp raises a typed :class:`MCPHubError`.
"""

import asyncio
import copy
import json
import logging
from types import TracebackType
from typing import Any

from mcp.types import Tool

from coach_web.config import Settings
from coach_web.mcp_client import MCPClient, MCPConnectionError

logger = logging.getLogger(__name__)

COACH_SERVER = "coach-mcp"
"""Logical name of the Intervals.icu gateway server — the only server."""

NAMESPACE_SEPARATOR = "__"
"""Separator used to namespace tool names as ``<server><sep><tool>``."""

COACH_DEFAULT_ARGUMENTS: dict[str, Any] = {"response_format": "json"}
"""Arguments injected into coach-mcp tool calls when not explicitly provided."""

_LOCAL_REF_PREFIX = "#/$defs/"
"""The only ``$ref`` form the hub resolves — local, same-document pointers (C5a)."""

_MAX_REF_HOPS = 8
"""Hard cap on ``$ref`` traversals before the schema is treated as unresolvable (C5b)."""

_SCHEMA_GATE_WARNING = (
    "Coach schema gate: cannot resolve $ref for tool %s; skipping default arguments"
)
"""Fail-closed warning (tool name only — never the ref, a URL or schema content)."""


class MCPHubError(Exception):
    """Raised when the hub cannot establish a connection to the MCP server."""


class MCPClientHub:
    """Manage the single coach-mcp MCP session."""

    def __init__(
        self,
        coach_url: str,
        *,
        call_timeout: float = 30.0,
        auth_token: str | None = None,
    ) -> None:
        """Create the hub and its coach-mcp client (bearer-guarded when configured)."""
        self.coach_url = coach_url
        self.call_timeout = call_timeout
        self._client = MCPClient(coach_url, auth_token=auth_token)
        self._connected: set[str] = set()
        self._tools: dict[str, Tool] = {}
        self._raw_to_namespaced: dict[str, str] = {}

    @classmethod
    def from_settings(cls, settings: Settings) -> "MCPClientHub":
        """Build a hub from application settings.

        C5 (#467): this is the single place the ``SecretStr`` token is unwrapped
        — immediately before handing the raw value to the transport boundary.
        An empty value becomes ``None`` so the client omits the header entirely
        (documented dev mode) rather than sending ``Authorization: Bearer ``
        (which h11 would happily forward).
        """
        return cls(
            settings.COACH_MCP_URL,
            auth_token=settings.COACH_MCP_AUTH_TOKEN.get_secret_value() or None,
        )

    @property
    def connected_servers(self) -> set[str]:
        """Return the set of currently connected server names."""
        return set(self._connected)

    async def connect(self) -> None:
        """Connect to the coach-mcp server and load its tool catalogue.

        Raises:
            MCPHubError: if the server cannot be reached.
        """
        try:
            await self._client.connect()
        except MCPConnectionError as exc:
            logger.warning("MCP server %s unavailable: %s", COACH_SERVER, exc)
            raise MCPHubError(f"Failed to connect to MCP server {COACH_SERVER}: {exc}") from exc
        self._connected.add(COACH_SERVER)
        await self._refresh_tools()

    async def reconnect(self) -> None:
        """Tear down and re-establish the server session."""
        await self.close()
        await self.connect()

    async def close(self) -> None:
        """Close the client session and clear the tool registry."""
        try:
            await self._client.close()
        except Exception as exc:  # noqa: BLE001 - shutdown must never raise
            logger.warning("Error closing MCP client %s: %s", COACH_SERVER, exc)
        self._connected.clear()
        self._tools.clear()
        self._raw_to_namespaced.clear()

    async def _refresh_tools(self) -> None:
        """Rebuild the tool registry from the connected server."""
        self._tools.clear()
        self._raw_to_namespaced.clear()

        try:
            tools = await self._client.list_tools()
        except Exception as exc:  # noqa: BLE001 - a bad listing must not break the hub
            logger.warning("Failed to list tools for %s: %s", COACH_SERVER, exc)
            return

        for tool in tools:
            namespaced = f"{COACH_SERVER}{NAMESPACE_SEPARATOR}{tool.name}"
            self._tools[namespaced] = tool
            self._raw_to_namespaced[tool.name] = namespaced

    def list_all_tools(self) -> list[dict[str, Any]]:
        """Return every registered tool as an OpenAI/OpenRouter function schema."""
        schemas: list[dict[str, Any]] = []
        for namespaced, tool in self._tools.items():
            schemas.append(
                {
                    "type": "function",
                    "function": {
                        "name": namespaced,
                        "description": tool.description or "",
                        "parameters": tool.input_schema or {"type": "object", "properties": {}},
                    },
                }
            )
        return schemas

    async def execute_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
    ) -> str:
        """Route a tool call to its owning server and return a JSON string.

        The returned string is always valid JSON: either the upstream tool
        payload or an ``{"error": ...}`` object describing a graceful failure.
        """
        namespaced = self._resolve_tool(name)
        if namespaced is None:
            return self._error(f"Unknown tool: {name}")

        if COACH_SERVER not in self._connected:
            return self._error(f"MCP server '{COACH_SERVER}' is not connected")

        raw_name = namespaced.split(NAMESPACE_SEPARATOR, 1)[1]
        # C5d: caller-owned dicts are never mutated in place — the raw
        # arguments (and every nested dict) are copied before normalization.
        args: dict[str, Any] = copy.deepcopy(arguments) if arguments else {}
        args = self._apply_default_arguments(namespaced, args)

        try:
            result = await asyncio.wait_for(
                self._client.call_tool(raw_name, args),
                timeout=self.call_timeout,
            )
        except TimeoutError:
            return self._error(f"Tool '{name}' timed out after {self.call_timeout}s")
        except MCPConnectionError as exc:
            return self._error(f"Tool '{name}' failed: {exc}")
        except Exception as exc:  # noqa: BLE001 - surface every failure to the agent loop
            return self._error(f"Tool '{name}' failed: {exc}")

        return self._serialize(result)

    def _apply_default_arguments(self, namespaced: str, args: dict[str, Any]) -> dict[str, Any]:
        """Normalize the argument shape and inject defaults behind the schema gate.

        The coach-mcp sidecar (mcp 2.x ``MCPServer``) exposes every tool as a
        single ``params`` Pydantic-model argument whose schema is a local
        ``#/$defs/<Model>`` reference. Server-side call sites speak the flat
        legacy shape while the model speaks the wrapped shape it reads from
        the schema; normalizing here — at the single transport boundary — makes
        both shapes work and keeps the sidecar contract out of every call
        site (#248 B2b).

        C5: the default ``response_format`` is injected into the DECLARED
        container (``params`` when the schema is params-wrapped, top level when
        flat) only when the locally dereferenced target schema explicitly
        declares ``response_format`` or is permissive (no properties and
        ``additionalProperties`` not ``False``). Event-write models forbid
        extra keys and do not declare it, so they are never injected; an
        unresolvable or cyclic reference fails closed with a tool-name-only
        warning.
        """
        schema = self._tools[namespaced].input_schema or {}
        defs = schema.get("$defs")
        root = self._dereference(namespaced, schema, defs)
        if root is None:
            return args
        properties = root.get("properties")
        if not isinstance(properties, dict):
            properties = {}
        if "params" in properties:
            container = self._dereference(namespaced, properties["params"], defs)
            if container is None:
                return args
            if "params" not in args:
                args = {"params": args}
            params = args.get("params")
            if isinstance(params, dict) and self._permits_default(container):
                for key, value in COACH_DEFAULT_ARGUMENTS.items():
                    params.setdefault(key, value)
            return args
        if self._permits_default(root):
            for key, value in COACH_DEFAULT_ARGUMENTS.items():
                args.setdefault(key, value)
        return args

    @classmethod
    def _dereference(
        cls,
        tool_name: str,
        schema: Any,
        defs: Any,
    ) -> dict[str, Any] | None:
        """Resolve a local ``#/$defs/<Key>`` chain, failing closed.

        Only same-document local pointers are followed (C5a) — an external
        URL, a filesystem path or any non-local ``$ref`` is treated as
        unresolvable with zero network/filesystem access. A visited-key set
        plus the hard :data:`_MAX_REF_HOPS` cap bounds cycles and deep DAGs
        (C5b). Any failure logs one tool-name-only warning and returns
        ``None`` so the caller skips injection (C5c).
        """
        current = schema
        visited: set[str] = set()
        hops = 0
        while isinstance(current, dict):
            ref = current.get("$ref")
            if ref is None:
                return current
            if not isinstance(ref, str) or not ref.startswith(_LOCAL_REF_PREFIX):
                break
            key = ref[len(_LOCAL_REF_PREFIX) :]
            if not key or "/" in key or key in visited or hops >= _MAX_REF_HOPS:
                break
            target = defs.get(key) if isinstance(defs, dict) else None
            if not isinstance(target, dict):
                break
            visited.add(key)
            hops += 1
            current = target
        logger.warning(_SCHEMA_GATE_WARNING, tool_name)
        return None

    @staticmethod
    def _permits_default(schema: dict[str, Any]) -> bool:
        """Return True when a dereferenced target schema can accept the default."""
        properties = schema.get("properties")
        if isinstance(properties, dict) and "response_format" in properties:
            return True
        has_properties = isinstance(properties, dict) and bool(properties)
        return not has_properties and schema.get("additionalProperties") is not False

    def _resolve_tool(self, name: str) -> str | None:
        """Resolve a namespaced or raw tool name to its registry key."""
        if name in self._tools:
            return name
        return self._raw_to_namespaced.get(name)

    @classmethod
    def _serialize(cls, result: Any) -> str:
        """Serialise an MCP tool result into a JSON string."""
        text = cls._extract_text(result)
        structured = getattr(result, "structured_content", None)
        if isinstance(structured, dict) and structured and structured != {"result": text}:
            # A genuine structured payload. mcp 2.x wraps a string-returning
            # tool's text as ``{"result": <text>}`` — serialising that
            # envelope would double-encode the payload and every downstream
            # JSON parser would see a foreign ``result`` key (#248 B2b).
            return json.dumps(structured)
        if getattr(result, "is_error", False):
            return cls._error(text or "Unknown MCP tool error")
        return text or "{}"

    @staticmethod
    def _extract_text(result: Any) -> str:
        """Extract the first text content block from an MCP tool result."""
        content = getattr(result, "content", None) or []
        for item in content:
            if getattr(item, "type", None) == "text":
                return str(item.text)
        return ""

    @staticmethod
    def _error(message: str) -> str:
        """Build a JSON error payload."""
        return json.dumps({"error": message})

    async def __aenter__(self) -> "MCPClientHub":
        """Connect and return the hub."""
        await self.connect()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        """Close every session on context exit."""
        await self.close()
