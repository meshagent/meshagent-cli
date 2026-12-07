import asyncio
import sys
import webbrowser
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit
from uuid import UUID

import typer
import yaml
from pydantic import BaseModel, ConfigDict
from pydantic_yaml import parse_yaml_raw_as
from rich import print

from meshagent.api import ApiScope, RoomException
from meshagent.api.client import Meshagent, NotFoundError, ProjectInfo, ProjectsPage
from meshagent.api.llm_router_config import LlmRouterConfig
from meshagent.cli import async_typer
from meshagent.cli.common_options import OutputFormatOption, ProjectIdOption
from meshagent.cli.helper import (
    get_client,
    get_active_project,
    print_json_table,
    resolve_project_id,
    set_active_project,
)

app = async_typer.AsyncTyper(help="Manage or activate your meshagent projects")
billing_app = async_typer.AsyncTyper(help="View project credit and manage billing.")
app.add_typer(billing_app, name="billing")


@dataclass(frozen=True, slots=True)
class ListedProject:
    id: str
    name: str
    is_active: bool


RoomAccessRole = Literal["guest", "viewer", "operator", "developer", "admin"]


class ParticipantTokenRoleDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api: ApiScope


class RoomRoleDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    participant: ParticipantTokenRoleDefinition | None = None
    site_user: bool = False


class RoomRolesSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal["v1"]
    kind: Literal["RoomRoles"]
    roles: dict[RoomAccessRole, RoomRoleDefinition]


def _parse_listed_projects(
    response: ProjectsPage,
    *,
    active_project_id: str | None,
) -> list[ListedProject]:
    selectable_projects: list[ListedProject] = []
    for row in response.projects:
        resolved_project_id = row.id.strip()
        if resolved_project_id == "":
            continue

        resolved_project_name = row.name.strip() or resolved_project_id

        selectable_projects.append(
            ListedProject(
                id=resolved_project_id,
                name=resolved_project_name,
                is_active=resolved_project_id == active_project_id,
            )
        )

    return selectable_projects


async def _list_selectable_projects(
    client: Meshagent,
    *,
    active_project_id: str | None,
) -> list[ListedProject]:
    return _parse_listed_projects(
        await client.list_projects(),
        active_project_id=active_project_id,
    )


async def _create_project_id(
    client: Meshagent,
    *,
    project_name: str,
) -> str:
    created = await client.create_project(project_name)
    resolved_project_id = created.id.strip()
    if resolved_project_id == "":
        raise RuntimeError("Project creation did not return a valid id.")

    return resolved_project_id


def _billing_error_message(error: Exception) -> str:
    if isinstance(error, RoomException):
        if error.status_code == 401:
            return "Run meshagent auth login to access project billing."
        if error.status_code == 403:
            return (
                "You don't have permission to manage billing for this project. "
                "This action requires the Billing Manager role and an authorized session."
            )
    return str(error)


async def _project_billing_url(
    client: Meshagent, project_id: str, *, add_card: bool = False
) -> str:
    # The balance endpoint enforces the same billing permission as checkout.
    await client.get_balance(project_id)
    domain = (await client.get_config()).domains.accounts
    if not domain:
        raise ValueError("This MeshAgent deployment has no configured Accounts URL.")
    accounts = urlsplit(domain if "://" in domain else f"https://{domain}")
    if accounts.scheme not in ("http", "https") or not accounts.hostname:
        raise ValueError("This MeshAgent deployment has an invalid Accounts URL.")

    # MeshAgent Accounts routes use UUIDs encoded with the Flickr Base58 alphabet.
    alphabet = "123456789abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ"
    value = UUID(project_id).int
    digits = []
    while value:
        value, digit = divmod(value, len(alphabet))
        digits.append(alphabet[digit])
    short_id = "".join(reversed(digits)).rjust(22, alphabet[0])
    url = f"{accounts.scheme}://{accounts.netloc}/p/{short_id}/checkout"
    return f"{url}?mode=add-card" if add_card else url


