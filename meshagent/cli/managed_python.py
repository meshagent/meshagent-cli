"""Run a managed-agent Python tool with the Monty package bundled by the CLI."""

from __future__ import annotations

import ast
import asyncio
import base64
import ipaddress
import json
import os
import re
import socket
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urljoin, urlsplit, urlunsplit

import jsonschema
from aiohttp import ClientTimeout
from aiohttp.abc import AbstractResolver
from pydantic_monty import NOT_HANDLED, AsyncMonty, MontyRuntimeError, MontySyntaxError
from referencing import Registry

from meshagent.api.client import Whoami
from meshagent.api.error_codes import ErrorCode
from meshagent.api.http import new_client_session, new_tcp_connector
from meshagent.api.messaging import (
    BinaryContent,
    ErrorContent,
    FileContent,
    unpack_content_parts,
)
from meshagent.api.managed_agents import (
    ManagedAgentHttpConnection,
    ManagedAgentPythonTool,
)
from meshagent.api.scheduled_task_runs import (
    ScheduledScriptDiagnostic,
    ScheduledScriptStackFrame,
)
from meshagent.api.toolkit_stream import RoomToolkitError

_MAX_BYTES = 1024 * 1024
_MAX_RECORDED_HTTP_REQUESTS = 4096
_EXECUTION_DEADLINE_SECONDS = 120
_HTTP_TIMEOUT_ENV = "MESHAGENT_MONTY_HTTP_TIMEOUT_SECONDS"
_DEFAULT_HTTP_TIMEOUT_SECONDS = 120
_FORBIDDEN_HEADERS = {
    "host",
    "content-length",
    "transfer-encoding",
    "connection",
    "proxy-authorization",
    "proxy-authenticate",
    "proxy-connection",
    "keep-alive",
    "upgrade",
    "te",
    "trailer",
    "cookie",
    "set-cookie",
    "sec-websocket-accept",
    "sec-websocket-extensions",
    "sec-websocket-key",
    "sec-websocket-protocol",
    "sec-websocket-version",
}
_PRELUDE = """
import json
from dataclasses import dataclass
@dataclass(frozen=True)
class _ToolPrincipal:
    id: str
    type: str
    name: str | None
    participant_id: str | None
@dataclass(frozen=True)
class _InvocationContext:
    caller: _ToolPrincipal | None
    on_behalf_of: _ToolPrincipal | None
_caller_data = json.loads(_meshagent_caller)
context = _InvocationContext(
    _ToolPrincipal(_caller_data['id'], _caller_data['type'], _caller_data['email'], None)
    if _caller_data is not None else None,
    None,
)
class _HttpResponse:
    def __init__(self, response):
        self.status = response['status']
        self.status_code = self.status
        self.headers = response['headers']
        self.text = response['text']
    def json(self):
        return json.loads(self.text)
    def raise_for_status(self):
        if self.status >= 400:
            raise RuntimeError('HTTP request failed with status ' + str(self.status))
class _Http:
    async def request(self, url=None, *, connection=None, path=None, method='GET', headers=None, params=None, json=None, body=None):
        import json as codec
        response = codec.loads(await _meshagent_http(codec.dumps({'url': url, 'connection': connection, 'path': path, 'method': method, 'headers': headers or {}, 'params': params or {}, 'json': json, 'body': body})))
        if 'error' in response:
            raise RuntimeError(response['error'])
        return _HttpResponse(response)
http = _Http()
"""


