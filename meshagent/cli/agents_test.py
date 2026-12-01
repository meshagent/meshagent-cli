import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import typer

from meshagent.agents.chat_client import BaseChatClient, ChatThreadSession
from meshagent.agents.messages import (
    AGENT_EVENT_THREAD_STARTED,
    AGENT_MESSAGE_THREAD_START,
    AgentMessage,
    AgentTextContent,
    StartThread,
)
from meshagent.api.client import AgentsPage, ManagedAgent, Whoami
from meshagent.api.managed_agents import (
    AllowedOpenAIModel,
    ManagedAgentMetadata,
    ManagedAgentSpec,
)
from meshagent.cli import agents


class _FakeAgentClient:
    def __init__(self) -> None:
        self.closed = False
        self.create_agent_calls: list[dict[str, object]] = []
        self.update_agent_calls: list[dict[str, object]] = []
        self.list_agents_calls: list[dict[str, object]] = []
        self.list_agents_page_results: list[AgentsPage] = []
        self.get_agent_calls: list[dict[str, object]] = []
        self.list_agents_result: list[ManagedAgent] = []
        self.get_agent_result: ManagedAgent | None = None

    async def create_agent(
        self,
        *,
        project_id: str,
        configuration: ManagedAgentSpec,
        if_not_exists: bool = False,
    ) -> ManagedAgent:
        self.create_agent_calls.append(
            {
                "project_id": project_id,
                "configuration": configuration,
                "if_not_exists": if_not_exists,
            }
        )
        return _sample_agent(configuration=configuration)

    async def update_agent(
        self,
        *,
        project_id: str,
        agent_id: str,
        configuration: ManagedAgentSpec,
    ) -> None:
        self.update_agent_calls.append(
            {
                "project_id": project_id,
                "agent_id": agent_id,
                "configuration": configuration,
            }
        )

    async def list_agents_page(
        self,
        *,
        project_id: str,
        page_size: int,
        continuation_token: str | None = None,
        filter: str | None = None,
        view: str | None = None,
    ) -> AgentsPage:
        self.list_agents_calls.append(
            {
                "project_id": project_id,
                "page_size": page_size,
                "continuation_token": continuation_token,
                "filter": filter,
                "view": view,
            }
        )
        if self.list_agents_page_results:
            return self.list_agents_page_results.pop(0)
        return AgentsPage(agents=self.list_agents_result, continuation_token=None)

    async def get_agent(self, *, project_id: str, name: str) -> ManagedAgent:
        self.get_agent_calls.append({"project_id": project_id, "name": name})
        if self.get_agent_result is None:
            raise AssertionError("get_agent_result was not configured")
        return self.get_agent_result

    async def close(self) -> None:
        self.closed = True


class _FakeWebSocketChatClient(BaseChatClient):
    def __init__(self) -> None:
        super().__init__()
        self.started = True
        self.sent: list[AgentMessage] = []

    async def _start_transport(self) -> None:
        self.started = True

    async def _stop_transport(self) -> None:
        self.started = False

    async def _send_agent_message(self, payload: AgentMessage) -> None:
        if not self.started:
            raise AssertionError("chat client was stopped before send")
        self.sent.append(payload)
        if isinstance(payload, StartThread):
            self._handle_agent_payload(
                {
                    "type": AGENT_EVENT_THREAD_STARTED,
                    "thread_id": "thread-1",
                    "source_message_id": payload.message_id,
                }
            )


def _sample_configuration(
    *, agent_id: str | None = "agent-1", name: str = "planner"
) -> ManagedAgentSpec:
    return ManagedAgentSpec(
        id=agent_id,
        metadata=ManagedAgentMetadata(name=name),
        allowed_models=[AllowedOpenAIModel(model="gpt-4.1")],
    )