async def _open_billing_url(url: str) -> bool:
    try:
        return await asyncio.to_thread(webbrowser.open, url)
    except (OSError, webbrowser.Error):
        return False


def _project_id_from_payload(project: ProjectInfo) -> str:
    project_id = project.id.strip()
    if project_id == "":
        raise RuntimeError("Project lookup did not return a valid id.")
    return project_id


async def _resolve_project_id_or_key(client: Meshagent, selector: str) -> str:
    try:
        return _project_id_from_payload(await client.get_project(selector))
    except NotFoundError:
        project = await client.get_project_by_key(selector)
        return _project_id_from_payload(project)


def _should_launch_activate_tui(
    *,
    project_id: str | None,
    interactive: bool,
    stdin_is_tty: bool,
    stdout_is_tty: bool,
) -> bool:
    return (project_id is None or interactive) and stdin_is_tty and stdout_is_tty


async def _run_project_activate_tui(
    *,
    selectable_projects: list[ListedProject],
):
    from meshagent.cli.tui.project_activate import (
        ProjectActivateProject,
        run_project_activate_tui,
    )

    return await run_project_activate_tui(
        projects=[
            ProjectActivateProject(
                id=project.id,
                name=project.name,
                is_active=project.is_active,
            )
            for project in selectable_projects
        ]
    )


async def _run_interactive_activate_prompt(
    *,
    client: Meshagent,
    selectable_projects: list[ListedProject],
) -> str | None:
    if len(selectable_projects) == 0:
        if typer.confirm(
            "There are no projects. Would you like to create one?",
            default=True,
        ):
            project_name = typer.prompt("Project name")
            return await _create_project_id(client, project_name=project_name)
        raise typer.Exit(code=0)

    for index, project in enumerate(selectable_projects, start=1):
        active_label = " (active)" if project.is_active else ""
        typer.echo(f"[{index}] {project.name} ({project.id}){active_label}")

    new_project_index = len(selectable_projects) + 1
    typer.echo(f"[{new_project_index}] Create a new project")
    exit_index = new_project_index + 1
    typer.echo(f"[{exit_index}] Exit")

    choice = typer.prompt("Select a project", type=int)
    if choice == exit_index:
        return None
    if choice == new_project_index:
        project_name = typer.prompt("Project name")
        return await _create_project_id(client, project_name=project_name)
    if 1 <= choice <= len(selectable_projects):
        return selectable_projects[choice - 1].id

    print("[red]Invalid selection[/red]")
    raise typer.Exit(code=1)


@app.async_command("create", help="Create a new MeshAgent project.")
async def create(
    name: str,
    offer_code: Annotated[
        str | None, typer.Option("--offer-code", help="Redeem a code during creation.")
    ] = None,
):
    client = await get_client()
    try:
        result = await client.create_project(
            name, offer_code=offer_code.strip() if offer_code is not None else None
        )
        print(f"[green]Project created:[/] {result.id}")
    except RoomException as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(code=1) from error
    finally:
        await client.close()


@billing_app.async_command(
    "balance", help="Show the project's available credit in USD."
)
async def balance(project_id: ProjectIdOption) -> None:
    resolved_project_id = await resolve_project_id(project_id)
    client = await get_client()
    try:
        result = await client.get_balance(resolved_project_id)
    except RoomException as error:
        typer.echo(_billing_error_message(error), err=True)
        raise typer.Exit(code=1) from error
    finally:
        await client.close()
    typer.echo(f"USD {result.balance / 100:.2f}")


@billing_app.async_command("redeem", help="Redeem an offer code for project credit.")
async def redeem(
    project_id: ProjectIdOption,
    code: Annotated[
        str | None, typer.Argument(help="Offer code. Omit it for a hidden prompt.")
    ] = None,
) -> None:
    resolved_project_id = await resolve_project_id(project_id)
    if code is None:
        code = typer.prompt("Offer code", hide_input=True)
    client = await get_client()
    try:
        await client.redeem_signup_offer(resolved_project_id, code.strip())
    except RoomException as error:
        typer.echo(_billing_error_message(error), err=True)
        raise typer.Exit(code=1) from error
    finally:
        await client.close()
    typer.echo("Offer redeemed. Credits were added to the project.")


