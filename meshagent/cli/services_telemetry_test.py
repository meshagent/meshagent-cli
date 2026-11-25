import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from meshagent.cli import services


@pytest.mark.parametrize(
    "signal,room", [("logs", "support"), ("traces", None), ("metrics", "support")]
)
def test_service_telemetry_commands_use_service_scope(
    monkeypatch, capsys, signal, room
):
    records = [{"id": "record"}]
    client = SimpleNamespace(
        list_service_telemetry=AsyncMock(return_value=records), close=AsyncMock()
    )
    monkeypatch.setattr(services, "get_client", AsyncMock(return_value=client))
    monkeypatch.setattr(
        services, "resolve_project_id", AsyncMock(return_value="project")
    )
    room_options = ["--room", room] if room else []
    services.app(
        [signal, "service-1", "--project-id", "project", "-o", "json", *room_options]
    )

    assert json.loads(capsys.readouterr().out) == {signal: records}
    client.list_service_telemetry.assert_awaited_once_with(
        project_id="project", service_id="service-1", room_name=room, signal=signal
    )
    client.close.assert_awaited_once()