_CONTENT_FIELDS = {
    "TextContent": ("text: str",),
    "JsonContent": ("json: object",),
    "BinaryContent": ("data: bytes", "headers: dict | None = None"),
    "FileContent": ("data: bytes", "name: str", "mime_type: str"),
    "LinkContent": ("url: str", "name: str"),
    "EmptyContent": (),
    "ErrorContent": ("text: str", "code: int | None = None"),
}
_CONTENT_PRELUDE = (
    "\n".join(
        "\n".join(
            ("@dataclass", f"class {name}:", *(f"    {field}" for field in fields))
        )
        if fields
        else f"@dataclass\nclass {name}:\n    pass"
        for name, fields in _CONTENT_FIELDS.items()
    )
    + "\n_meshagent_content_exports = {"
    + ", ".join(f"{name!r}: {name}" for name in _CONTENT_FIELDS)
    + """}
import json as _meshagent_content_json
def _meshagent_managed_tool_result(value):
    if isinstance(value, FileContent):
        return (_meshagent_content_json.dumps({"type": "file", "name": value.name, "mime_type": value.mime_type}), value.data)
    if isinstance(value, BinaryContent):
        return (_meshagent_content_json.dumps({"type": "binary", "headers": value.headers or {}}), value.data)
    if isinstance(value, JsonContent):
        return _meshagent_content_json.dumps(value.json)
    if isinstance(value, TextContent):
        return (_meshagent_content_json.dumps({"type": "text", "text": value.text}), b"")
    if isinstance(value, LinkContent):
        return (_meshagent_content_json.dumps({"type": "link", "name": value.name, "url": value.url}), b"")
    if isinstance(value, ErrorContent):
        return (_meshagent_content_json.dumps({"type": "error", "text": value.text, "code": value.code}), b"")
    if isinstance(value, EmptyContent):
        return (_meshagent_content_json.dumps({"type": "empty"}), b"")
    return _meshagent_content_json.dumps(value)
"""
)


def _bind_content_imports(source: str) -> str:
    """Resolve MeshAgent content imports against the sandbox's classes."""
    if "meshagent.api" not in source:
        return source
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return source
    encoded = source.encode("utf-8")
    line_starts = [0]
    for line in encoded.splitlines(keepends=True):
        line_starts.append(line_starts[-1] + len(line))
    imports = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        and node.level == 0
        and node.module in {"meshagent.api", "meshagent.api.messaging"}
        and all(alias.name in _CONTENT_FIELDS for alias in node.names)
    ]
    for node in sorted(
        imports, key=lambda node: (node.lineno, node.col_offset), reverse=True
    ):
        if node.end_lineno is None or node.end_col_offset is None:
            continue
        start = line_starts[node.lineno - 1] + node.col_offset
        end = line_starts[node.end_lineno - 1] + node.end_col_offset
        bindings = "; ".join(
            f"{alias.asname or alias.name} = _meshagent_content_exports[{alias.name!r}]"
            for alias in node.names
        )
        encoded = (
            encoded[:start]
            + bindings.encode()
            + b"\n" * (node.end_lineno - node.lineno)
            + encoded[end:]
        )
    return encoded.decode("utf-8")


def _decode_tool_result(result: object) -> Any:
    if isinstance(result, str) and len(result) <= _MAX_BYTES:
        return json.loads(result)
    if isinstance(result, tuple) and len(result) == 2:
        header, data = result
        if (
            isinstance(header, str)
            and isinstance(data, bytes)
            and len(header.encode("utf-8")) + len(data) <= _MAX_BYTES
        ):
            content = unpack_content_parts(json.loads(header), data)
            output = content.to_json()
            if isinstance(content, (BinaryContent, FileContent)):
                output["data"] = base64.b64encode(content.data).decode("ascii")
            return output
    raise ValueError("tool result is invalid or exceeds 1 MiB")


class _PinnedResolver(AbstractResolver):
    def __init__(self, host: str, addresses: list[tuple[int, str]]) -> None:
        self.host = host
        self.addresses = addresses

    async def resolve(
        self, host: str, port: int = 0, family: int = 0
    ) -> list[dict[str, Any]]:
        if host != self.host:
            raise OSError("unexpected HTTP destination")
        return [
            {
                "hostname": host,
                "host": address,
                "port": port,
                "family": address_family,
                "proto": socket.IPPROTO_TCP,
                "flags": socket.AI_NUMERICHOST,
            }
            for address_family, address in self.addresses
        ]

    async def close(self) -> None:
        pass