def _sample_agent(
    *,
    configuration: ManagedAgentSpec | None = None,
    agent_id: str = "agent-1",
    name: str = "planner",
) -> ManagedAgent:
    configuration = configuration or _sample_configuration(agent_id=agent_id, name=name)
    return ManagedAgent(
        id=configuration.id or "agent-1",
        name=configuration.name,
        configuration=configuration,
    )


def _configuration_json(configuration: ManagedAgentSpec | None = None) -> str:
    return json.dumps(
        (configuration or _sample_configuration()).model_dump(mode="json")
    )


def _patch_agent_command(
    monkeypatch: pytest.MonkeyPatch,
    *,
    client: _FakeAgentClient,
) -> None:
    async def fake_get_client() -> _FakeAgentClient:
        return client

    async def fake_resolve_project_id(*, project_id: str | None) -> str:
        assert project_id == "project-1"
        return "resolved-project"

    monkeypatch.setattr(agents, "get_client", fake_get_client)
    monkeypatch.setattr(agents, "resolve_project_id", fake_resolve_project_id)


@pytest.mark.asyncio
async def test_agent_create_command_uses_configuration_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeAgentClient()
    _patch_agent_command(monkeypatch, client=client)
    monkeypatch.setattr(agents, "print", lambda *args, **kwargs: None)

    await agents.agent_create_command(
        project_id="project-1",
        configuration=_configuration_json(),
        if_not_exists=True,
    )

    assert client.create_agent_calls == [
        {
            "project_id": "resolved-project",
            "configuration": _sample_configuration(),
            "if_not_exists": True,
        }
    ]
    assert client.closed is True


@pytest.mark.asyncio
async def test_agent_create_command_can_override_thread_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeAgentClient()
    _patch_agent_command(monkeypatch, client=client)
    monkeypatch.setattr(agents, "print", lambda *args, **kwargs: None)

    await agents.agent_create_command(
        project_id="project-1",
        configuration=_configuration_json(),
        thread_isolation="participant",
        if_not_exists=False,
    )

    configuration = client.create_agent_calls[0]["configuration"]
    assert isinstance(configuration, ManagedAgentSpec)
    assert configuration.thread_isolation == "participant"
    assert client.closed is True