@billing_app.async_command("open", help="Print and open the project's checkout URL.")
async def open_billing(
    project_id: ProjectIdOption,
    print_only: Annotated[
        bool,
        typer.Option("--print-only", help="Print the URL without launching a browser."),
    ] = False,
    add_card: Annotated[
        bool, typer.Option("--add-card", help="Link to adding a payment method.")
    ] = False,
) -> None:
    resolved_project_id = await resolve_project_id(project_id)
    client = await get_client()
    try:
        url = await _project_billing_url(client, resolved_project_id, add_card=add_card)
    except (RoomException, ValueError) as error:
        typer.echo(_billing_error_message(error), err=True)
        raise typer.Exit(code=1) from error
    finally:
        await client.close()
    typer.echo(url)
    if not print_only and not await _open_billing_url(url):
        typer.echo("Unable to open a browser. Open the URL above manually.", err=True)


@app.async_command("list", help="List projects and mark the currently active one.")
async def list(
    o: OutputFormatOption = "table",
):
    client = await get_client()
    projects = await client.list_projects()
    active_project = await get_active_project()
    output = [
        project.model_dump(mode="json", exclude_none=True)
        for project in projects.projects
    ]
    for project in output:
        if project["id"] == active_project:
            project["name"] = "*" + str(project["name"])

    if o == "json":
        print({"projects": output})
    else:
        print_json_table(output, "id", "name", "project_key")
    await client.close()


@app.async_command("get", help="Get a MeshAgent project.")
async def get(
    project: Annotated[str, typer.Argument(help="Project id or key to get")],
    o: OutputFormatOption = "table",
):
    client = await get_client()
    try:
        project_id = await _resolve_project_id_or_key(client, project)
        project_info = await client.get_project(project_id)
        if o == "json":
            print(project_info.model_dump(mode="json", exclude_none=True))
        else:
            print_json_table(
                [project_info.model_dump(mode="json", exclude_none=True)],
                "id",
                "name",
                "project_key",
            )
    finally:
        await client.close()


@app.async_command(
    "set-room-roles",
    help="Set authoritative project room-role mappings from a YAML spec.",
)
async def set_room_roles(
    file: Annotated[Path, typer.Argument(help="RoomRoles YAML spec")],
    project_id: ProjectIdOption,
):
    try:
        spec = parse_yaml_raw_as(RoomRolesSpec, file.read_text())
    except (OSError, ValueError) as error:
        print(f"[red]Invalid room role spec: {error}[/red]")
        raise typer.Exit(code=1) from error

    client = await get_client()
    try:
        resolved_project_id = await resolve_project_id(project_id)
        await client.set_project_settings_document(
            resolved_project_id,
            "room_roles",
            {"roles": spec.model_dump(mode="json", exclude_none=True)["roles"]},
        )
        print(f"[green]Room role override updated:[/] {resolved_project_id}")
    finally:
        await client.close()


@app.async_command(
    "reset-room-roles",
    help="Remove the project room-role override and restore built-in defaults.",
)
async def reset_room_roles(project_id: ProjectIdOption):
    client = await get_client()
    try:
        resolved_project_id = await resolve_project_id(project_id)
        await client.delete_project_settings_document(
            resolved_project_id,
            "room_roles",
        )
        print(f"[green]Room role defaults restored:[/] {resolved_project_id}")
    finally:
        await client.close()


