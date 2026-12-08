"""Prepare and apply room deployments from .meshagent/deploy.yaml."""

import asyncio
from dataclasses import dataclass
from pathlib import Path
import re
import subprocess
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from pydantic_yaml import parse_yaml_raw_as
from rich.console import Console
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError
import typer
from typer._click.exceptions import ClickException

from meshagent.api import Meshagent
from meshagent.api.client import ManagedAgent, NotFoundError, Route
from meshagent.api.managed_agents import ManagedAgentSpec
from meshagent.api.specs.service import (
    RouteBackendSpec,
    RouteContentSpec,
    RouteMetadata,
    RoutePathSpec,
    RouteRoomBackendSpec,
    RouteSpec,
    ServiceSpec,
)
from meshagent.cli.file_sync import LocalTree, destination_path, sync_tree
from meshagent.cli.sqlite_migrations import DatabaseMigrations, apply_migrations
from meshagent.cli.async_typer import AsyncTyper, get_command

SITE_ROOT = "meshagent-sites"
SITE_REVISION = "meshagent.deploy.site-revision"
_DOMAIN_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


class _ManifestFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    file: str


class _ManifestDirectory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    directory: str


class _FilesSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str
    destination: str
    delete: bool = False


class _SiteSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source: str
    domain: str
    index: bool = False
    iap: bool = False


class _MigrationSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    database: str
    migrations: str


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal["v1"]
    kind: Literal["Deployment"]
    scripts: dict[str, str] = Field(default_factory=dict)
    sqlite: list[_MigrationSpec] = Field(default_factory=list)
    services: list[_ManifestFile | _ManifestDirectory] = Field(default_factory=list)
    agents: list[_ManifestFile | _ManifestDirectory] = Field(default_factory=list)
    files: list[_FilesSpec] = Field(default_factory=list)
    sites: list[_SiteSpec] = Field(default_factory=list)


@dataclass(frozen=True)
class _FileSync:
    tree: LocalTree
    destination: str
    delete: bool


@dataclass(frozen=True)
class _Site:
    spec: _SiteSpec
    tree: LocalTree

    @property
    def directory(self) -> str:
        return f"{SITE_ROOT}/{self.spec.domain}/"


@dataclass(frozen=True)
class Deployment:
    path: Path
    services: list[ServiceSpec]
    files: list[_FileSync]
    sites: list[_Site]
    migrations: list[DatabaseMigrations]
    agents: list[ManagedAgentSpec]

    def describe(self) -> str:
        lines = [f"Deployment: {self.path}"]
        lines.extend(f"Service: {service.metadata.name}" for service in self.services)
        lines.extend(f"Agent: {agent.name}" for agent in self.agents)
        lines.extend(
            f"Files: {entry.tree.root} -> {entry.destination or '/'}"
            + (" (delete extra files)" if entry.delete else "")
            for entry in self.files
        )
        lines.extend(f"Site: https://{site.spec.domain}" for site in self.sites)
        for database in self.migrations:
            lines.extend(
                f"SQLite migration: {database.database}/{migration.name}"
                for migration in database.migrations
            )
        return "\n".join(lines)


@dataclass(frozen=True)
class DeploymentPlan:
    path: Path
    spec: _Manifest

    def require_resources(self) -> None:
        if not (
            self.spec.services
            or self.spec.files
            or self.spec.sites
            or self.spec.sqlite
            or self.spec.agents
        ):
            raise ValueError("Specify services, agents, files, sites, or sqlite")

    def prepare(self) -> Deployment:
        try:
            return _prepare(self.path, self.spec)
        except (OSError, ValueError) as error:
            raise ValueError(f"{self.path}: {error}") from error

    def describe(self) -> str:
        self.require_resources()
        scripts = self.spec.scripts
        if "predeploy" not in scripts:
            lines = [self.prepare().describe()]
        else:
            lines = [f"Deployment: {self.path}", f"predeploy: {scripts['predeploy']}"]
            for service in self.spec.services:
                if isinstance(service, _ManifestFile):
                    lines.append(f"Service file: {service.file}")
                else:
                    lines.append(f"Service directory: {service.directory}")
            for agent in self.spec.agents:
                if isinstance(agent, _ManifestFile):
                    lines.append(f"Agent file: {agent.file}")
                else:
                    lines.append(f"Agent directory: {agent.directory}")
            for files in self.spec.files:
                lines.append(f"Files: {files.source} -> {files.destination or '/'}")
            for site in self.spec.sites:
                lines.append(f"Site: https://{site.domain} from {site.source}")
            for migration in self.spec.sqlite:
                lines.append(
                    f"SQLite migrations: {migration.database} from {migration.migrations}"
                )
        if "postdeploy" in scripts:
            lines.append(f"postdeploy: {scripts['postdeploy']}")
        return "\n".join(lines)

    def run_script(self, name: str) -> None:
        command = self.spec.scripts.get(name)
        if command is None:
            return
        Console().print(f"{name}: {command}", markup=False)
        try:
            process = subprocess.run(
                command, shell=True, cwd=self.path.parent.parent, check=False
            )
        except OSError as error:
            raise ValueError(f"Could not start {name}: {error}") from error
        if process.returncode:
            raise ValueError(f"{name} exited with status {process.returncode}")


