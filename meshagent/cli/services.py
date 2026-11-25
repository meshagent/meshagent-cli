# ---------------------------------------------------------------------------
#  Imports
# ---------------------------------------------------------------------------
import typer
from rich import print
from typing import Annotated, Literal, Optional
from meshagent.cli.common_options import ProjectIdOption
from aiohttp import ClientResponseError, ClientTimeout
import pathlib
import json
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse, urlunparse
import yaml
from meshagent.cli import async_typer
from meshagent.api.services import well_known_service_path
from meshagent.api.oauth import OAuthClientConfig
from meshagent.api.specs.service import (
    ANNOTATION_SERVICE_ID,
    AgentTemplateSpec,
    ContainerTemplateSpec,
    ExternalServiceSpec,
    ExternalServiceTemplateSpec,
    MCPEndpointSpec,
    EndpointSpec,
    PortSpec,
    ServiceMetadata,
    ServiceSpec,
    ServiceTemplateContainerMountSpec,
    ServiceTemplateMetadata,
    ServiceTemplateSpec,
    TemplateEnvironmentVariable,
)
import asyncio
import shlex
import uuid

import os
import signal
import atexit
import ctypes
import sys


from meshagent.cli.helper import (
    get_client,
    print_json_table,
    resolve_project_id,
    resolve_room,
)
from meshagent.api import RoomException
from meshagent.api.client import Meshagent, NotFoundError
from meshagent.api.http import new_client_session
from meshagent.cli.common_options import OutputFormatOption

from pydantic import RootModel
from pydantic_yaml import parse_yaml_raw_as


from meshagent.cli.call import _make_call


app = async_typer.AsyncTyper(help="Manage services for your project")


async def _show_service_telemetry(
    signal: Literal["logs", "traces", "metrics"],
    project_id: str | None,
    service_id: str,
    room: str | None,
    output: str,
    attrs: bool,
) -> None:
    from meshagent.cli.sessions import (
        _log_rows,
        _metric_rows,
        _print_json,
        _print_tree_line,
        _span_tree_lines,
    )

    client = await get_client()
    try:
        records = await client.list_service_telemetry(
            project_id=await resolve_project_id(project_id=project_id),
            service_id=service_id,
            room_name=room,
            signal=signal,
        )
    finally:
        await client.close()

    if output == "json":
        _print_json({signal: records})
    elif not records:
        typer.echo(f"No {signal} found for service {service_id}")
    elif signal == "traces":
        for line in _span_tree_lines(
            records,
            trace_id=None,
            name_filter=None,
            min_duration_ns=None,
            include_attrs=attrs,
        ):
            _print_tree_line(line)
    elif signal == "logs":
        print_json_table(_log_rows(records, include_attrs=attrs))
    else:
        print_json_table(
            _metric_rows(records, include_attrs=attrs, include_buckets=False)
        )


@app.async_command("logs", help="Show service logs")
async def service_logs(
    service_id: str,
    *,
    project_id: ProjectIdOption,
    room: Annotated[
        str | None, typer.Option("--room", help="Room that owns the service")
    ] = None,
    output: OutputFormatOption = "table",
    attrs: Annotated[
        bool, typer.Option("--attrs", help="Include telemetry attributes")
    ] = False,
) -> None:
    await _show_service_telemetry("logs", project_id, service_id, room, output, attrs)


@app.async_command("traces", help="Show service traces")
async def service_traces(
    service_id: str,
    *,
    project_id: ProjectIdOption,
    room: Annotated[
        str | None, typer.Option("--room", help="Room that owns the service")
    ] = None,
    output: OutputFormatOption = "table",
    attrs: Annotated[
        bool, typer.Option("--attrs", help="Include telemetry attributes")
    ] = False,
) -> None:
    await _show_service_telemetry("traces", project_id, service_id, room, output, attrs)


@app.async_command("metrics", help="Show service metrics")
async def service_metrics(
    service_id: str,
    *,
    project_id: ProjectIdOption,
    room: Annotated[
        str | None, typer.Option("--room", help="Room that owns the service")
    ] = None,
    output: OutputFormatOption = "table",
    attrs: Annotated[
        bool, typer.Option("--attrs", help="Include telemetry attributes")
    ] = False,
) -> None:
    await _show_service_telemetry(
        "metrics", project_id, service_id, room, output, attrs
    )


class ServiceTemplateValues(RootModel[dict[str, str]]):
    pass


@dataclass(slots=True)
class _SpecInputError(Exception):
    headline: str
    description: str
    validation_details: str
    guidance_lines: tuple[str, ...] = ()

    def __str__(self) -> str:
        sections = [
            self.headline,
            self.description,
            f"Validation details: {self.validation_details}",
        ]
        if self.guidance_lines:
            sections.append("\n".join(self.guidance_lines))
        return "\n\n".join(sections)


@dataclass(slots=True)
class _DiscoveredOAuthEndpoints:
    authorization_endpoint: str
    token_endpoint: str
    no_pkce: Optional[bool]


@dataclass(frozen=True, slots=True)
class _ServiceCommandScope:
    room_name: Optional[str]

    @property
    def is_global(self) -> bool:
        return self.room_name is None


_SpecFormat = Literal["service", "template"]


def _print_spec_input_error(error: _SpecInputError) -> None:
    print(f"[red]{error.headline}[/red]")
    print()
    print(error.description)
    print()
    print(f"Validation details: {error.validation_details}")
    if error.guidance_lines:
        print()
        for line in error.guidance_lines:
            print(line)


def _load_template_values(
    values_file: Optional[str],
    values: Optional[list[str]] = None,
) -> dict[str, str]:
    template_values: dict[str, str] = {}

    if values_file is not None:
        with open(str(pathlib.Path(values_file).expanduser().resolve()), "rb") as f:
            template_values = parse_yaml_raw_as(ServiceTemplateValues, f.read()).root

    if values:
        for item in values:
            if "=" not in item:
                raise typer.BadParameter("Template values must be key=value")
            key, value = item.split("=", 1)
            if not key:
                raise typer.BadParameter("Template values must include a key")
            template_values[key] = value

    return template_values


async def _fetch_url_bytes(
    url: str,
    *,
    headers: Optional[dict[str, str]] = None,
    timeout: Optional[float] = None,
) -> tuple[bytes, str]:
    kwargs = {}
    if timeout is not None:
        kwargs["timeout"] = ClientTimeout(total=timeout)
    async with new_client_session(**kwargs) as session:
        async with session.get(url, headers=headers) as resp:
            if resp.status >= 400:
                body = await resp.text()
                raise RuntimeError(f"HTTP {resp.status}: {body}")
            return await resp.read(), resp.charset or "utf-8"


