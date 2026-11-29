import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from meshagent.api import RoomToolkitDescription
from meshagent.api.messaging import JsonContent
from meshagent.cli import agent


def test_toolkit_http_commands_do_not_open_room_protocol(monkeypatch, capsys):
    client = SimpleNamespace(
        connect_room=AsyncMock(return_value=SimpleNamespace(jwt="room-token")),
        list_room_toolkits=AsyncMock(
            return_value=[
                RoomToolkitDescription(name="helpers", description="", tools=[])
            ]
        ),
        invoke_room_toolkit=AsyncMock(return_value=JsonContent(json={"result": None})),
        close=AsyncMock(),
    )
    monkeypatch.setattr(agent, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(agent, "resolve_project_id", AsyncMock(return_value="project"))
    room_options = ["--http", "--project-id", "project", "--room", "support"]
    assert agent.app(["list-toolkits", *room_options]) is None
    assert json.loads(capsys.readouterr().out) == [
        {"name": "helpers", "description": "", "tools": []}
    ]
    client.list_room_toolkits.assert_awaited_once_with(
        project_id="project", room_name="support", participant_token="room-token"
    )

    assert (
        agent.app(
            [
                "invoke-tool",
                *room_options,
                "--toolkit",
                "helpers",
                "--tool",
                "echo",
                "--arguments",
                '{"x": 1}',
            ]
        )
        is None
    )
    assert json.loads(capsys.readouterr().out) == {
        "type": "json",
        "json": {"result": None},
    }
    client.invoke_room_toolkit.assert_awaited_once_with(
        project_id="project",
        room_name="support",
        participant_token="room-token",
        toolkit="helpers",
        tool="echo",
        input={"x": 1},
    )
    assert client.close.await_count == 2