def _local_path(root: Path, value: str) -> Path:
    path = Path(value)
    if not value or path.is_absolute() or "://" in value:
        raise ValueError(f"Expected a project-relative path, got {value!r}")
    return root / path


def _manifest_paths(
    root: Path, entry: _ManifestFile | _ManifestDirectory, resource: str
) -> list[Path]:
    if isinstance(entry, _ManifestFile):
        return [_local_path(root, entry.file)]
    directory = _local_path(root, entry.directory)
    paths = sorted(
        file
        for file in directory.iterdir()
        if file.suffix in {".yaml", ".yml"} and file.is_file()
    )
    if not paths:
        raise ValueError(f"No {resource} YAML files in {directory}")
    return paths


def load_deployment(path: Path) -> DeploymentPlan | None:
    if not path.is_file():
        return None
    try:
        document = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or document.get("kind") != "Deployment":
            return None
        manifest = _Manifest.model_validate(document)
        for name, command in manifest.scripts.items():
            if not name.strip() or any(character in name for character in "\0\r\n"):
                raise ValueError("Script names must contain a name on one line")
            if not command.strip() or "\0" in command:
                raise ValueError(f"scripts.{name} must be a non-empty shell command")
        return DeploymentPlan(path, manifest)
    except (OSError, ValueError, YAMLError) as error:
        raise ValueError(f"{path}: {error}") from error


_scripts_app = AsyncTyper(add_completion=False)


@_scripts_app.command("run", help="Run a script from .meshagent/deploy.yaml.")
def _run_command(
    name: Annotated[
        str | None, typer.Argument(help="Script name. Omit it to list scripts.")
    ] = None,
) -> None:
    cwd = Path.cwd()
    path = next(
        (
            root / ".meshagent/deploy.yaml"
            for root in (cwd, *cwd.parents)
            if (root / ".meshagent/deploy.yaml").is_file()
        ),
        None,
    )
    try:
        plan = load_deployment(path) if path is not None else None
        if plan is None:
            raise ValueError("No Deployment manifest found in this project")
        scripts = plan.spec.scripts
        if name is None:
            console = Console()
            if not scripts:
                console.print("No scripts defined.")
            for script in sorted(scripts):
                console.print(f"{script}: {scripts[script]}", markup=False)
            return
        if name not in scripts:
            raise ValueError(
                f"Unknown script {name!r}. Run meshagent run to list scripts."
            )
        for step in (f"pre{name}", name, f"post{name}"):
            plan.run_script(step)
    except ValueError as error:
        raise ClickException(str(error)) from error


run_command = get_command(_scripts_app)