async def _load_yaml_bytes(
    *, file: Optional[str], url: Optional[str], name: str
) -> bytes:
    if file and url:
        raise typer.BadParameter("Provide only one of --file or --url")
    if not file and not url:
        raise typer.BadParameter("Provide --file or --url")

    if url:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise typer.BadParameter("URL must start with http:// or https://")
        try:
            data, _charset = await _fetch_url_bytes(url)
            return data
        except Exception as exc:
            raise typer.BadParameter(f"Unable to read {name} from {url}: {exc}")

    try:
        with open(str(pathlib.Path(file).expanduser().resolve()), "rb") as f:
            return f.read()
    except Exception as exc:
        raise typer.BadParameter(f"Unable to read {name} from {file}: {exc}")


async def _load_yaml_text(*, file: Optional[str], url: Optional[str], name: str) -> str:
    if file and url:
        raise typer.BadParameter("Provide only one of --file or --url")
    if not file and not url:
        raise typer.BadParameter("Provide --file or --url")

    if url:
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https"):
            raise typer.BadParameter("URL must start with http:// or https://")
        try:
            data, charset = await _fetch_url_bytes(url)
            return data.decode(charset)
        except Exception as exc:
            raise typer.BadParameter(f"Unable to read {name} from {url}: {exc}")

    try:
        with open(
            str(pathlib.Path(file).expanduser().resolve()), "r", encoding="utf-8"
        ) as f:
            return f.read()
    except Exception as exc:
        raise typer.BadParameter(f"Unable to read {name} from {file}: {exc}")


def _ensure_single_source(
    *, file: Optional[str], url: Optional[str], mcp: Optional[str], name: str
) -> None:
    provided = [file is not None, url is not None, mcp is not None]
    if sum(provided) != 1:
        raise typer.BadParameter(
            f"Provide exactly one of --file, --url, or --mcp for {name}"
        )


def _normalize_http_url(value: str) -> str:
    trimmed = value.strip()
    if trimmed == "":
        raise typer.BadParameter("MCP server URL cannot be empty")

    parsed = urlparse(trimmed)
    if parsed.scheme == "":
        parsed = urlparse(f"https://{trimmed}")

    if parsed.scheme not in ("http", "https"):
        raise typer.BadParameter("MCP server URL must use http:// or https://")
    if parsed.netloc == "":
        raise typer.BadParameter("MCP server URL must include a hostname")
    if parsed.query != "" or parsed.fragment != "":
        raise typer.BadParameter(
            "MCP server URL must not include query parameters or a fragment"
        )

    path = parsed.path or ""
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")

    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


def _oauth_discovery_urls(*, server_url: str) -> list[str]:
    parsed = urlparse(server_url)
    path = parsed.path or ""
    stripped_path = path.rstrip("/")
    if stripped_path == "":
        stripped_path = ""

    candidates = [
        urlunparse(
            (
                parsed.scheme,
                parsed.netloc,
                f"/.well-known/oauth-authorization-server{stripped_path}",
                "",
                "",
                "",
            )
        ),
        urlunparse(
            (
                parsed.scheme,
                parsed.netloc,
                f"/.well-known/openid-configuration{stripped_path}",
                "",
                "",
                "",
            )
        ),
        urlunparse(
            (
                parsed.scheme,
                parsed.netloc,
                "/.well-known/oauth-authorization-server",
                "",
                "",
                "",
            )
        ),
        urlunparse(
            (
                parsed.scheme,
                parsed.netloc,
                "/.well-known/openid-configuration",
                "",
                "",
                "",
            )
        ),
    ]

    ordered: list[str] = []
    for candidate in candidates:
        if candidate not in ordered:
            ordered.append(candidate)
    return ordered


def _normalize_discovered_endpoint(
    *, metadata_url: str, value: object
) -> Optional[str]:
    if not isinstance(value, str):
        return None
    endpoint = value.strip()
    if endpoint == "":
        return None
    return urljoin(metadata_url, endpoint)


async def _fetch_json_url(url: str) -> dict[str, object]:
    data, charset = await _fetch_url_bytes(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "meshagent-cli/0.28",
        },
        timeout=10,
    )
    payload = json.loads(data.decode(charset))

    if not isinstance(payload, dict):
        raise ValueError("metadata payload is not an object")
    return payload


async def _discover_oauth_endpoints_for_mcp(
    *, server_url: str
) -> Optional[_DiscoveredOAuthEndpoints]:
    for metadata_url in _oauth_discovery_urls(server_url=server_url):
        try:
            payload = await _fetch_json_url(metadata_url)
        except Exception:
            continue

        authorization_endpoint = _normalize_discovered_endpoint(
            metadata_url=metadata_url,
            value=payload.get("authorization_endpoint"),
        )
        token_endpoint = _normalize_discovered_endpoint(
            metadata_url=metadata_url,
            value=payload.get("token_endpoint"),
        )
        if authorization_endpoint is None or token_endpoint is None:
            continue

        no_pkce: Optional[bool] = None
        methods = payload.get("code_challenge_methods_supported")
        if isinstance(methods, list):
            normalized_methods = {
                method.strip().upper()
                for method in methods
                if isinstance(method, str) and method.strip() != ""
            }
            if len(normalized_methods) > 0:
                no_pkce = not (
                    "S256" in normalized_methods or "PLAIN" in normalized_methods
                )

        return _DiscoveredOAuthEndpoints(
            authorization_endpoint=authorization_endpoint,
            token_endpoint=token_endpoint,
            no_pkce=no_pkce,
        )

    return None


