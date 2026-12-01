import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from meshagent.api import RoomException, RoomToolkitDescription, RoomToolkitError
from meshagent.api.messaging import JsonContent
from meshagent.api.scheduled_task_runs import (
    ScheduledScriptDiagnostic,
    ScheduledScriptStackFrame,
)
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
    toolkit.invoke.assert_awaited_once_with("echo", {"x": 1}, debug=True)
    room.connect.assert_not_awaited()
    assert client.close.await_count == 2


@pytest.mark.parametrize(
    ("http", "debug"), [(False, True), (True, True), (True, False)]
)
def test_toolkit_invocation_failure_uses_stderr_and_nonzero_exit(
    monkeypatch, capsys, http, debug
):
    diagnostic = (
        ScheduledScriptDiagnostic(
            kind="ValueError",
            stack=[ScheduledScriptStackFrame(line=9, column=4)],
        )
        if http and debug
        else None
    )
    error = (
        RoomToolkitError(
            502, "Tool execution failed", "tool_execution_failed", diagnostic=diagnostic
        )
        if http
        else RoomException("Tool execution failed", code=1000)
    )
    invoke = AsyncMock(side_effect=error)
    rest_room = SimpleNamespace(
        connect=AsyncMock(return_value=SimpleNamespace(jwt="participant-token")),
        toolkit=Mock(return_value=SimpleNamespace(invoke=invoke)),
    )
    client = SimpleNamespace(room=Mock(return_value=rest_room), close=AsyncMock())
    room_client = MagicMock()
    room_client.__aenter__.return_value.agents.invoke_tool = invoke
    monkeypatch.setattr(agent, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(agent, "resolve_project_id", AsyncMock(return_value="project"))
    monkeypatch.setattr(agent, "RoomClient", Mock(return_value=room_client))
    args = [
        "invoke-tool",
        "--project-id",
        "project",
        "--room",
        "support",
        "--toolkit",
        "helpers",
        "--tool",
        "identify",
        "--arguments",
        "{}",
        "--timeout",
        "0",
    ]
    if http:
        args.append("--http")
    if not debug:
        args.append("--no-debug")
    assert agent.app(args) == 1
    stderr = capsys.readouterr().err
    assert "Toolkit helpers.identify failed" in stderr
    assert "Tool execution failed" in stderr
    expected_code = "tool_execution_failed, HTTP 502" if http else "room error 1000"
    assert expected_code in stderr
    if http:
        invoke.assert_awaited_once_with("identify", {}, debug=debug)
        rest_room.connect.assert_not_awaited()
    else:
        assert invoke.await_args.kwargs["debug"] is True
    if http and debug:
        assert "ValueError" in stderr and "line 9, column 4" in stderr