def _checked_url(value: str) -> tuple[str, Any]:
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError("URL must be HTTP(S), without credentials or fragment")
    return value, parsed


def _origin(parsed: Any) -> tuple[str, str, int]:
    return (
        parsed.scheme,
        parsed.hostname,
        parsed.port or (443 if parsed.scheme == "https" else 80),
    )


def _header_name(name: str) -> str:
    if (
        re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) is None
        or name.lower() in _FORBIDDEN_HEADERS
    ):
        raise ValueError("invalid HTTP header name")
    return name.lower()


def _header_value(value: str) -> str:
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise ValueError("invalid HTTP header value")
    return value


async def _public_addresses(host: str, port: int) -> list[tuple[int, str]]:
    try:
        records = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
    except OSError as error:
        raise ValueError("could not resolve HTTP destination") from error
    addresses = [(family, record[0]) for family, _, _, _, record in records]
    if not addresses or any(
        not ipaddress.ip_address(address).is_global for _, address in addresses
    ):
        raise ValueError("HTTP destination must resolve to public addresses")
    return addresses


def _http_timeout_seconds() -> int:
    configured = os.getenv(_HTTP_TIMEOUT_ENV)
    if configured is None:
        return _DEFAULT_HTTP_TIMEOUT_SECONDS
    configured = configured.strip()
    if re.fullmatch(r"\+?[0-9]+", configured):
        try:
            timeout = int(configured)
        except ValueError:
            pass
        else:
            if 1 <= timeout <= 2**32 - 1:
                return timeout
    raise ValueError(f"{_HTTP_TIMEOUT_ENV} must be a positive integer in seconds")


async def _http_request(
    request: Mapping[str, Any],
    connections: Mapping[str, ManagedAgentHttpConnection],
    proxy: Mapping[str, str] | None,
    allow_private_http: bool,
) -> tuple[dict[str, Any], dict[str, Any]]:
    connection_name = request.get("connection")
    raw_url = request.get("url")
    path = request.get("path")
    if connection_name is not None and raw_url is None:
        connection = connections.get(connection_name)
        if connection is None:
            raise ValueError("unknown HTTP connection")
        base, base_parts = _checked_url(connection.base_url)
        target = urljoin(base, path or "")
        target, parsed = _checked_url(target)
        if _origin(parsed) != _origin(base_parts):
            raise ValueError("connection path must stay on its configured origin")
    elif isinstance(raw_url, str) and connection_name is None and path is None:
        connection = None
        target, parsed = _checked_url(raw_url)
    else:
        raise ValueError("provide either url or connection (with optional path)")
    params = request.get("params") or {}
    if not isinstance(params, dict) or any(
        not isinstance(value, (str, int, float, bool)) for value in params.values()
    ):
        raise ValueError("query parameters must be strings, numbers, or booleans")
    if params:
        query = parsed.query + ("&" if parsed.query else "") + urlencode(params)
        target = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, query, ""))
    method = request.get("method", "GET")
    if method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}:
        raise ValueError("unsupported HTTP method")
    headers: dict[str, str] = {}
    secret_headers: dict[str, dict[str, str]] = {}
    if connection is not None:
        if connection.use_proxy_secret is not None:
            secret_headers["authorization"] = {
                "secret_id": connection.use_proxy_secret,
                "prefix": "Bearer ",
            }
        for entry in connection.headers:
            name = _header_name(entry.name)
            if entry.secret is not None:
                secret_headers[name] = {
                    "secret_id": entry.secret.id,
                    "prefix": entry.prefix,
                }
            else:
                assert entry.value is not None
                headers[name] = _header_value(entry.value)
    has_secrets = bool(secret_headers)
    supplied_headers = request.get("headers") or {}
    if not isinstance(supplied_headers, dict):
        raise ValueError("HTTP headers must be an object")
    for raw_name, raw_value in supplied_headers.items():
        if not isinstance(raw_name, str) or not isinstance(raw_value, str):
            raise ValueError("HTTP headers must be strings")
        name = _header_name(raw_name)
        if name in secret_headers or (has_secrets and name == "authorization"):
            raise ValueError(f"header {name} is controlled by the HTTP host")
        headers[name] = _header_value(raw_value)
    addresses = None
    if not allow_private_http:
        addresses = await _public_addresses(parsed.hostname, _origin(parsed)[2])
    if has_secrets:
        if proxy is None:
            raise ValueError(
                "secret-backed HTTP requires authenticated proxy credentials"
            )
        base_url, _ = _checked_url(proxy["base_url"])
        query = {"url": target}
        if (
            connection is not None
            and connection.use_proxy_secret is not None
            and len(secret_headers) == 1
        ):
            query["secret-id"] = connection.use_proxy_secret
        else:
            query["secret-headers"] = json.dumps(secret_headers, separators=(",", ":"))
        target = base_url.rstrip("/") + "/proxy-request?" + urlencode(query)
        headers["authorization"] = "Bearer " + proxy["token"]
    body = request.get("body")
    json_body = request.get("json")
    if body is not None and not isinstance(body, str):
        raise ValueError("HTTP body must be a string")
    if body is not None and json_body is not None:
        raise ValueError("provide either json or body")
    connector = (
        new_tcp_connector(resolver=_PinnedResolver(parsed.hostname, addresses))
        if addresses and not has_secrets
        else None
    )
    options = {"connector": connector} if connector is not None else {}
    async with new_client_session(
        timeout=ClientTimeout(total=_http_timeout_seconds()), trust_env=False, **options
    ) as client:
        try:
            async with client.request(
                method,
                target,
                headers=headers,
                data=body,
                json=json_body,
                allow_redirects=False,
            ) as response:
                content = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    if len(content) + len(chunk) > _MAX_BYTES:
                        raise ValueError("HTTP response exceeds 1 MiB")
                    content.extend(chunk)
                value = {
                    "status": response.status,
                    "headers": {
                        name.lower(): value
                        for name, value in response.headers.items()
                        if name.lower() != "set-cookie"
                    },
                    "text": content.decode("utf-8", errors="replace"),
                }
                return value, {
                    "method": method,
                    "connection": connection_name,
                    "status": response.status,
                }
        except asyncio.TimeoutError as error:
            raise ValueError("HTTP request timed out") from error
        except OSError as error:
            raise ValueError("HTTP request failed") from error