def _slugify_name(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    if slug == "":
        return "mcp-service"
    if not slug[0].isalpha():
        return f"mcp-{slug}"
    return slug


def _default_mcp_service_name(*, server_url: str) -> str:
    parsed = urlparse(server_url)
    host = parsed.hostname or "mcp-service"
    if host.startswith("www."):
        host = host[4:]

    host_parts = [part for part in host.split(".") if part != ""]
    host_token = host_parts[0] if len(host_parts) > 0 else "mcp"
    if host_token == "mcp" and len(host_parts) > 1:
        host_token = host_parts[1]

    segments = [segment for segment in parsed.path.split("/") if segment != ""]
    path_token: Optional[str] = None
    if len(segments) > 0:
        last = segments[-1]
        if last.lower() == "mcp" and len(segments) > 1:
            path_token = segments[-2]
        elif last.lower() != "mcp":
            path_token = last

    if path_token is None or path_token.lower() == host_token.lower():
        return _slugify_name(host_token)
    return _slugify_name(f"{host_token}-{path_token}")


def _build_external_mcp_service_spec(
    *,
    mcp_url: str,
    oauth: Optional[OAuthClientConfig],
) -> ServiceSpec:
    parsed = urlparse(mcp_url)
    endpoint_path = parsed.path or "/"
    if endpoint_path != "/" and endpoint_path.endswith("/"):
        endpoint_path = endpoint_path.rstrip("/")

    external_url = urlunparse((parsed.scheme, parsed.netloc, "", "", "", ""))
    if parsed.port is not None:
        port_num = parsed.port
    elif parsed.scheme == "http":
        port_num = 80
    else:
        port_num = 443

    service_name = _default_mcp_service_name(server_url=mcp_url)

    return ServiceSpec(
        kind="Service",
        version="v1",
        metadata=ServiceMetadata(
            name=service_name,
            description=f"External MCP service at {mcp_url}",
            annotations={ANNOTATION_SERVICE_ID: mcp_url},
        ),
        external=ExternalServiceSpec(url=external_url),
        ports=[
            PortSpec(
                num=port_num,
                type="http",
                endpoints=[
                    EndpointSpec(
                        path=endpoint_path,
                        mcp=MCPEndpointSpec(
                            label=service_name,
                            description=f"MCP tools exposed by {mcp_url}",
                            oauth=oauth,
                        ),
                    )
                ],
            )
        ],
    )


async def _load_service_spec(
    *, file: Optional[str], url: Optional[str], mcp: Optional[str]
) -> ServiceSpec:
    _ensure_single_source(file=file, url=url, mcp=mcp, name="service definition")
    if mcp is None:
        spec_bytes = await _load_yaml_bytes(
            file=file, url=url, name="service definition"
        )
        return parse_yaml_raw_as(ServiceSpec, spec_bytes)

    normalized_mcp_url = _normalize_http_url(mcp)
    discovered = await _discover_oauth_endpoints_for_mcp(server_url=normalized_mcp_url)
    if discovered is None:
        # Server does not advertise OAuth metadata; treat as an unauthenticated MCP.
        return _build_external_mcp_service_spec(
            mcp_url=normalized_mcp_url,
            oauth=None,
        )

    return _build_external_mcp_service_spec(
        mcp_url=normalized_mcp_url,
        oauth=OAuthClientConfig(
            authorization_endpoint=discovered.authorization_endpoint,
            token_endpoint=discovered.token_endpoint,
            no_pkce=discovered.no_pkce if discovered.no_pkce is not None else False,
        ),
    )


def _service_spec_to_template_spec(spec: ServiceSpec) -> ServiceTemplateSpec:
    if spec.external is not None and spec.external.url is None:
        raise typer.BadParameter(
            "Cannot convert a service spec with external.url unset into template format."
        )

    container_template: Optional[ContainerTemplateSpec] = None
    if spec.container is not None:
        template_env: Optional[list[TemplateEnvironmentVariable]] = None
        if spec.container.environment is not None:
            template_env = [
                TemplateEnvironmentVariable(
                    name=env.name,
                    value=env.value,
                    token=env.token,
                    secret=env.secret,
                )
                for env in spec.container.environment
            ]

        template_storage: Optional[ServiceTemplateContainerMountSpec] = None
        if spec.container.storage is not None:
            template_storage = ServiceTemplateContainerMountSpec(
                room=spec.container.storage.room,
                images=spec.container.storage.images,
                files=spec.container.storage.files,
                empty_dirs=spec.container.storage.empty_dirs,
                configs=spec.container.storage.configs,
            )

        container_template = ContainerTemplateSpec(
            environment=template_env,
            image=spec.container.image,
            command=spec.container.command,
            working_dir=spec.container.working_dir,
            storage=template_storage,
            on_demand=spec.container.on_demand,
            writable_root_fs=spec.container.writable_root_fs,
            private=spec.container.private,
        )

    return ServiceTemplateSpec(
        version=spec.version,
        kind="ServiceTemplate",
        metadata=ServiceTemplateMetadata(
            name=spec.metadata.name,
            description=spec.metadata.description,
            repo=spec.metadata.repo,
            icon=spec.metadata.icon,
            annotations=spec.metadata.annotations,
        ),
        agents=[
            AgentTemplateSpec(
                name=agent.name,
                description=agent.description,
                annotations=agent.annotations,
            )
            for agent in spec.agents
        ]
        if spec.agents is not None
        else None,
        ports=spec.ports,
        container=container_template,
        external=ExternalServiceTemplateSpec(url=spec.external.url)
        if spec.external is not None
        else None,
    )


def _apply_service_id_annotation(
    *, model: ServiceSpec | ServiceTemplateSpec, service_id: str
) -> ServiceSpec | ServiceTemplateSpec:
    normalized_id = service_id.strip()
    if normalized_id == "":
        raise typer.BadParameter("--service-id cannot be empty")

    if isinstance(model, ServiceSpec):
        annotations = dict(model.metadata.annotations or {})
        annotations[ANNOTATION_SERVICE_ID] = normalized_id
        return model.model_copy(
            update={
                "metadata": model.metadata.model_copy(
                    update={"annotations": annotations}
                )
            }
        )

    annotations = dict(model.metadata.annotations or {})
    annotations[ANNOTATION_SERVICE_ID] = normalized_id
    return model.model_copy(
        update={
            "metadata": model.metadata.model_copy(update={"annotations": annotations})
        }
    )


def _dump_model_yaml(model: ServiceSpec | ServiceTemplateSpec) -> str:
    return yaml.safe_dump(
        model.model_dump(mode="json", exclude_none=True),
        sort_keys=False,
        allow_unicode=False,
    )


def _service_id_from_create_result(result: str | ServiceSpec) -> str:
    if isinstance(result, ServiceSpec):
        return result.id or ""
    return result


def _annotation_service_id(
    annotations: Optional[dict[str, str]],
) -> Optional[str]:
    if annotations is None:
        return None
    value = annotations.get(ANNOTATION_SERVICE_ID)
    if value is None:
        return None
    normalized = value.strip()
    return normalized or None


def _service_id_from_metadata(
    model: ServiceSpec | ServiceTemplateSpec,
) -> Optional[str]:
    return _annotation_service_id(model.metadata.annotations)


def _require_service_record_id(service: ServiceSpec) -> str:
    if service.id is None or service.id == "":
        raise RoomException("Expected listed service to have an id")
    return service.id


def _resolve_service_command_scope(
    *,
    room: Optional[str],
    global_: bool,
) -> _ServiceCommandScope:
    if room is not None and global_:
        raise typer.BadParameter("Pass either --room or --global, not both.")
    if room is None and not global_:
        raise typer.BadParameter(
            "Pass --room to install in a room or --global to install globally."
        )
    return _ServiceCommandScope(room_name=room)


def _validate_replace_flags(*, force: bool, replace: bool) -> None:
    if force and replace:
        raise typer.BadParameter("Pass only one of --force or --replace.")


async def _list_services_in_scope(
    *,
    client: Meshagent,
    project_id: str,
    scope: _ServiceCommandScope,
) -> list[ServiceSpec]:
    if scope.is_global:
        return await client.list_services(project_id=project_id)
    return await client.list_room_services(
        project_id=project_id,
        room_name=scope.room_name or "",
    )


def _find_service_by_service_annotation_id(
    *,
    services: list[ServiceSpec],
    service_id: str,
) -> Optional[ServiceSpec]:
    for service in services:
        if _annotation_service_id(service.metadata.annotations) == service_id:
            return service
    return None


def _looks_like_uuid(value: str) -> bool:
    try:
        uuid.UUID(value)
    except ValueError:
        return False
    return True


async def _get_service_for_show(
    *,
    client: Meshagent,
    project_id: str,
    scope: _ServiceCommandScope,
    identifier: str,
) -> ServiceSpec:
    normalized_identifier = identifier.strip()
    if normalized_identifier == "":
        print("[red]Service name or id cannot be empty.[/]")
        raise typer.Exit(code=1)

    try:
        if scope.is_global:
            if _looks_like_uuid(normalized_identifier):
                return await client.get_service(
                    project_id=project_id, service_id=normalized_identifier
                )
            return await client.get_service_by_name(
                project_id=project_id, service_name=normalized_identifier
            )

        room_name = scope.room_name or ""
        if _looks_like_uuid(normalized_identifier):
            return await client.get_room_service(
                project_id=project_id,
                room_name=room_name,
                service_id=normalized_identifier,
            )
        return await client.get_room_service_by_name(
            project_id=project_id,
            room_name=room_name,
            service_name=normalized_identifier,
        )
    except NotFoundError:
        scope_text = (
            "global services" if scope.is_global else f"room '{scope.room_name}'"
        )
        print(
            f"[red]No service found for '{normalized_identifier}' in {scope_text}.[/]"
        )
        raise typer.Exit(code=1)


def _print_existing_service_id_error(service_id: str) -> None:
    print(
        f'[red]service already exists with the service id: "{service_id}" use --force to ignore or --replace to replace it[/red]'
    )


def _resolve_target_service_id_for_upsert(
    *,
    target_service_id: Optional[str],
    requested_service_record_id: Optional[str],
    services_in_scope: list[ServiceSpec],
    force: bool,
    replace: bool,
) -> Optional[str]:
    if target_service_id is None:
        return requested_service_record_id

    existing = _find_service_by_service_annotation_id(
        services=services_in_scope,
        service_id=target_service_id,
    )
    if existing is None or force:
        return requested_service_record_id

    existing_id = _require_service_record_id(existing)
    if requested_service_record_id == existing_id:
        return requested_service_record_id

    if replace:
        return existing_id

    _print_existing_service_id_error(target_service_id)
    raise typer.Exit(code=1)


async def _create_service_in_scope(
    *,
    client: Meshagent,
    project_id: str,
    scope: _ServiceCommandScope,
    spec: ServiceSpec,
) -> str:
    if scope.is_global:
        created = await client.create_service(project_id=project_id, service=spec)
        return _service_id_from_create_result(created)
    return await client.create_room_service(
        project_id=project_id,
        service=spec,
        room_name=scope.room_name or "",
    )


async def _update_service_in_scope(
    *,
    client: Meshagent,
    project_id: str,
    scope: _ServiceCommandScope,
    service_id: str,
    spec: ServiceSpec,
) -> str:
    spec.id = service_id
    if scope.is_global:
        updated = await client.update_service(
            project_id=project_id,
            service_id=service_id,
            service=spec,
        )
        return updated.id or service_id
    await client.update_room_service(
        project_id=project_id,
        service_id=service_id,
        service=spec,
        room_name=scope.room_name or "",
    )
    return service_id


async def _create_service_from_template_in_scope(
    *,
    client: Meshagent,
    project_id: str,
    scope: _ServiceCommandScope,
    template: str,
    values: dict[str, str],
) -> str:
    if scope.is_global:
        service = await client.create_service_from_template(
            project_id=project_id,
            template=template,
            values=values,
        )
        return service.id or ""
    service = await client.create_room_service_from_template(
        project_id=project_id,
        template=template,
        values=values,
        room_name=scope.room_name or "",
    )
    return service.id or ""


async def _update_service_from_template_in_scope(
    *,
    client: Meshagent,
    project_id: str,
    scope: _ServiceCommandScope,
    service_id: str,
    template: str,
    values: dict[str, str],
) -> str:
    if scope.is_global:
        service = await client.update_service_from_template(
            project_id=project_id,
            service_id=service_id,
            template=template,
            values=values,
        )
        return service.id or service_id
    service = await client.update_room_service_from_template(
        project_id=project_id,
        service_id=service_id,
        template=template,
        values=values,
        room_name=scope.room_name or "",
    )
    return service.id or service_id


async def _load_input_as_service_spec(
    *, file: Optional[str], url: Optional[str]
) -> ServiceSpec:
    spec_bytes = await _load_yaml_bytes(file=file, url=url, name="service definition")
    try:
        return parse_yaml_raw_as(ServiceSpec, spec_bytes)
    except Exception:
        template_text = await _load_yaml_text(
            file=file, url=url, name="service template"
        )
        template = parse_yaml_raw_as(ServiceTemplateSpec, template_text)
        return template.to_service_spec()


async def _load_input_as_template_spec(
    *, file: Optional[str], url: Optional[str]
) -> ServiceTemplateSpec:
    template_text = await _load_yaml_text(file=file, url=url, name="service template")
    try:
        return parse_yaml_raw_as(ServiceTemplateSpec, template_text)
    except Exception:
        service = parse_yaml_raw_as(ServiceSpec, template_text.encode("utf-8"))
        return _service_spec_to_template_spec(service)


async def _load_command_service_spec(
    *,
    file: Optional[str],
    url: Optional[str],
    wrong_type_command: str,
) -> ServiceSpec:
    spec_text = await _load_yaml_text(file=file, url=url, name="service definition")
    try:
        return parse_yaml_raw_as(ServiceSpec, spec_text.encode("utf-8"))
    except Exception as spec_error:
        try:
            parse_yaml_raw_as(ServiceTemplateSpec, spec_text)
        except Exception:
            raise _SpecInputError(
                headline="Invalid service definition.",
                description=(
                    "The input is not in the correct service definition format."
                ),
                validation_details=str(spec_error),
            ) from spec_error

        raise _SpecInputError(
            headline="Invalid service definition.",
            description="The input is not in the correct service definition format.",
            validation_details=str(spec_error),
            guidance_lines=(
                "This command must be passed a service definition.",
                "It looks like you passed a service template instead.",
                f"Use `{wrong_type_command}` instead.",
            ),
        ) from spec_error


async def _load_command_template_text(
    *,
    file: Optional[str],
    url: Optional[str],
    wrong_type_command: str,
) -> str:
    template_text = await _load_yaml_text(file=file, url=url, name="service template")
    try:
        parse_yaml_raw_as(ServiceSpec, template_text.encode("utf-8"))
    except Exception:
        return template_text

    raise _SpecInputError(
        headline="Invalid service template.",
        description="The input is not in the correct service template format.",
        validation_details="kind",
        guidance_lines=(
            "This command must be passed a service template.",
            "It looks like you passed a service definition instead.",
            f"Use `{wrong_type_command}` instead.",
        ),
    )


async def _render_command_template_input(
    *,
    client: Meshagent,
    template_text: str,
    template_values: dict[str, str],
) -> ServiceTemplateSpec:
    try:
        return await client.render_template(
            template=template_text,
            values=template_values,
        )
    except RoomException as template_error:
        raise _SpecInputError(
            headline="Invalid service template.",
            description="The input is not in the correct service template format.",
            validation_details=str(template_error),
        ) from template_error


async def _load_spec_output(
    *,
    file: Optional[str],
    url: Optional[str],
    mcp: Optional[str],
    format: _SpecFormat,
) -> ServiceSpec | ServiceTemplateSpec:
    _ensure_single_source(file=file, url=url, mcp=mcp, name="service definition")

    if mcp is not None:
        service_spec = await _load_service_spec(file=None, url=None, mcp=mcp)
    else:
        service_spec = await _load_input_as_service_spec(file=file, url=url)

    if format == "service":
        return service_spec
    return _service_spec_to_template_spec(service_spec)


@app.async_command("spec")
async def service_spec(
    *,
    file: Annotated[
        Optional[str],
        typer.Option(
            "--file",
            "-f",
            help=(
                "File path to a service definition. Beginner fallback: point "
                "this at a meshagent.yaml when the app has no Dockerfile. For "
                "a public HTTP route, set container.private: false and "
                "metadata.annotations.meshagent.service.id in the file."
            ),
        ),
    ] = None,
    url: Annotated[
        Optional[str],
        typer.Option("--url", help="URL to a service definition"),
    ] = None,
    mcp: Annotated[
        Optional[str],
        typer.Option(
            "--mcp",
            help=(
                "MCP server URL. Auto-discovers metadata and generates a service spec without creating it."
            ),
        ),
    ] = None,
    format: Annotated[
        _SpecFormat,
        typer.Option(
            "--format",
            help="Output format. 'service' emits Service YAML. 'template' emits ServiceTemplate YAML.",
        ),
    ] = "service",
    service_id: Annotated[
        Optional[str],
        typer.Option(
            "--service-id",
            help=(
                "Optional override for meshagent.service.id in metadata annotations."
            ),
        ),
    ] = None,
):
    """Render a service or template YAML spec without creating a service."""
    model = await _load_spec_output(file=file, url=url, mcp=mcp, format=format)
    if service_id is not None:
        model = _apply_service_id_annotation(model=model, service_id=service_id)
    print(_dump_model_yaml(model), end="")


@app.async_command("create")
async def service_create(
    *,
    project_id: ProjectIdOption,
    file: Annotated[
        Optional[str],
        typer.Option("--file", "-f", help="File path to a service definition"),
    ] = None,
    url: Annotated[
        Optional[str],
        typer.Option("--url", help="URL to a service definition"),
    ] = None,
    mcp: Annotated[
        Optional[str],
        typer.Option(
            "--mcp",
            help=(
                "MCP server URL. Auto-discovers OAuth metadata and creates an external MCP service "
                "configured with discovered OAuth endpoints."
            ),
        ),
    ] = None,
    room: Annotated[Optional[str], typer.Option("--room", help="Room name")] = None,
    global_: Annotated[
        bool,
        typer.Option(
            "--global", help="Create the service globally instead of in a room"
        ),
    ] = False,
    service_id: Annotated[
        Optional[str],
        typer.Option(
            "--service-id",
            help=(
                "Optional override for meshagent.service.id in metadata annotations."
            ),
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Ignore an existing service with the same meshagent.service.id.",
        ),
    ] = False,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace",
            help="Replace an existing service with the same meshagent.service.id.",
        ),
    ] = False,
):
    """Create a service attached to the project.

    Beginner fallback when an app does not have a Dockerfile: write a minimal
    meshagent.yaml, set the HTTP port to published/public, set
    container.private: false for a public route, and include
    metadata.annotations.meshagent.service.id so a route can target the created
    service.
    """
    client: Meshagent | None = None
    try:
        _validate_replace_flags(force=force, replace=replace)
        scope = _resolve_service_command_scope(room=room, global_=global_)
        try:
            if mcp is None:
                spec = await _load_command_service_spec(
                    file=file,
                    url=url,
                    wrong_type_command="meshagent service create-template",
                )
            else:
                spec = await _load_service_spec(file=file, url=url, mcp=mcp)
        except _SpecInputError as exc:
            _print_spec_input_error(exc)
            raise typer.Exit(code=1)
        if service_id is not None:
            spec = _apply_service_id_annotation(model=spec, service_id=service_id)

        client = await get_client()
        project_id = await resolve_project_id(project_id)

        if spec.id is not None:
            print("[red]id cannot be set when creating a service[/red]")
            raise typer.Exit(code=1)

        services_in_scope = await _list_services_in_scope(
            client=client,
            project_id=project_id,
            scope=scope,
        )
        replacement_service_id = _resolve_target_service_id_for_upsert(
            target_service_id=_service_id_from_metadata(spec),
            requested_service_record_id=None,
            services_in_scope=services_in_scope,
            force=force,
            replace=replace,
        )

        try:
            if replacement_service_id is None:
                new_id = await _create_service_in_scope(
                    client=client,
                    project_id=project_id,
                    scope=scope,
                    spec=spec,
                )
            else:
                new_id = await _update_service_in_scope(
                    client=client,
                    project_id=project_id,
                    scope=scope,
                    service_id=replacement_service_id,
                    spec=spec,
                )
        except ClientResponseError as exc:
            if exc.status == 409:
                print(f"[red]Service name already in use: {spec.metadata.name}[/red]")
                raise typer.Exit(code=1)
            raise
        else:
            if replacement_service_id is None:
                print(f"[green]Created service:[/] {new_id}")
            else:
                print(f"[green]Updated service:[/] {new_id}")

    finally:
        if client is not None:
            await client.close()


