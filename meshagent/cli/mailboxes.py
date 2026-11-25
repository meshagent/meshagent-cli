# meshagent/cli/mailboxes.py

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Optional

import typer
from aiohttp import ClientResponseError
from rich import print
from meshagent.api.mailboxes import MailSendRequest

from meshagent.api.client import (
    Mailbox,
    MailboxDeliveryStatus,
    ValidationErrorResponse,
)
from meshagent.cli import async_typer
from meshagent.cli.common_options import ProjectIdOption, OutputFormatOption
from meshagent.cli.helper import (
    get_client,
    print_json_table,
    resolve_project_id,
    resolve_room,
)

import json
import os

app = async_typer.AsyncTyper(help="Manage mailboxes for your project")


async def _list_project_mailboxes(
    client,
    *,
    project_id: str,
    count: int,
    offset: int,
    filter: str | None,
) -> list[Mailbox]:
    if count <= 0:
        return []

    mailboxes: list[Mailbox] = []
    continuation_token: str | None = None
    target_count = offset + count
    while len(mailboxes) < target_count:
        page = await client.list_mailboxes_page(
            project_id=project_id,
            page_size=min(target_count - len(mailboxes), 100),
            continuation_token=continuation_token,
            filter=filter,
        )
        mailboxes.extend(page.mailboxes)
        continuation_token = page.continuation_token
        if continuation_token is None or not page.mailboxes:
            break

    return mailboxes[offset:target_count]


def _validation_error_message(
    exc: ClientResponseError | ValidationErrorResponse,
) -> str:
    message = exc.message if isinstance(exc, ClientResponseError) else str(exc)
    for marker in ("body=", "body: "):
        if marker in message:
            message = message.split(marker, 1)[1]
            break
    if message.startswith("400: "):
        message = message.removeprefix("400: ")
    return message.strip()


def _parse_annotations(annotations: Optional[str]) -> Optional[dict[str, str]]:
    if annotations is None:
        return None
    if annotations.strip() == "":
        return {}
    try:
        return json.loads(annotations)
    except json.JSONDecodeError as exc:
        raise typer.BadParameter("Invalid JSON for --annotations") from exc


@app.async_command("create")
async def mailbox_create(
    *,
    project_id: ProjectIdOption,
    address: Annotated[
        str,
        typer.Option(
            "--address",
            "-a",
            help="Mailbox email address (unique per project)",
        ),
    ],
    room: Annotated[Optional[str], typer.Option("--room", help="Room name")] = None,
    queue: Annotated[
        str | None,
        typer.Option(
            "--queue",
            "-q",
            help="Queue name to deliver inbound messages to",
        ),
    ] = None,
    public: Annotated[
        bool,
        typer.Option(
            "--public",
            help="Allow incoming mail from outside the room",
        ),
    ] = False,
    annotations: Annotated[
        Optional[str],
        typer.Option(
            "--annotations",
            "-n",
            help='annotations in json format {"name":"value"}',
        ),
    ] = None,
):
    """Create a mailbox attached to the project."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        room = resolve_room(room) if queue is not None else room
        if (room is None) != (queue is None):
            raise typer.BadParameter("--room and --queue must be supplied together")
        try:
            parsed_annotations = _parse_annotations(annotations) or {}
            await client.create_mailbox(
                project_id=project_id,
                address=address,
                room=room,
                queue=queue,
                public=public,
                annotations=parsed_annotations,
            )
        except (ClientResponseError, ValidationErrorResponse) as exc:
            # Common patterns: 409 conflict on duplicate address, 400 validation, etc.
            status = exc.status if isinstance(exc, ClientResponseError) else 400
            if status == 409:
                print(f"[red]Mailbox address already in use:[/] {address}")
                raise typer.Exit(code=1)
            if status == 400:
                print(f"[red]{_validation_error_message(exc)}[/]")
                raise typer.Exit(code=1)
            raise
        else:
            print(f"[green]Created mailbox:[/] {address}")
    finally:
        await client.close()


@app.async_command("update")
async def mailbox_update(
    *,
    project_id: ProjectIdOption,
    address: Annotated[
        str,
        typer.Argument(help="Mailbox email address to update"),
    ],
    room: Annotated[
        Optional[str],
        typer.Option(
            "--room",
            "-r",
            help="Room name to route inbound mail into",
        ),
    ] = os.getenv("MESHAGENT_ROOM"),
    queue: Annotated[
        Optional[str],
        typer.Option(
            "--queue",
            "-q",
            help="Queue name to deliver inbound messages to",
        ),
    ] = None,
    public: Annotated[
        bool,
        typer.Option(
            "--public",
            help="Allow incoming mail from outside the room",
        ),
    ] = False,
    annotations: Annotated[
        Optional[str],
        typer.Option(
            "--annotations",
            "-n",
            help='annotations in json format {"name":"value"}',
        ),
    ] = None,
    clear_inbound_route: Annotated[
        bool, typer.Option("--clear-inbound-route", help="Remove inbound routing.")
    ] = False,
):
    """Update a mailbox routing configuration."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        if clear_inbound_route:
            if room is not None or queue is not None or public:
                raise typer.BadParameter(
                    "--clear-inbound-route cannot be combined with --room, --queue, or --public"
                )
            room = None
        else:
            room = room or os.getenv("MESHAGENT_ROOM")
        # Keep parity with other CLIs: allow partial update by reading existing first
        parsed_annotations = _parse_annotations(annotations)

        if room is None or queue is None or parsed_annotations is None:
            try:
                mb = await client.get_mailbox(project_id=project_id, address=address)
            except (ClientResponseError, ValidationErrorResponse) as exc:
                status = exc.status if isinstance(exc, ClientResponseError) else 400
                if status == 404:
                    print(f"[red]Mailbox not found:[/] {address}")
                    raise typer.Exit(code=1)
                if status == 400:
                    print(f"[red]{_validation_error_message(exc)}[/]")
                    raise typer.Exit(code=1)
                raise
            if not clear_inbound_route:
                room = room or mb.room or None
                queue = queue or mb.queue or None
            parsed_annotations = (
                parsed_annotations if parsed_annotations is not None else mb.annotations
            )

        try:
            await client.update_mailbox(
                project_id=project_id,
                address=address,
                room=room,
                queue=queue,
                public=public,
                annotations=parsed_annotations,
            )
        except (ClientResponseError, ValidationErrorResponse) as exc:
            status = exc.status if isinstance(exc, ClientResponseError) else 400
            if status == 404:
                print(f"[red]Mailbox not found:[/] {address}")
                raise typer.Exit(code=1)
            if status == 400:
                print(f"[red]{_validation_error_message(exc)}[/]")
                raise typer.Exit(code=1)
            raise
        else:
            print(f"[green]Updated mailbox:[/] {address}")
    finally:
        await client.close()