@app.async_command(
    "get-llm-router-config",
    help=(
        "Get the complete LLM router configuration as YAML. The document "
        "contains allowedModels, apps, and rules."
    ),
)
async def get_llm_router_config(
    project_id: ProjectIdOption,
    output: Annotated[
        Path | None,
        typer.Option(
            "--output", "-o", help="Write YAML to this file instead of stdout."
        ),
    ] = None,
):
    client = await get_client()
    try:
        resolved_project_id = await resolve_project_id(project_id)
        document = await client.get_project_settings_document(
            resolved_project_id, "router"
        )
        try:
            config = LlmRouterConfig.model_validate(document or {})
        except ValueError as error:
            print(f"[red]The stored LLM router configuration is invalid: {error}[/red]")
            raise typer.Exit(code=1) from error
        serialized = yaml.safe_dump(
            config.to_document(),
            sort_keys=False,
            allow_unicode=True,
        )
        if output is None:
            typer.echo(serialized, nl=False)
        else:
            try:
                output.write_text(serialized)
            except OSError as error:
                print(f"[red]Unable to write LLM router configuration: {error}[/red]")
                raise typer.Exit(code=1) from error
    finally:
        await client.close()


@app.async_command(
    "set-llm-router-config",
    help=(
        "Validate and replace allowedModels, apps, and rules from YAML. "
        "Providers: openai, anthropic, grok. APIs: completions, "
        "chat_completions, responses, messages, realtime. Transports: http, "
        "websocket. App modes: allowed, blocked. Ensure tools: web_search, "
        "static, advice; other tool types are filter-only. Search context: "
        "low, medium, high. Advice strategy: parallel."
    ),
)
async def set_llm_router_config(
    file: Annotated[Path, typer.Argument(help="LLM router configuration YAML")],
    project_id: ProjectIdOption,
):
    try:
        config = parse_yaml_raw_as(LlmRouterConfig, file.read_text())
    except (OSError, ValueError) as error:
        print(f"[red]Invalid LLM router configuration: {error}[/red]")
        raise typer.Exit(code=1) from error

    client = await get_client()
    try:
        resolved_project_id = await resolve_project_id(project_id)
        await client.set_project_settings_document(
            resolved_project_id,
            "router",
            config.to_document(),
        )
        print(f"[green]LLM router configuration updated:[/] {resolved_project_id}")
    finally:
        await client.close()


@app.async_command(
    "activate", help="Set the active project for subsequent CLI commands."
)
async def activate(
    project_id: Annotated[
        str | None,
        typer.Argument(
            help=(
                "Project id or key. If omitted, an interactive picker is shown in a TTY."
            ),
        ),
    ] = None,
    interactive: bool = typer.Option(
        False,
        "-i",
        "--interactive",
        help="Interactively select or create a project. Uses the TUI in a TTY.",
    ),
    return_project_id: Annotated[
        bool,
        typer.Option(
            "--return-project-id",
            hidden=True,
            help="Return the active project id for internal callers.",
        ),
    ] = False,
):
    client = await get_client()
    try:
        selected_project_id = project_id

        if _should_launch_activate_tui(
            project_id=project_id,
            interactive=interactive,
            stdin_is_tty=sys.stdin.isatty(),
            stdout_is_tty=sys.stdout.isatty(),
        ):
            selectable_projects = await _list_selectable_projects(
                client,
                active_project_id=await get_active_project(),
            )
            result = await _run_project_activate_tui(
                selectable_projects=selectable_projects,
            )
            if result.status != "completed":
                if result.message is not None:
                    print(result.message)
                return None

            if result.new_project_name is not None:
                selected_project_id = await _create_project_id(
                    client,
                    project_name=result.new_project_name,
                )
            elif result.selected_project_id is not None:
                selected_project_id = result.selected_project_id
        elif interactive:
            selectable_projects = await _list_selectable_projects(
                client,
                active_project_id=await get_active_project(),
            )
            selected_project_id = await _run_interactive_activate_prompt(
                client=client,
                selectable_projects=selectable_projects,
            )

        if selected_project_id is None:
            print("[red]project_id required[/red]")
            raise typer.Exit(code=1)

        try:
            resolved_project_id = await _resolve_project_id_or_key(
                client, selected_project_id
            )
        except NotFoundError:
            print(f"[red]Invalid project id or key: {selected_project_id}[/red]")
            raise typer.Exit(code=1)

        await set_active_project(project_id=resolved_project_id)
        if return_project_id:
            return resolved_project_id
        print(resolved_project_id)
        return None
    finally:
        await client.close()