@app.async_command("update")
async def service_update(
    *,
    project_id: ProjectIdOption,
    id: Optional[str] = None,
    file: Annotated[
        Optional[str],
        typer.Option("--file", "-f", help="File path to a service definition"),
    ] = None,
    url: Annotated[
        Optional[str],
        typer.Option("--url", help="URL to a service definition"),
    ] = None,
    mcp: Annotated[
        Optional[str],
        typer.Option(
            "--mcp",
            help=(
                "MCP server URL. Auto-discovers OAuth metadata and builds an external MCP service "
                "configured with discovered OAuth endpoints."
            ),
        ),
    ] = None,
    create: Annotated[
        Optional[bool],
        typer.Option(
            help="create the service if it does not exist",
        ),
    ] = False,
    room: Annotated[Optional[str], typer.Option("--room", help="Room name")] = None,
    global_: Annotated[
        bool,
        typer.Option(
            "--global", help="Update the global service instead of a room service"
        ),
    ] = False,
    service_id: Annotated[
        Optional[str],
        typer.Option(
            "--service-id",
            help=(
                "Optional override for meshagent.service.id in metadata annotations."
            ),
        ),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Ignore an existing service with the same meshagent.service.id.",
        ),
    ] = False,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace",
            help="Replace an existing service with the same meshagent.service.id.",
        ),
    ] = False,
):
    """Create a service attached to the project."""
    client: Meshagent | None = None
    try:
        _validate_replace_flags(force=force, replace=replace)
        scope = _resolve_service_command_scope(room=room, global_=global_)
        try:
            if mcp is None:
                spec = await _load_command_service_spec(
                    file=file,
                    url=url,
                    wrong_type_command="meshagent service update-template",
                )
            else:
                spec = await _load_service_spec(file=file, url=url, mcp=mcp)
        except _SpecInputError as exc:
            _print_spec_input_error(exc)
            raise typer.Exit(code=1)
        if service_id is not None:
            spec = _apply_service_id_annotation(model=spec, service_id=service_id)
        if spec.id is not None:
            id = spec.id

        client = await get_client()
        project_id = await resolve_project_id(project_id)
        services_in_scope = await _list_services_in_scope(
            client=client,
            project_id=project_id,
            scope=scope,
        )
        id = _resolve_target_service_id_for_upsert(
            target_service_id=_service_id_from_metadata(spec),
            requested_service_record_id=id,
            services_in_scope=services_in_scope,
            force=force,
            replace=replace,
        )

        try:
            if id is None:
                for s in services_in_scope:
                    if s.metadata.name == spec.metadata.name:
                        id = s.id

            if id is None and not create:
                print("[red]pass a service id or specify --create[/red]")
                raise typer.Exit(code=1)

            if id is None:
                id = await _create_service_in_scope(
                    client=client,
                    project_id=project_id,
                    scope=scope,
                    spec=spec,
                )

            else:
                id = await _update_service_in_scope(
                    client=client,
                    project_id=project_id,
                    scope=scope,
                    service_id=id,
                    spec=spec,
                )

        except ClientResponseError as exc:
            if exc.status == 409:
                print(f"[red]Service name already in use: {spec.metadata.name}[/red]")
                raise typer.Exit(code=1)
            raise
        else:
            print(f"[green]Updated service:[/] {id}")

    finally:
        if client is not None:
            await client.close()