def _prepare(path: Path, manifest: _Manifest) -> Deployment:
    root = path.parent.parent
    services: list[ServiceSpec] = []
    names: set[str] = set()
    for entry in manifest.services:
        for file in _manifest_paths(root, entry, "service"):
            try:
                service = parse_yaml_raw_as(
                    ServiceSpec, file.read_text(encoding="utf-8")
                )
            except (OSError, ValueError, YAMLError) as error:
                raise ValueError(f"{file}: {error}") from error
            name = service.metadata.name
            if not name.strip() or name in names:
                raise ValueError(f"{file}: empty or duplicate service name {name!r}")
            if service.id is not None:
                raise ValueError(f"{file}: omit the service id when deploying by name")
            names.add(name)
            services.append(service)

    agents: list[ManagedAgentSpec] = []
    agent_names: set[str] = set()
    for entry in manifest.agents:
        for file in _manifest_paths(root, entry, "agent"):
            try:
                document = YAML(typ="safe", pure=True).load(
                    file.read_text(encoding="utf-8")
                )
                if (
                    not isinstance(document, dict)
                    or document.get("kind") != "ManagedAgent"
                ):
                    raise ValueError("Expected a kind: ManagedAgent manifest")
                document.setdefault("thread_isolation", "participant")
                agent = ManagedAgentSpec.model_validate(document)
                if not _DOMAIN_LABEL.fullmatch(agent.name) or len(agent.name) > 63:
                    raise ValueError(f"Invalid managed agent name {agent.name!r}")
                if not agent.allowed_models or any(
                    not model.model.strip() for model in agent.allowed_models
                ):
                    raise ValueError("Specify at least one model with a non-empty name")
                if agent.name in agent_names:
                    raise ValueError(f"Duplicate managed agent name {agent.name!r}")
                if agent.id is not None:
                    raise ValueError("Omit the agent id when deploying by name")
            except (OSError, ValueError, YAMLError) as error:
                raise ValueError(f"{file}: {error}") from error
            agent_names.add(agent.name)
            agents.append(agent)

    files: list[_FileSync] = []
    for file_spec in manifest.files:
        destination = destination_path(file_spec.destination, delete=file_spec.delete)
        tree = LocalTree.read(_local_path(root, file_spec.source))
        if (destination.split("/")[0] == SITE_ROOT) or (
            not destination and SITE_ROOT in tree.entries
        ):
            raise ValueError(
                f"The {SITE_ROOT}/ directory is reserved for deployed sites"
            )
        for previous in files:
            a, b = previous.destination, destination
            if (previous.delete or file_spec.delete) and (
                not a
                or not b
                or a == b
                or a.startswith(b + "/")
                or b.startswith(a + "/")
            ):
                raise ValueError(
                    "File sync destinations overlap with a delete operation"
                )
        files.append(_FileSync(tree, destination, file_spec.delete))

    sites: list[_Site] = []
    domains: set[str] = set()
    for spec in manifest.sites:
        domain = spec.domain
        labels = domain.split(".")
        if (
            len(domain) > 253
            or len(labels) < 2
            or not all(_DOMAIN_LABEL.fullmatch(label) for label in labels)
        ):
            raise ValueError(f"Expected a lowercase site domain, got {domain!r}")
        if domain in domains:
            raise ValueError(f"Duplicate site domain {domain!r}")
        domains.add(domain)
        tree = LocalTree.read(_local_path(root, spec.source))
        if spec.index and tree.entries.get("index.html") is None:
            raise ValueError(f"Site {domain} requires index.html when index is enabled")
        sites.append(_Site(spec, tree))
    migrations: list[DatabaseMigrations] = []
    databases: set[str] = set()
    for spec in manifest.sqlite:
        name = spec.database
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", name):
            raise ValueError(f"Invalid SQLite database name {name!r}")
        if name in databases:
            raise ValueError(f"Duplicate SQLite migration database {name!r}")
        databases.add(name)
        migrations.append(
            DatabaseMigrations.read(name, _local_path(root, spec.migrations))
        )
    return Deployment(path, services, files, sites, migrations, agents)


def _current_content(
    route: Route | None, room: str, site: _Site
) -> RouteContentSpec | None:
    if route is None:
        return None
    paths = route.spec.paths
    if route.room_name == room and len(paths) == 1:
        path = paths[0]
        content = path.targetContent
        if (
            path.path == "/"
            and path.pathType == "prefix"
            and content is not None
            and content.subpath.startswith(site.directory)
            and SITE_REVISION in route.annotations
        ):
            return content
    raise ValueError(f"Route {route.domain} is already in use")