@app.async_command("send")
async def mailbox_send(
    *,
    project_id: ProjectIdOption,
    address: Annotated[str, typer.Argument(help="Mailbox to send from")],
    to: Annotated[
        list[str] | None, typer.Option("--to", help="Recipient, repeatable")
    ] = None,
    subject: Annotated[str | None, typer.Option("--subject")] = None,
    text: Annotated[str | None, typer.Option("--text")] = None,
    html: Annotated[str | None, typer.Option("--html")] = None,
    request_file: Annotated[
        Path | None, typer.Option("--request-file", exists=True, dir_okay=False)
    ] = None,
) -> None:
    """Send email from a project mailbox."""
    async with await get_client() as client:
        project = client.mailboxes.for_project(
            project_id=await resolve_project_id(project_id)
        )
        try:
            request = (
                MailSendRequest.model_validate_json(request_file.read_bytes())
                if request_file is not None
                else None
            )
            receipt = await project.mailbox(address).send(
                request, to=to, subject=subject, text=text, html=html
            )
        except ValueError as error:
            raise typer.BadParameter(str(error)) from error
        typer.echo(receipt.model_dump_json())


@app.async_command("get")
async def mailbox_get(
    *,
    project_id: ProjectIdOption,
    address: Annotated[str, typer.Argument(help="Mailbox address to get")],
):
    """Get mailbox details."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        try:
            mb = await client.get_mailbox(project_id=project_id, address=address)
        except ClientResponseError as exc:
            if exc.status == 404:
                print(f"[red]Mailbox not found:[/] {address}")
                raise typer.Exit(code=1)
            raise
        print(mb.model_dump(mode="json"))
    finally:
        await client.close()


@app.async_command("deliveries")
async def mailbox_deliveries(
    *,
    project_id: ProjectIdOption,
    address: Annotated[str, typer.Argument(help="Mailbox address")],
    status: Annotated[
        Optional[MailboxDeliveryStatus],
        typer.Option("--status", help="Filter by current delivery status"),
    ] = None,
    recipient: Annotated[
        Optional[str], typer.Option("--recipient", help="Recipient contains filter")
    ] = None,
    message_id: Annotated[
        Optional[str], typer.Option("--message-id", help="Exact Message-ID filter")
    ] = None,
    count: Annotated[
        int, typer.Option("--count", help="Maximum rows to return", min=1)
    ] = 100,
    offset: Annotated[
        int, typer.Option("--offset", help="Row offset for pagination", min=0)
    ] = 0,
    o: OutputFormatOption = "table",
):
    """List outbound deliveries for a mailbox, newest submission first."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        page = await client.list_mailbox_deliveries(
            project_id=project_id,
            address=address,
            status=status,
            recipient=recipient,
            message_id=message_id,
            count=count,
            offset=offset,
        )
        rows = [delivery.model_dump(mode="json") for delivery in page.deliveries]
        if o == "json":
            print({"deliveries": rows, "total": page.total})
        else:
            print_json_table(
                rows,
                "submitted_at",
                "recipient",
                "status",
                "message_id",
                "id",
            )
    finally:
        await client.close()