@app.async_command("validate")
async def service_validate(
    *,
    file: Annotated[
        str,
        typer.Option("--file", "-f", help="File path to a service definition"),
    ],
):
    """Validate a service spec from a YAML file."""
    try:
        with open(str(pathlib.Path(file).expanduser().resolve()), "rb") as f:
            spec = parse_yaml_raw_as(ServiceSpec, f.read())
    except Exception as exc:
        print(f"[red]Invalid service spec: {exc}[/red]")
        raise typer.Exit(code=1)

    print(f"[green]Service spec is valid:[/] {spec.metadata.name}")


@app.async_command("create-template")
async def service_create_template(
    *,
    project_id: ProjectIdOption,
    file: Annotated[
        Optional[str],
        typer.Option("--file", "-f", help="File path to a service template"),
    ] = None,
    url: Annotated[
        Optional[str],
        typer.Option("--url", help="URL to a service template"),
    ] = None,
    values: Annotated[
        Optional[str],
        typer.Option("--values-file", help="File path to template values"),
    ] = None,
    value: Annotated[
        Optional[list[str]],
        typer.Option(
            "--value",
            "-v",
            help="Template value override (key=value)",
        ),
    ] = None,
    room: Annotated[Optional[str], typer.Option("--room", help="Room name")] = None,
    global_: Annotated[
        bool,
        typer.Option(
            "--global", help="Create the service globally instead of in a room"
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Ignore an existing service with the same meshagent.service.id.",
        ),
    ] = False,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace",
            help="Replace an existing service with the same meshagent.service.id.",
        ),
    ] = False,
):
    """Create a service from a ServiceTemplate spec."""
    client: Meshagent | None = None
    try:
        _validate_replace_flags(force=force, replace=replace)
        scope = _resolve_service_command_scope(room=room, global_=global_)
        try:
            template_text = await _load_command_template_text(
                file=file,
                url=url,
                wrong_type_command="meshagent service create",
            )
        except _SpecInputError as exc:
            _print_spec_input_error(exc)
            raise typer.Exit(code=1)

        template_values = _load_template_values(values, value)
        client = await get_client()
        try:
            template_spec = await _render_command_template_input(
                client=client,
                template_text=template_text,
                template_values=template_values,
            )
        except _SpecInputError as exc:
            _print_spec_input_error(exc)
            raise typer.Exit(code=1)
        project_id = await resolve_project_id(project_id)
        services_in_scope = await _list_services_in_scope(
            client=client,
            project_id=project_id,
            scope=scope,
        )
        replacement_service_id = _resolve_target_service_id_for_upsert(
            target_service_id=_service_id_from_metadata(template_spec),
            requested_service_record_id=None,
            services_in_scope=services_in_scope,
            force=force,
            replace=replace,
        )

        try:
            if replacement_service_id is None:
                service_id = await _create_service_from_template_in_scope(
                    client=client,
                    project_id=project_id,
                    scope=scope,
                    template=template_text,
                    values=template_values,
                )
            else:
                service_id = await _update_service_from_template_in_scope(
                    client=client,
                    project_id=project_id,
                    scope=scope,
                    service_id=replacement_service_id,
                    template=template_text,
                    values=template_values,
                )
        except ClientResponseError as exc:
            if exc.status == 409:
                print(
                    f"[red]Service name already in use: {template_spec.metadata.name}[/red]"
                )
                raise typer.Exit(code=1)
            raise
        else:
            if replacement_service_id is None:
                print(f"[green]Created service:[/] {service_id}")
            else:
                print(f"[green]Updated service:[/] {service_id}")

    finally:
        if client is not None:
            await client.close()