async def apply_deployment(
    client: Meshagent, deployment: Deployment, project: str, room: str, *, wait: bool
) -> None:
    console = Console()
    scope = dict(project_id=project, room_name=room)
    remote_room = client.room(project_id=project, name=room)
    await client.get_room(project_id=project, name=room)
    current_services: dict[str, ServiceSpec] = {}
    for service in deployment.services:
        name = service.metadata.name
        try:
            current = await client.get_room_service_by_name(**scope, service_name=name)
        except NotFoundError:
            continue
        if not current.id or ((current.toolkit is None) != (service.toolkit is None)):
            raise ValueError(f"Conflicting service {name!r}")
        current_services[name] = current

    current_agents: dict[str, ManagedAgent] = {}
    for agent in deployment.agents:
        try:
            current_agents[agent.name] = await client.get_agent(
                **scope, name=agent.name
            )
        except NotFoundError:
            pass

    routes: dict[str, Route | None] = {}
    for site in deployment.sites:
        domain = site.spec.domain
        try:
            current_route = await client.get_route(project_id=project, domain=domain)
        except NotFoundError:
            current_route = None
        _current_content(current_route, room, site)
        routes[domain] = current_route

    for database in deployment.migrations:
        count = await apply_migrations(remote_room.sqlite, database)
        console.print(
            f"SQLite {database.database}: {count} migrations applied", markup=False
        )

    for file_sync in deployment.files:
        result = await sync_tree(
            remote_room.files,
            file_sync.tree,
            file_sync.destination,
            delete=file_sync.delete,
        )
        console.print(f"Files {file_sync.destination or '/'}: {result}", markup=False)

    for service in deployment.services:
        name = service.metadata.name
        current = current_services.get(name)
        if current is None:
            await client.create_room_service(**scope, service=service)
        elif current != service.model_copy(update={"id": current.id}):
            assert current.id is not None
            await client.update_room_service(
                **scope, service_id=current.id, service=service
            )
        console.print(f"Service {name} configured", markup=False)

    for agent in deployment.agents:
        current_agent = current_agents.get(agent.name)
        if current_agent is None:
            current_agent = await client.create_agent(
                **scope, configuration=agent, if_not_exists=True
            )
        configuration = agent.model_copy(update={"id": current_agent.id})
        if current_agent.configuration != configuration:
            await client.update_agent(
                **scope, agent_id=current_agent.id, configuration=configuration
            )
        current_agents[agent.name] = current_agent
        console.print(f"Agent {agent.name} configured", markup=False)

    if wait and deployment.agents:
        awaiting = set(current_agents)
        for _ in range(30):
            for name in sorted(awaiting):
                status = await client.get_room_agent_status(**scope, name=name)
                if status.id != current_agents[name].id or status.deleting:
                    raise ValueError(f"Managed agent {name!r} was replaced or deleted")
                if status.error is not None:
                    raise ValueError(f"Managed agent {name!r}: {status.error}")
                if status.ready:
                    awaiting.remove(name)
            if not awaiting:
                break
            await asyncio.sleep(1)
        else:
            raise ValueError(
                f"Managed agents still reconciling: {', '.join(sorted(awaiting))}"
            )

    pending: list[tuple[Route | None, RouteSpec]] = []
    for site in deployment.sites:
        setting = site.spec
        route = routes[setting.domain]
        content = _current_content(route, room, site)
        revision = site.tree.revision()
        annotations = dict(route.annotations) if route is not None else {}
        if content is not None and annotations.get(SITE_REVISION) == revision:
            subpath = content.subpath
        else:
            subpath = site.directory + uuid4().hex
            await sync_tree(remote_room.files, site.tree, subpath)
        annotations[SITE_REVISION] = revision
        spec = RouteSpec(
            domain=setting.domain,
            metadata=RouteMetadata(name=setting.domain, annotations=annotations),
            backend=RouteBackendSpec(room=RouteRoomBackendSpec(name=room)),
            paths=[
                RoutePathSpec(
                    path="/",
                    targetContent=RouteContentSpec(
                        subpath=subpath, index=setting.index, iap=setting.iap
                    ),
                )
            ],
        )
        pending.append((route, spec))

    for route, spec in pending:
        domain = spec.domain
        if route is None:
            await client.create_route(project_id=project, spec=spec)
        elif route.spec != spec:
            await client.update_route(project_id=project, domain=domain, spec=spec)
        if (
            wait
            and (await client.get_route(project_id=project, domain=domain)).spec != spec
        ):
            raise ValueError(f"Could not verify the route for {domain}")
        console.print(f"Site https://{domain}", markup=False)

    if wait and deployment.services:
        native = {
            service.metadata.name
            for service in deployment.services
            if service.toolkit is not None and service.enabled
        }
        for service in deployment.services:
            await client.get_room_service_by_name(
                **scope, service_name=service.metadata.name
            )
        if native:
            for _ in range(30):
                available = {entry.name for entry in await remote_room.list_toolkits()}
                if native <= available:
                    break
                await asyncio.sleep(1)
            else:
                raise ValueError(
                    f"Toolkits are not yet available: {', '.join(sorted(native - available))}"
                )
            for name in sorted(native):
                console.print(f"Toolkit {name} available", markup=False)