async def run_embedded_tool(
    tool: ManagedAgentPythonTool,
    connections: Mapping[str, ManagedAgentHttpConnection],
    arguments: dict[str, Any],
    environment: Mapping[str, str],
    proxy: Mapping[str, str] | None,
    allow_private_http: bool,
    *,
    caller: Whoami | None = None,
) -> dict[str, Any]:
    """Execute the current source without an external runner installation."""
    validator = jsonschema.Draft202012Validator(tool.input_schema, registry=Registry())
    error = next(validator.iter_errors(arguments), None)
    if error is not None:
        path = "".join(
            "/" + str(part).replace("~", "~0").replace("/", "~1")
            for part in error.absolute_path
        )
        location = f"input at {json.dumps(path)}" if path else "input"
        if error.validator == "required":
            missing = next(
                name for name in error.validator_value if name not in error.instance
            )
            reason = f"{json.dumps(missing)} is a required property"
        elif error.validator == "type":
            reason = f"value is not of type {json.dumps(error.validator_value)}"
        else:
            reason = f"violates the {error.validator or 'schema'} constraint"
        message = f"Tool arguments do not match the input schema: {location}: {reason}"
        message = message[:1024]
        raise RoomToolkitError(
            400,
            message,
            "invalid_request",
            content=ErrorContent(text=message, code=ErrorCode.INVALID_REQUEST),
        )
    traces: list[dict[str, Any]] = []
    logs: list[str] = []

    async def host_http(encoded: str) -> str:
        if len(encoded) > _MAX_BYTES:
            return json.dumps({"error": "HTTP request exceeds 1 MiB"})
        try:
            request = json.loads(encoded)
            if not isinstance(request, dict):
                raise ValueError("invalid HTTP request")
            value, trace = await _http_request(
                request, connections, proxy, allow_private_http
            )
            if len(traces) < _MAX_RECORDED_HTTP_REQUESTS:
                traces.append(trace)
            return json.dumps(value)
        except (ValueError, KeyError, TypeError) as error:
            return json.dumps({"error": str(error)})

    def host_os(
        *, name: str, args: tuple[Any, ...], kwargs: dict[str, Any], **_: Any
    ) -> Any:
        if name == "os.getenv":
            key = args[0] if args else kwargs["key"]
            default = args[1] if len(args) > 1 else kwargs.get("default")
            return environment.get(key, default)
        if name == "os.environ":
            return dict(environment)
        return NOT_HANDLED

    def on_print(_stream: str, text: str) -> None:
        if sum(len(item) for item in logs) < 16384:
            logs.append(text[: 16384 - sum(len(item) for item in logs)])

    async def execute() -> Any:
        bundle_root = vars(sys).get("_MEIPASS")
        binary_path = (
            Path(bundle_root)
            / "meshagent"
            / "cli"
            / "bin"
            / ("monty.exe" if os.name == "nt" else "monty")
            if bundle_root is not None
            else None
        )
        async with AsyncMonty(
            binary_path=binary_path,
            min_processes=0,
            max_processes=1,
            request_timeout=_EXECUTION_DEADLINE_SECONDS,
        ) as pool:
            async with pool.checkout(
                script_name=f"{tool.name}.py",
                limits={
                    "max_feed_duration_secs": 30,
                    "max_turn_duration_secs": 10,
                    "max_memory": 64 * 1024 * 1024,
                    # Monty requires a finite value. The deadline bounds host calls.
                    "max_suspensions": sys.maxsize,
                    "max_total_sleep_secs": 0,
                },
            ) as session:
                await session.feed_run(
                    _PRELUDE + _CONTENT_PRELUDE,
                    inputs={
                        "_meshagent_caller": (
                            caller.model_dump_json(include={"id", "type", "email"})
                            if caller is not None
                            else "null"
                        ),
                    },
                )
                program = (
                    f"{_bind_content_imports(tool.source)}\n\nimport json as _meshagent_json\n"
                    f"_meshagent_managed_tool_result(await {tool.entrypoint or tool.name}(_meshagent_json.loads(_meshagent_input)))"
                )
                return await session.feed_run(
                    program,
                    inputs={"_meshagent_input": json.dumps(arguments)},
                    external_lookup={"_meshagent_http": host_http},
                    os=host_os,
                    print_callback=on_print,
                )

    try:
        result = await asyncio.wait_for(execute(), timeout=_EXECUTION_DEADLINE_SECONDS)
        return {
            "result": _decode_tool_result(result),
            "logs": "".join(logs),
            "requests": traces,
        }
    except (MontyRuntimeError, MontySyntaxError) as error:
        kind = type(error.exception()).__name__
        source_lines = tool.source.count("\n") + 1
        diagnostic = ScheduledScriptDiagnostic(
            kind=kind,
            stack=[
                ScheduledScriptStackFrame(line=frame.line, column=frame.column)
                for frame in error.traceback()[-64:]
                if frame.filename == "<python-input-1>"
                and 1 <= frame.line <= source_lines
            ],
        )
        if kind == "PermissionError":
            raise RoomToolkitError(
                403, "Permission denied", "permission_denied", diagnostic=diagnostic
            ) from None
        raise RoomToolkitError(
            502, "Tool execution failed", "tool_execution_failed", diagnostic=diagnostic
        ) from None
    except Exception as error:
        kind = "TimeoutError" if isinstance(error, TimeoutError) else "OperationError"
        raise RoomToolkitError(
            502,
            "Tool execution failed",
            "tool_execution_failed",
            diagnostic=ScheduledScriptDiagnostic(kind=kind, stack=[]),
        ) from None