@app.async_command("update-template")
async def service_update_template(
    *,
    project_id: ProjectIdOption,
    id: Optional[str] = None,
    file: Annotated[
        Optional[str],
        typer.Option("--file", "-f", help="File path to a service template"),
    ] = None,
    url: Annotated[
        Optional[str],
        typer.Option("--url", help="URL to a service template"),
    ] = None,
    values: Annotated[
        Optional[str],
        typer.Option("--values-file", help="File path to template values"),
    ] = None,
    value: Annotated[
        Optional[list[str]],
        typer.Option(
            "--value",
            "-v",
            help="Template value override (key=value)",
        ),
    ] = None,
    create: Annotated[
        Optional[bool],
        typer.Option(
            help="create the service if it does not exist",
        ),
    ] = False,
    room: Annotated[Optional[str], typer.Option("--room", help="Room name")] = None,
    global_: Annotated[
        bool,
        typer.Option(
            "--global", help="Update the global service instead of a room service"
        ),
    ] = False,
    force: Annotated[
        bool,
        typer.Option(
            "--force",
            help="Ignore an existing service with the same meshagent.service.id.",
        ),
    ] = False,
    replace: Annotated[
        bool,
        typer.Option(
            "--replace",
            help="Replace an existing service with the same meshagent.service.id.",
        ),
    ] = False,
):
    """Update a service using a ServiceTemplate spec."""
    client: Meshagent | None = None
    try:
        _validate_replace_flags(force=force, replace=replace)
        scope = _resolve_service_command_scope(room=room, global_=global_)
        try:
            template_text = await _load_command_template_text(
                file=file,
                url=url,
                wrong_type_command="meshagent service update",
            )
        except _SpecInputError as exc:
            _print_spec_input_error(exc)
            raise typer.Exit(code=1)

        template_values = _load_template_values(values, value)
        client = await get_client()
        try:
            template_spec = await _render_command_template_input(
                client=client,
                template_text=template_text,
                template_values=template_values,
            )
        except _SpecInputError as exc:
            _print_spec_input_error(exc)
            raise typer.Exit(code=1)
        project_id = await resolve_project_id(project_id)
        services_in_scope = await _list_services_in_scope(
            client=client,
            project_id=project_id,
            scope=scope,
        )
        id = _resolve_target_service_id_for_upsert(
            target_service_id=_service_id_from_metadata(template_spec),
            requested_service_record_id=id,
            services_in_scope=services_in_scope,
            force=force,
            replace=replace,
        )

        try:
            if id is None:
                for s in services_in_scope:
                    if s.metadata.name == template_spec.metadata.name:
                        id = s.id

            if id is None and not create:
                print("[red]pass a service id or specify --create[/red]")
                raise typer.Exit(code=1)

            if id is None:
                id = await _create_service_from_template_in_scope(
                    client=client,
                    project_id=project_id,
                    scope=scope,
                    template=template_text,
                    values=template_values,
                )
            else:
                id = await _update_service_from_template_in_scope(
                    client=client,
                    project_id=project_id,
                    scope=scope,
                    service_id=id,
                    template=template_text,
                    values=template_values,
                )

        except ClientResponseError as exc:
            if exc.status == 409:
                print(
                    f"[red]Service name already in use: {template_spec.metadata.name}[/red]"
                )
                raise typer.Exit(code=1)
            raise
        else:
            print(f"[green]Updated service:[/] {id}")

    finally:
        if client is not None:
            await client.close()