@pytest.mark.asyncio
async def test_agent_create_reports_missing_models(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = _FakeAgentClient()
    _patch_agent_command(monkeypatch, client=client)

    with pytest.raises(typer.Exit) as failure:
        await agents.agent_create_command(
            project_id="project-1",
            configuration='{"metadata":{"name":"planner"}}',
        )

    assert failure.value.exit_code == 1
    assert capsys.readouterr().out.strip() == "allowed_models: Field required"
    assert client.create_agent_calls == []
    assert client.closed


@pytest.mark.asyncio
async def test_agent_update_command_uses_configuration_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeAgentClient()
    client.get_agent_result = _sample_agent()
    _patch_agent_command(monkeypatch, client=client)
    monkeypatch.setattr(agents, "print", lambda *args, **kwargs: None)

    await agents.agent_update_command(
        project_id="project-1",
        name="planner",
        configuration=_configuration_json(),
    )

    assert client.get_agent_calls == [
        {"project_id": "resolved-project", "name": "planner"}
    ]
    assert client.update_agent_calls == [
        {
            "project_id": "resolved-project",
            "agent_id": "agent-1",
            "configuration": _sample_configuration(),
        }
    ]
    assert client.closed is True


@pytest.mark.asyncio
async def test_agent_update_command_can_override_thread_isolation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeAgentClient()
    client.get_agent_result = _sample_agent()
    _patch_agent_command(monkeypatch, client=client)
    monkeypatch.setattr(agents, "print", lambda *args, **kwargs: None)

    await agents.agent_update_command(
        project_id="project-1",
        name="planner",
        configuration=_configuration_json(),
        thread_isolation="participant",
    )

    configuration = client.update_agent_calls[0]["configuration"]
    assert isinstance(configuration, ManagedAgentSpec)
    assert configuration.thread_isolation == "participant"
    assert client.closed is True


@pytest.mark.asyncio
async def test_agent_list_command_outputs_current_agent_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeAgentClient()
    client.list_agents_result = [_sample_agent()]
    printed: list[tuple[list[dict[str, object]], tuple[str, ...]]] = []
    _patch_agent_command(monkeypatch, client=client)

    def fake_print_json_table(records: list[dict[str, object]], *cols: str) -> None:
        printed.append((records, cols))

    monkeypatch.setattr(agents, "print_json_table", fake_print_json_table)

    await agents.agent_list_command(project_id="project-1")

    assert client.list_agents_calls == [
        {
            "project_id": "resolved-project",
            "page_size": 100,
            "continuation_token": None,
            "filter": None,
            "view": "my",
        }
    ]
    assert printed == [
        (
            [
                {
                    "id": "agent-1",
                    "name": "planner",
                    "configuration": _sample_configuration().model_dump(mode="json"),
                }
            ],
            ("id", "name"),
        )
    ]
    assert client.closed is True


@pytest.mark.asyncio
async def test_agent_list_command_fetches_all_before_name_sort_and_offset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeAgentClient()
    client.list_agents_page_results = [
        AgentsPage(
            agents=[
                _sample_agent(agent_id=f"agent-{index}", name=f"agent-{index:03}")
                for index in range(60, 160)
            ],
            continuation_token="cursor-1",
        ),
        AgentsPage(
            agents=[
                _sample_agent(agent_id=f"agent-{index}", name=f"agent-{index:03}")
                for index in range(60)
            ],
            continuation_token=None,
        ),
    ]
    printed: list[str] = []
    _patch_agent_command(monkeypatch, client=client)
    monkeypatch.setattr(agents, "print", lambda value: printed.append(value))

    await agents.agent_list_command(
        project_id="project-1",
        count=150,
        offset=10,
        filter="planner",
        o="json",
    )

    assert client.list_agents_calls == [
        {
            "project_id": "resolved-project",
            "page_size": 100,
            "continuation_token": None,
            "filter": "planner",
            "view": "my",
        },
        {
            "project_id": "resolved-project",
            "page_size": 100,
            "continuation_token": "cursor-1",
            "filter": "planner",
            "view": "my",
        },
    ]
    output = json.loads(printed[0])
    assert len(output) == 150
    assert output[0]["name"] == "agent-010"
    assert output[-1]["name"] == "agent-159"
    assert client.closed is True


@pytest.mark.asyncio
async def test_agent_list_rejects_unsupported_order() -> None:
    with pytest.raises(typer.BadParameter, match='Only "agent_name" is supported'):
        await agents.agent_list_command(
            project_id="project-1",
            order_by="created_at",
        )


@pytest.mark.asyncio
async def test_agent_use_session_starts_thread_without_stopping_websocket_client() -> (
    None
):
    client = _FakeWebSocketChatClient()
    pending_session = ChatThreadSession(
        client=client,
        thread_path=None,
        local_participant_name="you",
        close_client_on_close=True,
    )
    session = agents._AgentUseSession(chat_client=pending_session)

    started_session = await session._start_thread(
        StartThread(
            type=AGENT_MESSAGE_THREAD_START,
            content=[AgentTextContent(type="text", text="hello")],
        )
    )

    assert client.started is True
    assert started_session.thread_path == "thread-1"
    assert [message.type for message in client.sent] == [AGENT_MESSAGE_THREAD_START]


@pytest.mark.asyncio
async def test_agent_use_command_runs_tui_with_resolved_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = _FakeAgentClient()
    calls: list[dict[str, object]] = []

    async def fake_run_agent_use_tui(**kwargs: object) -> None:
        calls.append(kwargs)

    _patch_agent_command(monkeypatch, client=client)
    monkeypatch.setattr(agents, "_run_agent_use_tui", fake_run_agent_use_tui)

    await agents.agent_use_command(
        "planner",
        project_id="project-1",
        thread_path=".threads/planner/main.thread",
        message="hello",
        load=True,
        since_turn="turn-1",
        o="json",
    )

    assert calls == [
        {
            "account_client": client,
            "project_id": "resolved-project",
            "agent_name": "planner",
            "thread_path": ".threads/planner/main.thread",
            "message": "hello",
            "load": True,
            "since_turn": "turn-1",
            "output": "json",
        }
    ]
    assert client.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("signed_in", [False, True])
async def test_python_tool_test_runs_embedded_source_with_caller_context(
    monkeypatch, tmp_path, capsys, signed_in
):
    definition = {
        "type": "python",
        "name": "lookup",
        "input_schema": {
            "type": "object",
            "properties": {"id": {"type": "string"}},
            "required": ["id"],
            "additionalProperties": False,
        },
        "source": (
            "async def lookup(args):\n"
            "    caller = context.caller\n"
            "    principal = None if caller is None else "
            "[caller.id, caller.type, caller.name, caller.participant_id]\n"
            "    return {'input': args, 'caller': principal, "
            "'delegated': context.on_behalf_of is not None}"
        ),
    }
    spec = tmp_path / "agent.yaml"
    spec.write_text(
        json.dumps(
            {"metadata": {"name": "test"}, "allowed_models": [], "tools": [definition]}
        )
    )

    client = SimpleNamespace(
        token="current-token" if signed_in else None,
        whoami=AsyncMock(
            return_value=Whoami(id="user-1", type="user", email="person@example.test")
        ),
        close=AsyncMock(),
    )
    monkeypatch.setattr(agents, "get_client", AsyncMock(return_value=client))
    await agents.test_python_tool(
        spec=spec, tool="lookup", input_json='{"id":"abc"}', project_id=None
    )
    assert json.loads(capsys.readouterr().out)["result"] == {
        "input": {"id": "abc"},
        "caller": ["user-1", "user", "person@example.test", None]
        if signed_in
        else None,
        "delegated": False,
    }
    assert client.whoami.await_count == int(signed_in)
    client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_python_tool_test_supplies_proxy_for_secret_headers(
    monkeypatch, tmp_path
):
    spec = tmp_path / "agent.yaml"
    spec.write_text(
        json.dumps(
            {
                "metadata": {"name": "test"},
                "allowed_models": [],
                "tools": [
                    {
                        "type": "python",
                        "name": "lookup",
                        "input_schema": {
                            "type": "object",
                            "properties": {},
                            "required": [],
                            "additionalProperties": False,
                        },
                        "source": "async def lookup(args): return args",
                    }
                ],
                "connections": {
                    "crm": {
                        "base_url": "https://api.example.com",
                        "headers": [{"name": "X-API-Key", "secret": {"id": "api-key"}}],
                    }
                },
            }
        )
    )

    class Client:
        base_url = "https://api.meshagent.test"
        token = "runtime-token"

        async def whoami(self):
            return Whoami(
                id="account-1", type="service_account", email="service@example.test"
            )

        async def close(self):
            pass

    async def run_embedded_tool(
        tool, connections, arguments, environment, proxy, allow_private_http, *, caller
    ):
        assert proxy == {
            "base_url": Client.base_url,
            "token": Client.token,
        }
        assert connections["crm"].headers[0].secret.id == "api-key"
        assert caller.id == "account-1"
        return {"result": {}, "logs": "", "requests": []}

    async def get_client():
        return Client()

    monkeypatch.setattr(agents, "get_client", get_client)
    monkeypatch.setattr(agents, "run_embedded_tool", run_embedded_tool)
    await agents.test_python_tool(
        spec=spec, tool="lookup", input_json="{}", project_id=None
    )


@pytest.mark.asyncio
async def test_python_tool_test_resolves_secret_environment_with_current_identity(
    monkeypatch, tmp_path
):
    spec = tmp_path / "agent.yaml"
    spec.write_text(
        json.dumps(
            {
                "metadata": {"name": "test"},
                "allowed_models": [],
                "run_as": {
                    "email": "agent@service.project.example.test",
                    "scopes": ["secrets:read"],
                },
                "environment": [{"name": "API_KEY", "secret": {"id": "secret-1"}}],
                "tools": [
                    {
                        "name": "lookup",
                        "source": "async def lookup(args): return args",
                        "input_schema": {
                            "type": "object",
                            "properties": {},
                            "required": [],
                            "additionalProperties": False,
                        },
                    }
                ],
            }
        )
    )

    class Client:
        token = "current-token"

        async def whoami(self):
            return Whoami(id="user-1", type="user", email="person@example.test")

        async def get_service_account_secret(self, **kwargs):
            assert kwargs == {
                "project_id": "project-1",
                "service_account_id": "self",
                "secret_id": "secret-1",
                "include_value": True,
            }
            return SimpleNamespace(value_base64="Y29uZmlndXJlZC1zZWNyZXQ=")

        async def close(self):
            pass

    async def run_embedded_tool(
        tool, connections, arguments, environment, proxy, allow_private_http, *, caller
    ):
        assert environment == {"API_KEY": "configured-secret"}
        assert caller.type == "user"
        return {"result": {}, "logs": "", "requests": []}

    async def get_client():
        return Client()

    async def resolve_project_id(*, project_id):
        return project_id

    monkeypatch.setattr(agents, "get_client", get_client)
    monkeypatch.setattr(agents, "resolve_project_id", resolve_project_id)
    monkeypatch.setattr(agents, "run_embedded_tool", run_embedded_tool)
    await agents.test_python_tool(
        spec=spec, tool="lookup", input_json="{}", project_id="project-1"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("debug", "kind", "input_json", "code", "status"),
    [
        (True, "ValueError", "{}", "tool_execution_failed", 502),
        (False, "ValueError", "{}", "tool_execution_failed", 502),
        (True, "PermissionError", "{}", "permission_denied", 403),
        (False, "ValueError", '{"unexpected":true}', "invalid_request", 400),
    ],
)
async def test_python_tool_test_reports_runner_failure(
    monkeypatch, tmp_path, debug, kind, input_json, code, status
):
    from meshagent.api import RoomToolkitError

    monkeypatch.setattr(
        agents,
        "get_client",
        AsyncMock(return_value=SimpleNamespace(token=None, close=AsyncMock())),
    )
    spec = tmp_path / "agent.yaml"
    spec.write_text(
        json.dumps(
            {
                "metadata": {"name": "test"},
                "allowed_models": [],
                "tools": [
                    {
                        "name": "lookup",
                        "input_schema": {
                            "type": "object",
                            "properties": {},
                            "required": [],
                            "additionalProperties": False,
                        },
                        "source": f"async def lookup(args):\n    raise {kind}('private fixture detail')",
                    }
                ],
            }
        )
    )
    with pytest.raises(RoomToolkitError) as failed:
        await agents.test_python_tool(
            spec=spec,
            tool="lookup",
            input_json=input_json,
            project_id=None,
            debug=debug,
        )
    error = failed.value
    assert error.error_code == code and error.status_code == status
    assert str(error).startswith(f"Tool lookup failed ({code})")
    assert "private fixture detail" not in str(error)
    if status == 400:
        assert "additionalProperties" in str(error)
        assert error.content is not None
        assert "additionalProperties" in error.content.text
    if debug and status != 400:
        assert error.diagnostic is not None and error.diagnostic.kind == kind
        assert error.diagnostic.stack[-1].line == 2
        assert "tool source, line 2, column" in str(error)
    else:
        assert error.diagnostic is None
        assert kind not in str(error)