@app.async_command("delivery")
async def mailbox_delivery(
    *,
    project_id: ProjectIdOption,
    address: Annotated[str, typer.Argument(help="Mailbox address")],
    delivery_id: Annotated[str, typer.Argument(help="Delivery ID")],
):
    """Get the current status and SMTP details for a delivery."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        delivery = await client.get_mailbox_delivery(
            project_id=project_id,
            address=address,
            delivery_id=delivery_id,
        )
        print(delivery.model_dump(mode="json"))
    finally:
        await client.close()


@app.async_command("delivery-events")
async def mailbox_delivery_events(
    *,
    project_id: ProjectIdOption,
    address: Annotated[str, typer.Argument(help="Mailbox address")],
    delivery_id: Annotated[str, typer.Argument(help="Delivery ID")],
    count: Annotated[
        int, typer.Option("--count", help="Maximum rows to return", min=1)
    ] = 100,
    offset: Annotated[
        int, typer.Option("--offset", help="Row offset for pagination", min=0)
    ] = 0,
    o: OutputFormatOption = "table",
):
    """List a delivery's events in chronological order."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        page = await client.list_mailbox_delivery_events(
            project_id=project_id,
            address=address,
            delivery_id=delivery_id,
            count=count,
            offset=offset,
        )
        rows = [event.model_dump(mode="json") for event in page.events]
        if o == "json":
            print({"events": rows, "total": page.total})
        else:
            print_json_table(
                rows,
                "occurred_at",
                "event_type",
                "smtp_code",
                "description",
                "attempt_no",
            )
    finally:
        await client.close()


@app.async_command("list")
async def mailbox_list(
    *,
    project_id: ProjectIdOption,
    room: Annotated[
        Optional[str], typer.Option("--room", help="Room name")
    ] = os.getenv("MESHAGENT_ROOM"),
    filter: Annotated[
        Optional[str], typer.Option("--filter", help="Lowercase contains filter")
    ] = None,
    count: Annotated[
        int,
        typer.Option("--count", help="Maximum number of mailboxes to return", min=1),
    ] = 100,
    offset: Annotated[
        int, typer.Option("--offset", help="Row offset for pagination", min=0)
    ] = 0,
    o: OutputFormatOption = "table",
):
    """List mailboxes for the project."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        room = resolve_room(room)

        if room is not None:
            mailboxes = await client.list_room_mailboxes(
                project_id=project_id,
                room_name=room,
                count=count,
                offset=offset,
                filter=filter,
            )
        else:
            mailboxes = await _list_project_mailboxes(
                client,
                project_id=project_id,
                count=count,
                offset=offset,
                filter=filter,
            )

        if o == "json":
            # Keep your existing conventions: wrap in an object.
            print({"mailboxes": [mb.model_dump(mode="json") for mb in mailboxes]})
        else:
            print_json_table(
                [
                    {
                        "address": mb.address,
                        "room": mb.room,
                        "queue": mb.queue,
                        "public": mb.public,
                    }
                    for mb in mailboxes
                ],
                "address",
                "room",
                "queue",
            )
    finally:
        await client.close()


@app.async_command("delete")
async def mailbox_delete(
    *,
    project_id: ProjectIdOption,
    address: Annotated[str, typer.Argument(help="Mailbox address to delete")],
):
    """Delete a mailbox."""
    client = await get_client()
    try:
        project_id = await resolve_project_id(project_id)
        try:
            await client.delete_mailbox(project_id=project_id, address=address)
        except ClientResponseError as exc:
            if exc.status == 404:
                print(f"[red]Mailbox not found:[/] {address}")
                raise typer.Exit(code=1)
            raise
        else:
            print(f"[green]Mailbox deleted:[/] {address}")
    finally:
        await client.close()