@app.async_command("validate-template")
async def service_validate_template(
    *,
    file: Annotated[
        Optional[str],
        typer.Option("--file", "-f", help="File path to a service template"),
    ] = None,
    url: Annotated[
        Optional[str],
        typer.Option("--url", help="URL to a service template"),
    ] = None,
    values: Annotated[
        Optional[str],
        typer.Option("--values-file", help="File path to template values"),
    ] = None,
    value: Annotated[
        Optional[list[str]],
        typer.Option(
            "--value",
            "-v",
            help="Template value override (key=value)",
        ),
    ] = None,
):
    """Validate a service template from a YAML file."""
    client: Meshagent | None = None
    try:
        try:
            template_text = await _load_command_template_text(
                file=file,
                url=url,
                wrong_type_command="meshagent service validate",
            )
        except _SpecInputError as exc:
            _print_spec_input_error(exc)
            raise typer.Exit(code=1)

        template_values = _load_template_values(values, value)
        client = await get_client()
        try:
            template = await _render_command_template_input(
                client=client,
                template_text=template_text,
                template_values=template_values,
            )
        except _SpecInputError as exc:
            _print_spec_input_error(exc)
            raise typer.Exit(code=1)

        print(f"[green]Service template is valid:[/] {template.metadata.name}")
    finally:
        if client is not None:
            await client.close()


@app.async_command("render-template")
async def service_render_template(
    *,
    file: Annotated[
        Optional[str],
        typer.Option("--file", "-f", help="File path to a service template"),
    ] = None,
    url: Annotated[
        Optional[str],
        typer.Option("--url", help="URL to a service template"),
    ] = None,
    values: Annotated[
        Optional[str],
        typer.Option("--values-file", help="File path to template values"),
    ] = None,
    value: Annotated[
        Optional[list[str]],
        typer.Option(
            "--value",
            "-v",
            help="Template value override (key=value)",
        ),
    ] = None,
):
    """Render a service template with variables and print the rendered YAML."""
    client: Meshagent | None = None
    try:
        try:
            template_text = await _load_command_template_text(
                file=file,
                url=url,
                wrong_type_command="meshagent service spec --format template",
            )
        except _SpecInputError as exc:
            _print_spec_input_error(exc)
            raise typer.Exit(code=1)

        template_values = _load_template_values(values, value)
        client = await get_client()
        try:
            template = await _render_command_template_input(
                client=client,
                template_text=template_text,
                template_values=template_values,
            )
        except _SpecInputError as exc:
            _print_spec_input_error(exc)
            raise typer.Exit(code=1)

        print(_dump_model_yaml(template), end="")
    finally:
        if client is not None:
            await client.close()


@app.async_command(
    "run",
    help="Run a local command and register it as a temporary room service.",
)
async def service_run(
    *,
    project_id: ProjectIdOption,
    command: str,
    port: Annotated[
        int,
        typer.Option(
            "--port",
            "-p",
            help=(
                "a port number to run the agent on (will set MESHAGENT_PORT environment variable when launching the service)"
            ),
        ),
    ] = None,
    room: Annotated[
        Optional[str], typer.Option("--room", help="Room name")
    ] = os.getenv("MESHAGENT_ROOM"),
    key: Annotated[
        str,
        typer.Option("--key", help="an api key to sign the token with"),
    ] = None,
):
    if port is None:
        import socket

        def find_free_port():
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("", 0))  # Bind to a free port provided by the host.
                s.listen(1)
                return s.getsockname()[1]

        port = find_free_port()

    my_client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        room = resolve_room(room)

        if room is None:
            print("[bold red]Room was not set[/bold red]")
            raise typer.Exit(1)

        try:
            print("[bold green]Connecting to room...[/bold green]")

            run_tasks = []

            async def run_service(port: int):
                if command.endswith(".py"):
                    code, output = await _run_process(
                        cmd=shlex.split("python3 " + command),
                        log=True,
                        env={**os.environ, "MESHAGENT_PORT": str(port)},
                    )

                elif command.endswith(".dart"):
                    code, output = await _run_process(
                        cmd=shlex.split("dart run " + command),
                        log=True,
                        env={**os.environ, "MESHAGENT_PORT": str(port)},
                    )

                else:
                    code, output = await _run_process(
                        cmd=shlex.split(command),
                        log=True,
                        env={**os.environ, "MESHAGENT_PORT": str(port)},
                    )

                if code != 0:
                    print(f"[red]{output}[/red]")

            run_tasks.append(asyncio.create_task(run_service(port)))

            async def get_spec(port: int, attempt=0) -> ServiceSpec:
                from meshagent.api.http import new_client_session

                max_attempts = 10

                url = f"http://localhost:{port}{well_known_service_path}"

                async with new_client_session() as session:
                    try:
                        res = await session.get(url=url)
                        res.raise_for_status()

                        spec_json = await res.json()

                        return ServiceSpec.model_validate(spec_json)

                    except Exception:
                        if attempt < max_attempts:
                            backoff = 0.1 * pow(2, attempt)
                            await asyncio.sleep(backoff)
                            return await get_spec(port, attempt + 1)
                        else:
                            print("[red]unable to read service spec[/red]")
                            raise typer.Exit(-1)

            print(f"getting spec {port}", flush=True)
            spec = await get_spec(port)

            sys.stdout.write("\n")

            for p in spec.ports or []:
                print(f"[bold green]Connecting port {p.num}...[/bold green]")

                for endpoint in p.endpoints:
                    print(
                        f"[bold green]Connecting endpoint {endpoint.path}...[/bold green]"
                    )

                    run_tasks.append(
                        asyncio.create_task(
                            _make_call(
                                room=room,
                                project_id=project_id,
                                participant_name=endpoint.meshagent.identity,
                                url=f"http://localhost:{p.num}{endpoint.path}",
                                arguments={},
                                key=key,
                                permissions=endpoint.meshagent.api,
                            )
                        )
                    )

            await asyncio.gather(*run_tasks)

        except ClientResponseError as exc:
            if exc.status == 409:
                print(f"[red]Room already in use: {room}[/red]")
                raise typer.Exit(code=1)
            raise

        except Exception as e:
            print(e)
            raise typer.Exit(code=1)

    finally:
        await my_client.close()


