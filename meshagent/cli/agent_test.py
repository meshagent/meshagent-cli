import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from meshagent.api import RoomToolkitDescription
from meshagent.api.messaging import JsonContent
from meshagent.cli import agent


def test_toolkit_http_commands_do_not_open_room_protocol(monkeypatch, capsys):
    toolkit = SimpleNamespace(
        invoke=AsyncMock(return_value=JsonContent(json={"result": None}))
    )
    room = SimpleNamespace(
        connect=AsyncMock(),
        list_toolkits=AsyncMock(
            return_value=[
                RoomToolkitDescription(name="helpers", description="", tools=[])
            ]
        ),
        toolkit=Mock(return_value=toolkit),
    )
    client = SimpleNamespace(
        room=Mock(return_value=room),
        close=AsyncMock(),
    )
    monkeypatch.setattr(agent, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(agent, "resolve_project_id", AsyncMock(return_value="project"))
    room_options = ["--http", "--project-id", "project", "--room", "support"]
    assert agent.app(["list-toolkits", *room_options]) is None
    assert json.loads(capsys.readouterr().out) == [
        {"name": "helpers", "description": "", "tools": []}
    ]
    client.room.assert_called_once_with(project_id="project", name="support")
    room.list_toolkits.assert_awaited_once_with()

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
    room.toolkit.assert_called_once_with("helpers")
    toolkit.invoke.assert_awaited_once_with("echo", {"x": 1})
    room.connect.assert_not_awaited()
    assert client.close.await_count == 2