async def _set_service_enabled(
    *,
    project_id: str | None,
    service_id: str,
    room: str | None,
    enabled: bool,
) -> None:
    client = await get_client()
    try:
        resolved_project_id = await resolve_project_id(project_id=project_id)
        scope = _ServiceCommandScope(room_name=room)
        service = await _get_service_for_show(
            client=client,
            project_id=resolved_project_id,
            scope=scope,
            identifier=service_id,
        )
        record_id = _require_service_record_id(service)
        await _update_service_in_scope(
            client=client,
            project_id=resolved_project_id,
            scope=scope,
            service_id=record_id,
            spec=service.model_copy(update={"enabled": enabled}),
        )
        state = "enabled" if enabled else "disabled"
        print(f"[green]Service {record_id} {state}.[/]")
    finally:
        await client.close()


@app.async_command("enable")
async def service_enable(
    *,
    project_id: ProjectIdOption,
    service_id: Annotated[
        str,
        typer.Argument(help="Service UUID or metadata name to enable"),
    ],
    room: Annotated[
        Optional[str], typer.Option("--room", help="Room name")
    ] = os.getenv("MESHAGENT_ROOM"),
):
    """Enable a service so it can start and run."""
    await _set_service_enabled(
        project_id=project_id,
        service_id=service_id,
        room=room,
        enabled=True,
    )


@app.async_command("disable")
async def service_disable(
    *,
    project_id: ProjectIdOption,
    service_id: Annotated[
        str,
        typer.Argument(help="Service UUID or metadata name to disable"),
    ],
    room: Annotated[
        Optional[str], typer.Option("--room", help="Room name")
    ] = os.getenv("MESHAGENT_ROOM"),
):
    """Disable a service, stopping it and preventing future starts."""
    await _set_service_enabled(
        project_id=project_id,
        service_id=service_id,
        room=room,
        enabled=False,
    )


@app.async_command("get")
async def service_get(
    *,
    project_id: ProjectIdOption,
    service_id: Annotated[
        str,
        typer.Argument(help="Service UUID or metadata name to get"),
    ],
    room: Annotated[
        Optional[str], typer.Option("--room", help="Room name")
    ] = os.getenv("MESHAGENT_ROOM"),
):
    """Get a service for the project."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        scope = _ServiceCommandScope(room_name=room)
        service = await _get_service_for_show(
            client=client,
            project_id=project_id,
            scope=scope,
            identifier=service_id,
        )
        print(service.model_dump(mode="json"))
    finally:
        await client.close()


@app.async_command("list")
async def service_list(
    *,
    project_id: ProjectIdOption,
    o: OutputFormatOption = "table",
    room: Annotated[
        Optional[str], typer.Option("--room", help="Room name")
    ] = os.getenv("MESHAGENT_ROOM"),
):
    """List all services for the project."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        services: list[ServiceSpec] = (
            (await client.list_services(project_id=project_id))
            if room is None
            else (
                await client.list_room_services(project_id=project_id, room_name=room)
            )
        )

        if o == "json":
            print({"services": [svc.model_dump(mode="json") for svc in services]})
        else:
            print_json_table(
                [
                    {
                        "id": svc.id,
                        "name": svc.metadata.name,
                        "enabled": svc.enabled,
                        "image": svc.container.image
                        if svc.container is not None
                        else None,
                    }
                    for svc in services
                ],
                "id",
                "name",
                "enabled",
                "image",
            )
    finally:
        await client.close()


@app.async_command("delete")
async def service_delete(
    *,
    project_id: ProjectIdOption,
    service_id: Annotated[str, typer.Argument(help="ID of the service to delete")],
    room: Annotated[
        Optional[str], typer.Option("--room", help="Room name")
    ] = os.getenv("MESHAGENT_ROOM"),
):
    """Delete a service."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        if room is not None:
            await client.delete_room_service(
                project_id=project_id, service_id=service_id, room_name=room
            )
        else:
            await client.delete_service(project_id=project_id, service_id=service_id)
        print(f"[green]Service {service_id} deleted.[/]")
    finally:
        await client.close()


async def _run_process(
    cmd: list[str], cwd=None, env=None, timeout: float | None = None, log: bool = False
) -> tuple[int, str]:
    """
    Spawn a process, stream its output line-by-line as it runs, and return its exit code.
    stdout+stderr are merged to preserve ordering.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=cwd,
        env=env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        preexec_fn=_preexec_fn,
    )

    _spawned.append(proc)

    output = []
    try:
        # Stream lines as they appear
        assert proc.stdout is not None
        while True:
            line = (
                await asyncio.wait_for(proc.stdout.readline(), timeout=timeout)
                if timeout
                else await proc.stdout.readline()
            )
            if not line:
                break
            ln = line.decode(errors="replace").rstrip()
            if log:
                print(ln, flush=True)
            output.append(ln)  # or send to a logger/queue

        return await proc.wait(), "".join(output)
    except asyncio.TimeoutError:
        # Graceful shutdown on timeout
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
        raise


# Linux-only: send SIGTERM to child if parent dies
_PRCTL_AVAILABLE = sys.platform.startswith("linux")
if _PRCTL_AVAILABLE:
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    PR_SET_PDEATHSIG = 1


def _preexec_fn():
    # Make child the leader of a new session/process group
    os.setsid()
    # On Linux, ensure child gets SIGTERM if parent dies unexpectedly
    if _PRCTL_AVAILABLE:
        if libc.prctl(PR_SET_PDEATHSIG, signal.SIGTERM) != 0:
            err = ctypes.get_errno()
            raise OSError(err, "prctl(PR_SET_PDEATHSIG) failed")


_spawned = []


def _cleanup():
    # Kill each child's process group (created by setsid)
    for p in _spawned:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except Exception:
            pass


atexit.register(_cleanup)
