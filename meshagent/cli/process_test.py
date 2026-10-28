import asyncio
import ast
import inspect
from pathlib import Path
from typing import Literal
from datetime import datetime, timedelta, timezone

import typer
from typer import _click as click
from typer.core import TyperCommand, TyperOption
import aiohttp
import pytest
import yaml

from meshagent.agents.context import AgentSessionContext
from meshagent.agents.messages import (
    AGENT_EVENT_THREAD_LOADED,
    AGENT_EVENT_THREAD_STARTED,
    AGENT_EVENT_THREAD_STATUS,
    AGENT_EVENT_TEXT_CONTENT_DELTA,
    AGENT_EVENT_TURN_ENDED,
    AGENT_EVENT_TURN_START_ACCEPTED,
    AGENT_EVENT_TURN_STARTED,
    AGENT_MESSAGE_THREAD_CLOSE,
    AGENT_MESSAGE_THREAD_DELETE,
    AGENT_MESSAGE_THREAD_OPEN,
    AGENT_MESSAGE_THREAD_RENAME,
    AGENT_MESSAGE_THREAD_START,
    AGENT_MESSAGE_TURN_START,
    AGENT_MESSAGE_TURN_STEER,
    AgentModelChanged,
    AgentModelInfo,
    AgentMessage,
    LLMAuthorization,
    AgentProviderInfo,
    AgentTextContent,
    AgentTextContentDelta,
    AgentThreadStatus,
    CloseThread,
    DeleteThread,
    ListThreads,
    OpenThread,
    ModelsResponse,
    RenameThread,
    StartThread,
    ThreadLoaded,
    TurnEnded,
    TurnStart,
    TurnStartAccepted,
    TurnStarted,
    TurnSteer,
)
from meshagent.agents.process import Message
from meshagent.agents.thread_status_publisher import (
    AgentMessageThreadStatusPublisher,
)
from meshagent.agents.thread_storage import (
    ThreadListEntry,
    ThreadListEvent,
    ThreadListPage,
)
from meshagent.api import ApiScope, Participant, RoomClient
from meshagent.api import ParticipantToken
from meshagent.api import RoomException
from meshagent.api.specs.service import ContainerSpec, ServiceMetadata, ServiceSpec
from meshagent.cli.async_typer import get_command
from meshagent.cli import chatbot
from meshagent.cli import cli as root_cli
from meshagent.cli import mailbot
from meshagent.cli import process
from meshagent.cli import task_runner
from meshagent.cli import worker
from meshagent.computers.agent import ComputerToolkit
from meshagent.openai.tools.image_generation import ImageGenerationToolkit
from meshagent.tools import RoomToolContext, Toolkit
from meshagent.tools import ContainerShellTool, ContainerToolkit, ProcessShellTool


@pytest.mark.parametrize("policy", ["optional", "required"])
def test_realtime_authorization_never_discards_expired_delegation(policy):
    start = StartThread(type=AGENT_MESSAGE_THREAD_START, realtime_protocol="webrtc")
    if policy == "required":
        with pytest.raises(RoomException, match="authorization is required"):
            process._realtime_llm_authorization_token(start, policy)
    else:
        assert process._realtime_llm_authorization_token(start, policy) is None
    start.llm_authorization = LLMAuthorization(
        token="delegation", expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
    )
    with pytest.raises(RoomException, match="authorization expired"):
        process._realtime_llm_authorization_token(start, policy)
    start.llm_authorization = LLMAuthorization(
        token="delegation", expires_at=datetime.now(timezone.utc) + timedelta(minutes=1)
    )
    assert process._realtime_llm_authorization_token(start, policy) == "delegation"


def test_format_thread_status_text_includes_line_counts_before_bytes() -> None:
    assert (
        process._format_thread_status_text(
            "Editing src/app.py",
            total_bytes=2048,
            lines_added=1200,
            lines_removed=34,
        )
        == "Editing src/app.py +1,200 -34"
    )


def test_format_thread_status_text_includes_total_bytes() -> None:
    assert (
        process._format_thread_status_text("Writing src/app.py", total_bytes=2048)
        == "Writing src/app.py 2,048 bytes"
    )


def test_format_thread_status_text_omits_small_total_bytes() -> None:
    assert (
        process._format_thread_status_text("Writing src/app.py", total_bytes=100)
        == "Writing src/app.py"
    )


class _FakeService:
    def __init__(self) -> None:
        self.agents: list[object] = []
        self.add_path_calls: list[dict[str, object]] = []

    def has_path(self, path: str) -> bool:
        del path
        return False

    def add_path(self, *, identity: str, path: str, cls) -> None:
        self.add_path_calls.append(
            {
                "identity": identity,
                "path": path,
                "cls": cls,
            }
        )


def _service_spec() -> ServiceSpec:
    return ServiceSpec(
        version="v1",
        kind="Service",
        metadata=ServiceMetadata(name="placeholder"),
        container=ContainerSpec(image="meshagent/cli:default"),
        ports=[],
    )


def _assert_builder_kwargs_match_signature(
    *, allowed: set[str], kwargs: dict[str, object]
) -> None:
    unexpected = set(kwargs) - allowed
    assert unexpected == set()


def test_root_cli_registers_process_group() -> None:
    command = get_command(root_cli.app)
    assert "process" in command.commands


def test_root_cli_does_not_register_codex_group() -> None:
    command = get_command(root_cli.app)
    assert "codex" not in command.commands


async def test_chatbot_await_cleanup_cancels_hung_cleanup() -> None:
    cancelled = asyncio.Event()

    async def hung_cleanup() -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    await chatbot._await_cleanup(
        hung_cleanup(),
        timeout=0.01,
        label="test cleanup",
    )

    await asyncio.wait_for(cancelled.wait(), timeout=1)


async def test_chatbot_await_cleanup_respects_outer_cancellation() -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hung_cleanup() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    task = asyncio.create_task(
        chatbot._await_cleanup(
            hung_cleanup(),
            timeout=10,
            label="test cleanup",
        )
    )
    await asyncio.wait_for(started.wait(), timeout=1)

    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.wait_for(cancelled.wait(), timeout=1)


@pytest.mark.parametrize(
    ("app", "expected_present", "expected_absent"),
    [
        (
            process.app,
            {
                "--require-toolkit",
                "--schema",
                "--mcp",
                "--instructions",
                "--shell",
                "--web-search",
                "--read-only-storage",
                "--time",
                "--table-read",
                "--document-authoring",
                "--discovery",
                "--computer-use",
                "--thread-storage",
                "--context-management",
                "--compaction-threshold",
                "--max-output-tokens",
            },
            {
                "--toolkit",
                "--require-mcp",
                "--require-schema",
                "--require-shell",
                "--require-web-search",
                "--require-read-only-storage",
                "--require-time",
                "--require-table-read",
                "--require-document-authoring",
                "--require-discovery",
                "--require-computer-use",
            },
        ),
        (
            worker.app,
            {
                "--require-toolkit",
                "--schema",
                "--shell",
                "--web-search",
                "--read-only-storage",
                "--time",
                "--table-read",
                "--computer-use",
            },
            {
                "--toolkit",
                "--mcp",
                "--require-mcp",
                "--require-schema",
                "--require-shell",
                "--require-web-search",
                "--require-read-only-storage",
                "--require-time",
                "--require-table-read",
                "--require-computer-use",
            },
        ),
        (
            mailbot.app,
            {
                "--require-toolkit",
                "--schema",
                "--shell",
                "--web-search",
                "--read-only-storage",
                "--time",
                "--table-read",
                "--computer-use",
            },
            {
                "--toolkit",
                "--mcp",
                "--require-mcp",
                "--require-schema",
                "--require-shell",
                "--require-web-search",
                "--require-read-only-storage",
                "--require-time",
                "--require-table-read",
                "--require-computer-use",
            },
        ),
        (
            task_runner.app,
            {
                "--require-toolkit",
                "--schema",
                "--shell",
                "--web-search",
                "--read-only-storage",
                "--time",
                "--table-read",
                "--document-authoring",
                "--discovery",
                "--computer-use",
            },
            {
                "--toolkit",
                "--mcp",
                "--require-mcp",
                "--require-schema",
                "--require-shell",
                "--require-web-search",
                "--require-read-only-storage",
                "--require-time",
                "--require-table-read",
                "--require-document-authoring",
                "--require-discovery",
                "--require-computer-use",
            },
        ),
    ],
)
def test_join_help_uses_canonical_tool_flag_names(
    app, expected_present: set[str], expected_absent: set[str]
) -> None:
    join_command = get_command(app).commands["join"]
    visible_options = {
        option
        for param in join_command.params
        if isinstance(param, TyperOption) and not param.hidden
        for option in param.opts
    }

    for option in expected_present:
        assert option in visible_options
    for option in expected_absent:
        assert option not in visible_options


def test_chatbot_use_help_hides_removed_tool_request_options() -> None:
    use_command = get_command(chatbot.app).commands["use"]

    assert not any(
        any(
            option in {"--use-web-search", "--use-image-gen", "--use-storage"}
            for option in param.opts
        )
        for param in use_command.params
        if isinstance(param, TyperOption)
    )


def test_process_run_accepts_backend_option() -> None:
    run_command = get_command(process.app).commands["run"]
    visible_options = {
        option
        for param in run_command.params
        if isinstance(param, TyperOption) and not param.hidden
        for option in param.opts
    }

    assert "--backend" in visible_options


def _chat_with_keyword_arguments(module) -> dict[int, set[str]]:
    tree = ast.parse(inspect.getsource(module))
    calls: dict[int, set[str]] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        if not isinstance(node.func, ast.Name) or node.func.id != "chat_with":
            continue
        calls[node.lineno] = {
            keyword.arg for keyword in node.keywords if keyword.arg is not None
        }
    return calls


def test_chat_with_call_sites_match_chat_with_signature() -> None:
    allowed_kwargs = set(inspect.signature(chatbot.chat_with).parameters)
    unexpected_by_line = {
        line: sorted(kwargs - allowed_kwargs)
        for line, kwargs in _chat_with_keyword_arguments(chatbot).items()
        if len(kwargs - allowed_kwargs) > 0
    }

    assert unexpected_by_line == {}


def test_resolved_channels_accept_mail_channel() -> None:
    assert process._resolved_channels(
        runtime="process",
        channel=["chat", "mail:mailbox@mail.meshagent.com"],
    ) == ["chat", "mail:mailbox@mail.meshagent.com"]


def test_resolved_channels_accept_mail_channel_reply_all_option() -> None:
    assert process._resolved_channels(
        runtime="process",
        channel=["mail:mailbox@mail.meshagent.com?reply-all=true"],
    ) == ["mail:mailbox@mail.meshagent.com?reply-all=true"]


def test_parse_mail_channel_accepts_reply_all_false() -> None:
    config = process._parse_mail_channel(
        channel="mail:mailbox@mail.meshagent.com?reply-all=false"
    )

    assert config.email_address == "mailbox@mail.meshagent.com"
    assert config.queue_name == "mailbox@mail.meshagent.com"
    assert config.reply_all is False


def test_parse_mail_channel_rejects_unknown_option() -> None:
    with pytest.raises(typer.BadParameter, match="unsupported mail channel option"):
        process._parse_mail_channel(
            channel="mail:mailbox@mail.meshagent.com?reply_all=true"
        )


def test_resolved_channels_accept_queue_channel() -> None:
    assert chatbot._resolved_channels(
        runtime="process",
        channel=["queue:jobs"],
    ) == ["queue:jobs"]


def test_resolved_channels_accept_websocket_channel_port_shorthand() -> None:
    assert process._resolved_channels(
        runtime="process",
        channel=["websocket:8080"],
    ) == ["websocket://0.0.0.0:8080"]


def test_resolved_channels_accept_websocket_channel_url() -> None:
    assert process._resolved_channels(
        runtime="process",
        channel=["websocket://127.0.0.1:8080"],
    ) == ["websocket://127.0.0.1:8080"]


def test_resolved_channels_accept_external_process_executable() -> None:
    assert process._resolved_channels(
        runtime="process",
        channel=["command:meshagent-channel-chat"],
    ) == ['command:["meshagent-channel-chat"]']


def test_resolved_channels_accept_external_process_command_arguments() -> None:
    assert process._resolved_channels(
        runtime="process",
        channel=['command:["python","channel.py","--verbose"]'],
    ) == ['command:["python","channel.py","--verbose"]']


def test_resolved_channels_reject_invalid_external_process_command() -> None:
    with pytest.raises(typer.BadParameter, match="non-empty JSON string array"):
        process._resolved_channels(
            runtime="process",
            channel=['command:["python", 1]'],
        )


def test_resolved_channels_reject_websocket_channel_without_port() -> None:
    with pytest.raises(typer.BadParameter):
        process._resolved_channels(
            runtime="process",
            channel=["websocket://127.0.0.1"],
        )


class _FakeRequest:
    def __init__(
        self,
        *,
        headers: dict[str, str] | None = None,
        query: dict[str, str] | None = None,
    ) -> None:
        self.headers = headers or {}
        self.query = query or {}


class _FakeLocalParticipant:
    id = "local-id"

    def __init__(self, *, name: str) -> None:
        self._name = name

    def get_attribute(self, name: str) -> object:
        if name == "name":
            return self._name
        return None


class _FakeRoom:
    def __init__(self, *, local_participant_name: str) -> None:
        self.local_participant = _FakeLocalParticipant(name=local_participant_name)


def test_authorize_process_websocket_request_accepts_iap_user_header() -> None:
    participant = process._authorize_process_websocket_request(
        request=_FakeRequest(headers={"X-MESHAGENT-USER": "caller"}),
        room=_FakeRoom(local_participant_name="agent"),
        websocket_auth="iap",
    )

    assert participant.id == "caller"
    assert participant.get_attribute("name") == "caller"
    assert participant.get_attribute("role") == "user"


def test_authorize_process_websocket_request_requires_agent_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "test-secret-with-enough-bytes-for-hs256"
    monkeypatch.setenv("MESHAGENT_SECRET", secret)
    token = ParticipantToken(name="caller", version="0.3.5")
    token.add_agent_grant("agent")

    participant = process._authorize_process_websocket_request(
        request=_FakeRequest(
            headers={
                "Authorization": f"Bearer {token.to_jwt(token=secret)}",
            }
        ),
        room=_FakeRoom(local_participant_name="agent"),
        websocket_auth="jwt",
    )

    assert participant.id == "caller"
    assert participant.get_attribute("name") == "caller"


def test_authorize_process_websocket_request_rejects_wrong_agent_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "test-secret-with-enough-bytes-for-hs256"
    monkeypatch.setenv("MESHAGENT_SECRET", secret)
    token = ParticipantToken(name="caller", version="0.3.5")
    token.add_agent_grant("other-agent")

    with pytest.raises(process.web.HTTPForbidden):
        process._authorize_process_websocket_request(
            request=_FakeRequest(
                query={
                    "token": token.to_jwt(token=secret),
                }
            ),
            room=_FakeRoom(local_participant_name="agent"),
            websocket_auth="jwt",
        )


def test_process_run_websocket_headers_omit_auth_for_none() -> None:
    headers = process._process_run_websocket_headers(
        room=_FakeRoom(local_participant_name="agent"),
        user=" caller ",
        websocket_auth="none",
    )

    assert headers == {}


def test_process_run_websocket_headers_set_iap_user_for_direct_client() -> None:
    headers = process._process_run_websocket_headers(
        room=_FakeRoom(local_participant_name="agent"),
        user=" caller ",
        websocket_auth="iap",
    )

    assert headers == {"X-MESHAGENT-USER": "caller"}


def test_process_run_websocket_headers_sign_agent_participant_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "test-secret-with-enough-bytes-for-hs256"
    monkeypatch.setenv("MESHAGENT_SECRET", secret)

    headers = process._process_run_websocket_headers(
        room=_FakeRoom(local_participant_name="agent"),
        user="caller",
        websocket_auth="jwt",
    )

    token = headers["Authorization"].removeprefix("Bearer ")
    participant_token = ParticipantToken.from_jwt(token, token=secret)
    assert participant_token.name == "caller"
    assert process._has_matching_agent_grant(
        token=participant_token,
        agent_name="agent",
    )


def test_process_use_websocket_headers_omit_auth_for_none() -> None:
    headers = process._process_use_websocket_headers(
        agent_name="remote-helper",
        user=" caller ",
        websocket_auth="none",
    )

    assert headers == {}


def test_process_use_websocket_headers_set_iap_cookie() -> None:
    headers = process._process_use_websocket_headers(
        agent_name="remote-helper",
        user=" caller ",
        websocket_auth="iap",
        iap_token="room-jwt",
    )

    assert headers == {"Cookie": "__meshagent_iap=room-jwt"}


def test_process_use_websocket_headers_sign_agent_participant_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secret = "test-secret-with-enough-bytes-for-hs256"
    monkeypatch.setenv("MESHAGENT_SECRET", secret)

    headers = process._process_use_websocket_headers(
        agent_name="remote-helper",
        user="caller",
        websocket_auth="jwt",
    )

    token = headers["Authorization"].removeprefix("Bearer ")
    participant_token = ParticipantToken.from_jwt(token, token=secret)
    assert participant_token.name == "caller"
    assert process._has_matching_agent_grant(
        token=participant_token,
        agent_name="remote-helper",
    )


@pytest.mark.asyncio
async def test_process_websocket_channel_server_exposes_healthz(
    unused_tcp_port: int,
) -> None:
    class _UnexpectedWebSocketChannel:
        async def websocket_handler(self, _request):
            raise AssertionError("/healthz should not be routed to websocket handler")

    server = await process._start_process_websocket_channel_server(
        config=process._WebSocketChannelConfig(
            host="127.0.0.1",
            port=unused_tcp_port,
        ),
        channel=_UnexpectedWebSocketChannel(),
    )
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(
                f"http://127.0.0.1:{unused_tcp_port}/healthz"
            ) as response:
                assert response.status == 200
                assert await response.text() == "ok\n"
    finally:
        await server.stop()


@pytest.mark.asyncio
async def test_process_agent_passes_threading_mode_to_queue_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meshagent.agents
    from meshagent.agents.process import Channel

    captured_calls: list[dict[str, object]] = []

    class _RecordingQueueChannel(Channel):
        def __init__(
            self,
            *,
            room,
            queue_name: str,
            threading_mode: str | None = None,
            thread_dir: str | None = None,
            thread_url_scheme: str | None = None,
            thread_path_extension: str | None = None,
            thread_list_path: str | None = None,
            llm_adapter=None,
        ) -> None:
            super().__init__()
            captured_calls.append(
                {
                    "room": room,
                    "queue_name": queue_name,
                    "threading_mode": threading_mode,
                    "thread_dir": thread_dir,
                    "thread_url_scheme": thread_url_scheme,
                    "thread_path_extension": thread_path_extension,
                    "thread_list_path": thread_list_path,
                    "llm_adapter": llm_adapter,
                }
            )

        def handles(self, message: Message) -> bool:
            del message
            return False

    monkeypatch.setattr(meshagent.agents, "QueueChannel", _RecordingQueueChannel)

    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        threading_mode="default-new",
        thread_dir="/threads/queue",
        channels=["queue:jobs"],
    )
    agent = agent_cls()
    room = _FakeProcessRoomClient()

    async def _skip_install_requirements() -> None:
        return None

    monkeypatch.setattr(agent, "install_requirements", _skip_install_requirements)

    await agent.start(room=room)  # type: ignore[arg-type]
    try:
        assert len(captured_calls) == 1
        assert captured_calls[0]["room"] is room
        assert captured_calls[0]["queue_name"] == "jobs"
        assert captured_calls[0]["threading_mode"] == "default-new"
        assert captured_calls[0]["thread_dir"] == "/threads/queue"
        assert captured_calls[0]["thread_url_scheme"] == "dataset"
        assert captured_calls[0]["thread_path_extension"] == ""
        assert captured_calls[0]["thread_list_path"] is None
        assert captured_calls[0]["llm_adapter"] is not None
    finally:
        await agent.stop()


@pytest.mark.asyncio
async def test_process_agent_passes_threading_mode_to_mail_channel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meshagent.agents
    from meshagent.agents.process import Channel

    captured_calls: list[dict[str, object]] = []

    class _RecordingMailChannel(Channel):
        def __init__(
            self,
            *,
            room,
            queue_name: str,
            email_address: str,
            reply_all: bool = False,
            threading_mode: str | None = None,
            thread_dir: str | None = None,
            thread_url_scheme: str | None = None,
            thread_path_extension: str | None = None,
            thread_list_path: str | None = None,
            llm_adapter=None,
        ) -> None:
            super().__init__()
            captured_calls.append(
                {
                    "room": room,
                    "queue_name": queue_name,
                    "email_address": email_address,
                    "reply_all": reply_all,
                    "threading_mode": threading_mode,
                    "thread_dir": thread_dir,
                    "thread_url_scheme": thread_url_scheme,
                    "thread_path_extension": thread_path_extension,
                    "thread_list_path": thread_list_path,
                    "llm_adapter": llm_adapter,
                }
            )

        def handles(self, message: Message) -> bool:
            del message
            return False

    monkeypatch.setattr(meshagent.agents, "MailChannel", _RecordingMailChannel)

    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        threading_mode="default-new",
        thread_dir="/threads/mail",
        channels=["mail:mailbox@mail.meshagent.com?reply-all=true"],
    )
    agent = agent_cls()
    room = _FakeProcessRoomClient()

    async def _skip_install_requirements() -> None:
        return None

    monkeypatch.setattr(agent, "install_requirements", _skip_install_requirements)

    await agent.start(room=room)  # type: ignore[arg-type]
    try:
        assert len(captured_calls) == 1
        assert captured_calls[0]["room"] is room
        assert captured_calls[0]["queue_name"] == "mailbox@mail.meshagent.com"
        assert captured_calls[0]["email_address"] == "mailbox@mail.meshagent.com"
        assert captured_calls[0]["reply_all"] is True
        assert captured_calls[0]["threading_mode"] == "default-new"
        assert captured_calls[0]["thread_dir"] == "/threads/mail"
        assert captured_calls[0]["thread_url_scheme"] == "dataset"
        assert captured_calls[0]["thread_path_extension"] == ""
        assert captured_calls[0]["thread_list_path"] is None
        assert captured_calls[0]["llm_adapter"] is not None
    finally:
        await agent.stop()


@pytest.mark.asyncio
async def test_process_agent_uses_agent_thread_list_for_multiple_storage_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meshagent.agents
    from meshagent.agents.process import Channel

    captured_calls: list[dict[str, object]] = []

    class _RecordingChatChannel(Channel):
        def __init__(
            self,
            *,
            room,
            threading_mode: str | None = None,
            thread_dir: str | None = None,
            thread_url_scheme: str | None = None,
            thread_path_extension: str = ".thread",
            thread_list_path: str | None = None,
            llm_adapter=None,
        ) -> None:
            super().__init__()
            captured_calls.append(
                {
                    "room": room,
                    "threading_mode": threading_mode,
                    "thread_dir": thread_dir,
                    "thread_url_scheme": thread_url_scheme,
                    "thread_path_extension": thread_path_extension,
                    "thread_list_path": thread_list_path,
                    "llm_adapter": llm_adapter,
                }
            )

        def handles(self, message: Message) -> bool:
            del message
            return False

    monkeypatch.setattr(meshagent.agents, "MessagingChatChannel", _RecordingChatChannel)

    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        threading_mode="default-new",
        thread_storage=["dataset", "none"],
        channels=["chat"],
    )
    agent = agent_cls()

    async def _skip_install_requirements() -> None:
        return None

    monkeypatch.setattr(agent, "install_requirements", _skip_install_requirements)

    await agent.start(room=_FakeProcessRoomClient())  # type: ignore[arg-type]
    try:
        assert len(captured_calls) == 1
        assert captured_calls[0]["thread_url_scheme"] == "dataset"
        assert captured_calls[0]["thread_list_path"] == "agent://threads"
    finally:
        await agent.stop()


@pytest.mark.asyncio
async def test_process_agent_uses_shared_decision_adapter_for_threaded_channels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meshagent.agents
    from meshagent.agents.process import Channel

    created_adapters: list[object] = []
    captured_calls: list[dict[str, object]] = []

    class _FakeDecisionAdapter:
        def __init__(
            self,
            *,
            model: str | None = None,
            api_key: str | None = None,
            response_options=None,
            log_requests=None,
            context_management=None,
            compaction_threshold=None,
            max_output_tokens=None,
        ) -> None:
            self._model = model if model is not None else "default-model"
            self.api_key = api_key
            self.response_options = response_options
            self.log_requests = log_requests
            self.context_management = context_management
            self.compaction_threshold = compaction_threshold
            self.max_output_tokens = max_output_tokens
            created_adapters.append(self)

        def default_model(self) -> str:
            return self._model

        def create_session(self, *, usage_callback=None) -> AgentSessionContext:
            return AgentSessionContext()

        async def create_response(self, **kwargs):
            del kwargs
            raise AssertionError("decision adapter should not be used in this test")

    class _RecordingChatChannel(Channel):
        def __init__(
            self,
            *,
            room,
            threading_mode: str | None = None,
            thread_dir: str | None = None,
            llm_adapter=None,
        ) -> None:
            super().__init__()
            captured_calls.append(
                {
                    "kind": "chat",
                    "room": room,
                    "threading_mode": threading_mode,
                    "thread_dir": thread_dir,
                    "llm_adapter": llm_adapter,
                }
            )

        def handles(self, message: Message) -> bool:
            del message
            return False

    class _RecordingQueueChannel(Channel):
        def __init__(
            self,
            *,
            room,
            queue_name: str,
            threading_mode: str | None = None,
            thread_dir: str | None = None,
            llm_adapter=None,
        ) -> None:
            super().__init__()
            captured_calls.append(
                {
                    "kind": "queue",
                    "room": room,
                    "queue_name": queue_name,
                    "threading_mode": threading_mode,
                    "thread_dir": thread_dir,
                    "llm_adapter": llm_adapter,
                }
            )

        def handles(self, message: Message) -> bool:
            del message
            return False

    class _RecordingMailChannel(Channel):
        def __init__(
            self,
            *,
            room,
            queue_name: str,
            email_address: str,
            reply_all: bool = False,
            threading_mode: str | None = None,
            thread_dir: str | None = None,
            llm_adapter=None,
        ) -> None:
            super().__init__()
            captured_calls.append(
                {
                    "kind": "mail",
                    "room": room,
                    "queue_name": queue_name,
                    "email_address": email_address,
                    "reply_all": reply_all,
                    "threading_mode": threading_mode,
                    "thread_dir": thread_dir,
                    "llm_adapter": llm_adapter,
                }
            )

        def handles(self, message: Message) -> bool:
            del message
            return False

    monkeypatch.setattr(chatbot, "OpenAIResponsesAdapter", _FakeDecisionAdapter)
    monkeypatch.setattr(meshagent.agents, "MessagingChatChannel", _RecordingChatChannel)
    monkeypatch.setattr(meshagent.agents, "QueueChannel", _RecordingQueueChannel)
    monkeypatch.setattr(meshagent.agents, "MailChannel", _RecordingMailChannel)

    agent_cls = chatbot.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        channels=["chat", "queue:jobs", "mail:mailbox@mail.meshagent.com"],
        context_management="standalone",
        compaction_threshold=120000,
        max_output_tokens=4096,
    )
    agent = agent_cls()
    room = _FakeProcessRoomClient()

    async def _skip_install_requirements() -> None:
        return None

    monkeypatch.setattr(agent, "install_requirements", _skip_install_requirements)

    await agent.start(room=room)  # type: ignore[arg-type]
    try:
        assert len(created_adapters) == 2
        channel_adapter = created_adapters[0]
        main_adapter = created_adapters[1]
        assert channel_adapter.default_model() == "gpt-5.4-mini"
        assert main_adapter.default_model() == "gpt-5.6-sol"
        assert main_adapter.context_management == "standalone"
        assert main_adapter.compaction_threshold == 120000
        assert main_adapter.max_output_tokens == 4096
        assert len(captured_calls) == 3
        assert {call["kind"] for call in captured_calls} == {"chat", "queue", "mail"}
        assert all(call["llm_adapter"] is channel_adapter for call in captured_calls)
        assert all(call["llm_adapter"] is not main_adapter for call in captured_calls)
    finally:
        await agent.stop()


def test_resolved_channels_accept_toolkit_channel() -> None:
    assert chatbot._resolved_channels(
        runtime="process",
        channel=["toolkit:assistant"],
    ) == ["toolkit:assistant"]


def test_resolve_openai_realtime_model_accepts_aliases_and_model_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("OPENAI_REALTIME_MODEL", raising=False)

    assert process._resolve_openai_realtime_model(model="openai realtime") == (
        "gpt-realtime"
    )
    assert process._resolve_openai_realtime_model(model="openai:realtime") == (
        "gpt-realtime"
    )
    assert process._resolve_openai_realtime_model(model="gpt-realtime") == (
        "gpt-realtime"
    )
    assert process._resolve_openai_realtime_model(model="gpt-realtime-2") == (
        "gpt-realtime-2"
    )
    assert process._resolve_openai_realtime_model(model="gpt-5.6-sol") is None

    monkeypatch.setenv("OPENAI_REALTIME_MODEL", "gpt-realtime-preview")
    assert process._resolve_openai_realtime_model(model="openai realtime") == (
        "gpt-realtime-preview"
    )


def test_build_process_agent_uses_realtime_adapter_for_openai_realtime_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_adapters: list[dict[str, object]] = []

    class _FakeRealtimeAdapter:
        def __init__(
            self,
            *,
            model: str,
            api_key=None,
            log_requests=None,
            session_options=None,
            response_options=None,
            allowed_models=None,
            transcription_model=None,
            turn_detection=None,
            supported_output_modalities=None,
            realtime_protocols=None,
        ) -> None:
            created_adapters.append(
                {
                    "model": model,
                    "api_key": api_key,
                    "log_requests": log_requests,
                    "session_options": session_options,
                    "response_options": response_options,
                    "allowed_models": allowed_models,
                    "transcription_model": transcription_model,
                    "turn_detection": turn_detection,
                    "supported_output_modalities": supported_output_modalities,
                    "realtime_protocols": realtime_protocols,
                }
            )

        def default_model(self) -> str:
            return "gpt-realtime"

    monkeypatch.setattr(process, "OpenAIRealtimeAdapter", _FakeRealtimeAdapter)

    agent_cls = process.build_process_agent(
        model="openai realtime",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )

    assert agent_cls is not None
    assert created_adapters == [
        {
            "model": "gpt-realtime",
            "api_key": None,
            "log_requests": None,
            "session_options": {"output_modalities": ["text"]},
            "response_options": {"output_modalities": ["text"]},
            "allowed_models": ["gpt-realtime"],
            "transcription_model": process.DEFAULT_OPENAI_REALTIME_TRANSCRIPTION_MODEL,
            "turn_detection": process.DEFAULT_OPENAI_REALTIME_TURN_DETECTION,
            "supported_output_modalities": ("text", "audio"),
            "realtime_protocols": process.DEFAULT_OPENAI_REALTIME_PROTOCOLS,
        }
    ]


def test_openai_realtime_session_options_leave_transcription_to_adapter() -> None:
    assert process._openai_realtime_session_options(output_modalities=("text",)) == {
        "output_modalities": ["text"],
    }
    assert process._openai_realtime_response_options(output_modalities=("audio",)) == {
        "output_modalities": ["audio"],
    }


def test_configured_realtime_models_use_output_modality_filter() -> None:
    current_model = process._agent_model_changed_for_model(
        model="gpt-realtime",
        thread_id="/threads/test.thread",
        output_modalities=("audio",),
    )

    response = process._configured_models_response(
        models=["gpt-realtime"],
        current_model=current_model,
        output_modalities=("audio",),
    )

    assert response.providers[0].models[0].modalities == ["audio"]
    assert current_model.output_modalities == ["audio"]


def test_configured_process_models_include_backend_in_provider_identity() -> None:
    selected = process._agent_model_changed_for_model(
        model="openai/gpt-5.6-sol",
        thread_id="/threads/test.thread",
    )
    assert selected.backend == "llm"
    assert selected.provider == "openai"
    assert selected.model == "gpt-5.6-sol"

    response = process._configured_models_response(
        models=["gpt-5.6-sol", "openai/gpt-5.6", "codex/gpt-5.6-sol"],
        current_model=None,
    )

    provider_keys = [
        (provider.backend, provider.name) for provider in response.providers
    ]
    assert provider_keys == [
        ("llm", "openai"),
        ("codex", "openai"),
    ]
    assert [model.name for model in response.providers[0].models] == [
        "gpt-5.6-sol",
        "gpt-5.6",
    ]
    assert [model.name for model in response.providers[1].models] == ["gpt-5.6-sol"]
    assert "llm/openai/gpt-5.6-sol" in process._format_model_list(
        providers=response.providers,
        current_model=None,
    )
    assert "codex/openai/gpt-5.6-sol" in process._format_model_list(
        providers=response.providers,
        current_model=None,
    )


def test_process_backend_options_expand_to_unfiltered_backend_defaults() -> None:
    selected_backends = process._normalize_process_backend_options(
        ["chat", "llm", "codex", "chat"]
    )

    assert selected_backends == ["chat", "llm", "codex"]
    assert process._process_models_for_backend_option(
        model=["openai/gpt-5.6-sol"],
        backend=selected_backends,
    ) == [
        "chat/none",
        "llm/openai/gpt-6.1-sol",
        "llm/anthropic/claude-3-5-sonnet-latest",
        "codex/gpt-6.1-sol",
    ]
    assert process._normalize_process_model_specs(["chat/none"])[0].backend == "chat"


def test_models_response_is_filtered_to_configured_process_models() -> None:
    response = ModelsResponse(
        type=process.AGENT_MESSAGE_MODELS_RESPONSE,
        source_message_id="models-request",
        providers=[
            AgentProviderInfo(
                name="openai",
                friendly_name="OpenAI",
                backend="llm",
                default_model="gpt-5.4",
                models=[
                    AgentModelInfo(name="gpt-5.4"),
                    AgentModelInfo(name="gpt-5.6-sol", active=True),
                    AgentModelInfo(name="gpt-5.6"),
                ],
            ),
            AgentProviderInfo(
                name="openai",
                friendly_name="OpenAI Codex",
                backend="codex",
                default_model="gpt-5.4",
                models=[
                    AgentModelInfo(name="gpt-5.4"),
                    AgentModelInfo(name="gpt-5.6-sol"),
                ],
            ),
        ],
    )

    filtered = process._filter_models_response_to_configured_models(
        response,
        model_specs=process._normalize_process_model_specs(
            ["openai/gpt-5.6-sol", "codex/gpt-5.6-sol"]
        ),
    )

    assert [
        (provider.backend, provider.name, [model.name for model in provider.models])
        for provider in filtered.providers
    ] == [
        ("llm", "openai", ["gpt-5.6-sol"]),
        ("codex", "openai", ["gpt-5.6-sol"]),
    ]
    assert filtered.providers[0].models[0].active is True


def test_models_response_filter_keeps_configured_models_not_advertised() -> None:
    response = ModelsResponse(
        type=process.AGENT_MESSAGE_MODELS_RESPONSE,
        source_message_id="models-request",
        providers=[
            AgentProviderInfo(
                name="openai",
                friendly_name="OpenAI",
                backend="llm",
                default_model="gpt-5.4",
                models=[AgentModelInfo(name="gpt-5.4")],
            )
        ],
    )

    filtered = process._filter_models_response_to_configured_models(
        response,
        model_specs=process._normalize_process_model_specs(["openai/gpt-5.6-sol"]),
    )

    assert len(filtered.providers) == 1
    assert filtered.providers[0].default_model == "gpt-5.6-sol"
    assert [model.name for model in filtered.providers[0].models] == ["gpt-5.6-sol"]


def test_selecting_model_can_disambiguate_backend_provider_model() -> None:
    response = process._configured_models_response(
        models=["gpt-5.6-sol", "codex/gpt-5.6-sol"],
        current_model=None,
    )

    changed = process._selected_model_from_models_response(
        response=response,
        thread_id="/threads/test.thread",
        backend="codex",
        provider="openai",
        model="gpt-5.6-sol",
    )

    assert changed is not None
    assert changed.backend == "codex"
    assert changed.provider == "openai"
    assert changed.model == "gpt-5.6-sol"


def test_selected_models_preserve_advertised_attachment_capabilities() -> None:
    model = AgentModelInfo(
        name="gpt-capable",
        supports_attachments=True,
        accepts=["image/*", "application/pdf"],
    )
    response = ModelsResponse(
        type=process.AGENT_MESSAGE_MODELS_RESPONSE,
        source_message_id="models-request",
        providers=[
            AgentProviderInfo(
                name="openai",
                friendly_name="OpenAI",
                backend="llm",
                default_model="gpt-capable",
                models=[model],
            )
        ],
    )

    selected = process._selected_model_from_models_response(
        response=response,
        thread_id="/threads/test.thread",
        backend="llm",
        provider="openai",
        model="gpt-capable",
    )
    provider_default = process._selected_default_model_for_provider(
        response=response,
        thread_id="/threads/test.thread",
        backend="llm",
        provider_name="openai",
    )

    assert selected is not None
    assert provider_default is not None
    assert selected.supports_attachments is True
    assert selected.accepts == ["image/*", "application/pdf"]
    assert provider_default.supports_attachments is True
    assert provider_default.accepts == ["image/*", "application/pdf"]


def test_build_process_agent_rejects_incompatible_codex_thread_storage() -> None:
    with pytest.raises(typer.Exit):
        process.build_process_agent(
            model=["gpt-5.6-sol", "codex/gpt-5.6-sol"],
            rule=[],
            toolkit=[],
            schema=[],
            require_table_read=[],
            require_table_write=[],
            channels=[],
            thread_storage="codex",
        )


def test_build_process_agent_accepts_codex_storage_for_codex_backend() -> None:
    agent_cls = process.build_process_agent(
        model="codex/gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
        thread_storage="codex",
    )

    assert agent_cls is not None


def test_build_process_agent_passes_custom_realtime_transcription_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_adapters: list[dict[str, object]] = []

    class _FakeRealtimeAdapter:
        def __init__(
            self,
            *,
            model: str,
            api_key=None,
            log_requests=None,
            session_options=None,
            response_options=None,
            allowed_models=None,
            transcription_model=None,
            turn_detection=None,
            supported_output_modalities=None,
            realtime_protocols=None,
        ) -> None:
            del model
            del api_key
            del log_requests
            del session_options
            del response_options
            del allowed_models
            del turn_detection
            del supported_output_modalities
            del realtime_protocols
            created_adapters.append({"transcription_model": transcription_model})

    monkeypatch.setattr(process, "OpenAIRealtimeAdapter", _FakeRealtimeAdapter)

    process.build_process_agent(
        model="openai realtime",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
        transcription_model="custom-transcribe",
    )

    assert created_adapters == [{"transcription_model": "custom-transcribe"}]


def test_build_process_agent_groups_repeated_models_by_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GROK_BASE_URL", "https://grok.example.test/v1")
    created_adapters: list[dict[str, object]] = []

    class _FakeOpenAIAdapter:
        def __init__(
            self,
            *,
            model: str,
            api_key=None,
            client=None,
            log_requests=None,
            context_management=None,
            compaction_threshold=None,
            max_output_tokens=None,
            reasoning_effort=None,
            response_options=None,
            tool_search=None,
            allowed_models=None,
            provider="openai",
            base_url=None,
            mode="websocket",
        ) -> None:
            del api_key
            del client
            del log_requests
            del context_management
            del compaction_threshold
            del max_output_tokens
            del reasoning_effort
            del response_options
            del tool_search
            del base_url
            del mode
            created_adapters.append(
                {
                    "provider": provider,
                    "model": model,
                    "allowed_models": allowed_models,
                }
            )

    class _FakeRealtimeAdapter:
        def __init__(
            self,
            *,
            model: str,
            api_key=None,
            log_requests=None,
            session_options=None,
            response_options=None,
            allowed_models=None,
            transcription_model=None,
            turn_detection=None,
            supported_output_modalities=None,
            realtime_protocols=None,
        ) -> None:
            del api_key
            del log_requests
            del session_options
            del response_options
            del transcription_model
            del turn_detection
            del supported_output_modalities
            del realtime_protocols
            created_adapters.append(
                {
                    "provider": "openai-realtime",
                    "model": model,
                    "allowed_models": allowed_models,
                }
            )

    class _FakeGrokAdapter(_FakeOpenAIAdapter):
        def __init__(self, **kwargs) -> None:
            super().__init__(provider="grok", mode="request", **kwargs)

    class _FakeAnthropicAdapter:
        def __init__(
            self,
            *,
            model: str,
            api_key=None,
            log_requests=None,
            allowed_models=None,
        ) -> None:
            del api_key
            del log_requests
            created_adapters.append(
                {
                    "provider": "anthropic",
                    "model": model,
                    "allowed_models": allowed_models,
                }
            )

    monkeypatch.setattr(process, "OpenAIResponsesAdapter", _FakeOpenAIAdapter)
    monkeypatch.setattr(process, "GrokResponsesAdapter", _FakeGrokAdapter)
    monkeypatch.setattr(process, "OpenAIRealtimeAdapter", _FakeRealtimeAdapter)
    monkeypatch.setattr(
        process,
        "AnthropicOpenAIResponsesStreamAdapter",
        _FakeAnthropicAdapter,
    )

    agent_cls = process.build_process_agent(
        model=[
            "gpt-5.6-sol",
            "gpt-5.4",
            "claude-opus-4-7",
            "gpt-realtime",
            "grok-4.6",
        ],
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )

    assert agent_cls is not None
    assert created_adapters[1:] == [
        {
            "provider": "openai",
            "model": "gpt-5.6-sol",
            "allowed_models": ["gpt-5.6-sol", "gpt-5.4"],
        },
        {
            "provider": "openai-realtime",
            "model": "gpt-realtime",
            "allowed_models": ["gpt-realtime"],
        },
        {
            "provider": "anthropic",
            "model": "claude-opus-4-7",
            "allowed_models": ["claude-opus-4-7"],
        },
        {
            "provider": "grok",
            "model": "grok-4.6",
            "allowed_models": ["grok-4.6"],
        },
    ]


def test_grok_base_url_never_falls_back_to_openai(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_BASE_URL", "https://openai.example.test/v1")
    monkeypatch.delenv("GROK_BASE_URL", raising=False)
    monkeypatch.delenv("XAI_BASE_URL", raising=False)

    with pytest.raises(
        ValueError,
        match="GROK_BASE_URL or XAI_BASE_URL is required for Grok models",
    ):
        process._grok_base_url()

    monkeypatch.setenv("XAI_BASE_URL", " https://xai.example.test/v1 ")
    assert process._grok_base_url() == "https://xai.example.test/v1"


def test_build_process_agent_passes_project_header_client_to_openai_adapters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy_client_calls: list[dict[str, object]] = []
    created_adapters: list[dict[str, object]] = []

    class _FakeOpenAIAdapter:
        def __init__(self, **kwargs) -> None:
            created_adapters.append(kwargs)

    def fake_openai_proxy_client(*, api_key, meshagent_project_id):
        client = object()
        proxy_client_calls.append(
            {
                "api_key": api_key,
                "meshagent_project_id": meshagent_project_id,
                "client": client,
            }
        )
        return client

    monkeypatch.setattr(process, "OpenAIResponsesAdapter", _FakeOpenAIAdapter)
    monkeypatch.setattr(process, "_openai_proxy_client", fake_openai_proxy_client)

    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        api_key="oauth-token",
        meshagent_project_id="project-123",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )

    assert agent_cls is not None
    assert len(proxy_client_calls) == 2
    assert all(
        call["api_key"] == "oauth-token"
        and call["meshagent_project_id"] == "project-123"
        for call in proxy_client_calls
    )
    assert created_adapters[0]["client"] is proxy_client_calls[0]["client"]
    assert created_adapters[1]["client"] is proxy_client_calls[1]["client"]


def test_build_process_agent_enables_server_tool_search_for_openai_adapter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_adapters: list[dict[str, object]] = []

    class _FakeOpenAIAdapter:
        def __init__(self, **kwargs) -> None:
            created_adapters.append(kwargs)

    monkeypatch.setattr(process, "OpenAIResponsesAdapter", _FakeOpenAIAdapter)

    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=["RequiredAssistant"],
        schema=[],
        tool_search="agent",
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )

    assert agent_cls is not None
    assert created_adapters[1]["tool_search"] == "server"


def test_chatbot_agent_annotations_include_thread_dir() -> None:
    assert chatbot._chatbot_agent_annotations(
        threading_mode="default-new",
        thread_dir="/threads/helper",
    ) == {
        "meshagent.agent.type": "ChatBot",
        "meshagent.chatbot.threading": "default-new",
        "meshagent.chatbot.thread-dir": "/threads/helper",
        "meshagent.chatbot.thread-list": "/threads/helper/index.threadl",
    }


def test_process_agent_annotations_use_canonical_dataset_thread_dir() -> None:
    assert process._process_agent_annotations(
        threading_mode="default-new",
        thread_dir="/agents/helper/threads",
        thread_storage="dataset",
        channel=["chat"],
    ) == {
        "meshagent.agent.type": "ChatBot",
        "meshagent.chatbot.threading": "default-new",
        "meshagent.chatbot.thread-dir": "dataset://agents/helper/threads",
        "meshagent.chatbot.thread-list": "dataset://agents/helper/threads/index",
    }


def test_process_agent_annotations_use_dataset_thread_path_without_threading() -> None:
    assert process._process_agent_annotations(
        threading_mode="none",
        thread_dir="/agents/helper/threads",
        thread_storage="dataset",
        channel=["chat"],
    ) == {
        "meshagent.agent.type": "ChatBot",
        "meshagent.chatbot.thread-path": "dataset://agents/helper/threads/main",
    }


def test_process_threading_options_default_dataset_thread_dir_without_threading() -> (
    None
):
    assert process._resolve_process_threading_options(
        agent_name="helper",
        threading_mode="none",
        thread_dir=None,
        thread_storage="dataset",
    ) == ("none", "dataset://agents/helper/threads")


def test_process_agent_annotations_use_tmp_thread_dir_without_storage() -> None:
    assert process._process_agent_annotations(
        threading_mode="default-new",
        thread_dir="/agents/helper/threads",
        thread_storage="none",
        channel=["chat"],
    ) == {
        "meshagent.agent.type": "ChatBot",
        "meshagent.chatbot.threading": "default-new",
        "meshagent.chatbot.thread-dir": "tmp://agents/helper/threads",
        "meshagent.chatbot.thread-list": "/agents/helper/threads/index.threadl",
    }
    assert process._process_agent_annotations(
        threading_mode="default-new",
        thread_dir="tmp://agents/helper/threads",
        thread_storage="none",
        channel=["chat"],
    ) == {
        "meshagent.agent.type": "ChatBot",
        "meshagent.chatbot.threading": "default-new",
        "meshagent.chatbot.thread-dir": "tmp://agents/helper/threads",
        "meshagent.chatbot.thread-list": "tmp://agents/helper/threads/index.threadl",
    }


def test_process_spec_uses_process_runtime_and_chat_channel(monkeypatch) -> None:
    fake_service = _FakeService()
    build_calls: list[dict[str, object]] = []
    printed: list[str] = []
    allowed_build_kwargs = set(
        inspect.signature(process.build_process_agent).parameters
    )

    def fake_get_service(*, host, port):
        del host
        del port
        return fake_service

    def fake_build_process_agent(**kwargs):
        build_calls.append(kwargs)
        return type("DummyProcessAgent", (), {})

    def fail_build_chatbot(**kwargs):
        del kwargs
        raise AssertionError("process spec should not use chatbot builder")

    def capture_print(*args, **kwargs):
        del kwargs
        printed.append(" ".join(str(arg) for arg in args))

    monkeypatch.setattr(process, "get_service", fake_get_service)
    monkeypatch.setattr(
        process, "service_specs", lambda token_identity=None: [_service_spec()]
    )
    monkeypatch.setattr(process, "build_process_agent", fake_build_process_agent)
    monkeypatch.setattr(process, "build_chatbot", fail_build_chatbot)
    monkeypatch.setattr(process, "print", capture_print)
    monkeypatch.setattr(
        process.sys,
        "argv",
        [
            "meshagent",
            "process",
            "spec",
            "--agent-name",
            "helper",
            "--decision-model",
            "gpt-5.4-nano",
            "--channel",
            "chat",
            "--thread-storage",
            "dataset",
            "--context-management",
            "standalone",
            "--compaction-threshold",
            "120000",
            "--max-output-tokens",
            "4096",
        ],
    )

    async def invoke_spec() -> None:
        await process.spec(
            agent_name="helper",
            decision_model="gpt-5.4-nano",
            channel=["chat"],
            context_management="standalone",
            compaction_threshold=120000,
            max_output_tokens=4096,
        )

    asyncio.run(invoke_spec())

    assert len(build_calls) == 1
    _assert_builder_kwargs_match_signature(
        allowed=allowed_build_kwargs,
        kwargs=build_calls[0],
    )
    assert build_calls[0]["channels"] == ["chat"]
    assert build_calls[0]["decision_model"] == "gpt-5.4-nano"
    assert build_calls[0]["context_management"] == "standalone"
    assert build_calls[0]["compaction_threshold"] == 120000
    assert build_calls[0]["max_output_tokens"] == 4096
    assert build_calls[0]["dataset_namespace"] is None
    assert "mcp" not in build_calls[0]
    assert build_calls[0]["require_mcp"] is False
    assert len(fake_service.agents) == 1
    assert fake_service.agents[0].annotations == {
        "meshagent.agent.type": "ChatBot",
        "meshagent.chatbot.threading": "default-new",
        "meshagent.chatbot.thread-dir": "dataset://agents/helper/threads",
        "meshagent.chatbot.thread-list": "dataset://agents/helper/threads/index",
    }
    assert len(printed) == 1
    assert "meshagent process join --agent-name helper" in printed[0]


def test_process_spec_yaml_keeps_long_command_parseable(monkeypatch) -> None:
    fake_service = _FakeService()
    printed: list[str] = []

    def fake_get_service(*, host, port):
        del host
        del port
        return fake_service

    def fake_build_process_agent(**kwargs):
        del kwargs
        return type("DummyProcessAgent", (), {})

    def capture_print(*args, **kwargs):
        del kwargs
        printed.append(" ".join(str(arg) for arg in args))

    monkeypatch.setattr(process, "get_service", fake_get_service)
    monkeypatch.setattr(
        process, "service_specs", lambda token_identity=None: [_service_spec()]
    )
    monkeypatch.setattr(process, "build_process_agent", fake_build_process_agent)
    monkeypatch.setattr(process, "print", capture_print)
    monkeypatch.setattr(
        process.sys,
        "argv",
        [
            "meshagent",
            "process",
            "spec",
            "--agent-name",
            "helper",
            "--channel",
            "chat",
            "--working-dir",
            "/workspace",
        ],
    )

    async def invoke_spec() -> None:
        await process.spec(
            agent_name="helper",
            channel=["chat"],
            working_dir="/workspace",
        )

    asyncio.run(invoke_spec())

    assert len(printed) == 1
    spec = yaml.safe_load(printed[0])
    assert (
        spec["container"]["command"]
        == "meshagent process join --agent-name helper --channel chat --working-dir /workspace"
    )


def test_process_spec_uses_require_document_authoring_flag(monkeypatch) -> None:
    fake_service = _FakeService()
    printed: list[str] = []

    def fake_get_service(*, host, port):
        del host
        del port
        return fake_service

    def fake_build_process_agent(**kwargs):
        del kwargs
        return type("DummyProcessAgent", (), {})

    def capture_print(*args, **kwargs):
        del kwargs
        printed.append(" ".join(str(arg) for arg in args))

    monkeypatch.setattr(process, "get_service", fake_get_service)
    monkeypatch.setattr(
        process, "service_specs", lambda token_identity=None: [_service_spec()]
    )
    monkeypatch.setattr(process, "build_process_agent", fake_build_process_agent)
    monkeypatch.setattr(process, "print", capture_print)
    monkeypatch.setattr(
        process.sys,
        "argv",
        [
            "meshagent",
            "process",
            "spec",
            "--agent-name",
            "helper",
            "--channel",
            "chat",
            "--require-document-authoring",
        ],
    )

    async def invoke_spec() -> None:
        await process.spec(
            agent_name="helper",
            channel=["chat"],
            require_document_authoring=True,
        )

    asyncio.run(invoke_spec())

    assert len(printed) == 1
    spec = yaml.safe_load(printed[0])
    assert (
        spec["container"]["command"]
        == "meshagent process join --agent-name helper --channel chat --require-document-authoring"
    )


def test_process_spec_none_thread_storage_uses_single_tmp_scheme(monkeypatch) -> None:
    fake_service = _FakeService()
    printed: list[str] = []

    def fake_get_service(*, host, port):
        del host
        del port
        return fake_service

    def fake_build_process_agent(**kwargs):
        del kwargs
        return type("DummyProcessAgent", (), {})

    def capture_print(*args, **kwargs):
        del kwargs
        printed.append(" ".join(str(arg) for arg in args))

    monkeypatch.setattr(process, "get_service", fake_get_service)
    monkeypatch.setattr(
        process, "service_specs", lambda token_identity=None: [_service_spec()]
    )
    monkeypatch.setattr(process, "build_process_agent", fake_build_process_agent)
    monkeypatch.setattr(process, "print", capture_print)
    monkeypatch.setattr(
        process.sys,
        "argv",
        [
            "meshagent",
            "process",
            "spec",
            "--agent-name",
            "helper",
            "--channel",
            "chat",
            "--thread-storage",
            "none",
        ],
    )

    async def invoke_spec() -> None:
        await process.spec(
            agent_name="helper",
            channel=["chat"],
            thread_storage=["none"],
        )

    asyncio.run(invoke_spec())

    assert len(fake_service.agents) == 1
    assert fake_service.agents[0].annotations["meshagent.chatbot.thread-dir"] == (
        "tmp://agents/helper/threads"
    )


def test_process_spec_reports_invalid_model_as_usage_error() -> None:
    async def invoke_spec() -> None:
        await process.spec(
            agent_name="helper",
            channel=["chat"],
            model=["chat/gpt-5.6-sol"],
        )

    with pytest.raises(typer.BadParameter) as exc_info:
        asyncio.run(invoke_spec())

    assert str(exc_info.value) == "chat backend only supports model 'none'"


def test_process_spec_reports_invalid_backend_as_usage_error() -> None:
    async def invoke_spec() -> None:
        await process.spec(
            agent_name="helper",
            channel=["chat"],
            backend=["unknown"],
        )

    with pytest.raises(typer.BadParameter) as exc_info:
        asyncio.run(invoke_spec())

    assert (
        str(exc_info.value) == "unknown backend 'unknown'; supported: llm, codex, chat"
    )


def test_process_spec_reports_invalid_thread_storage_as_usage_error() -> None:
    async def invoke_spec() -> None:
        await process.spec(
            agent_name="helper",
            channel=["chat"],
            thread_storage=[""],
        )

    with pytest.raises(typer.BadParameter) as exc_info:
        asyncio.run(invoke_spec())

    assert str(exc_info.value) == "unsupported thread storage backend ''"


def test_chatbot_spec_defaults_dataset_namespace(monkeypatch) -> None:
    fake_service = _FakeService()
    build_calls: list[dict[str, object]] = []
    allowed_build_kwargs = set(inspect.signature(chatbot.build_chatbot).parameters)

    def fake_get_service(*, host, port):
        del host
        del port
        return fake_service

    def fake_build_chatbot(**kwargs):
        build_calls.append(kwargs)
        return type("DummyChatbot", (), {})

    def fail_build_process_agent(**kwargs):
        del kwargs
        raise AssertionError("chatbot spec should not use process builder")

    monkeypatch.setattr(chatbot, "get_service", fake_get_service)
    monkeypatch.setattr(
        chatbot, "service_specs", lambda token_identity=None: [_service_spec()]
    )
    monkeypatch.setattr(chatbot, "build_chatbot", fake_build_chatbot)
    monkeypatch.setattr(chatbot, "build_process_agent", fail_build_process_agent)
    monkeypatch.setattr(chatbot, "print", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        chatbot.sys,
        "argv",
        [
            "meshagent",
            "chatbot",
            "spec",
            "--agent-name",
            "helper",
        ],
    )

    async def invoke_spec() -> None:
        await chatbot.spec(agent_name="helper")

    root_command = TyperCommand("meshagent")
    chatbot_command = TyperCommand("chatbot")
    spec_command = TyperCommand("spec")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            chatbot_command,
            info_name="chatbot",
            parent=root_context,
        ) as chatbot_context:
            with click.Context(
                spec_command,
                info_name="spec",
                parent=chatbot_context,
            ):
                asyncio.run(invoke_spec())

    assert len(build_calls) == 1
    _assert_builder_kwargs_match_signature(
        allowed=allowed_build_kwargs,
        kwargs=build_calls[0],
    )
    assert build_calls[0]["dataset_namespace"] == [".datasets"]
    assert "mcp" not in build_calls[0]
    assert build_calls[0]["require_mcp"] is False


def test_process_join_passes_supported_builder_kwargs(monkeypatch) -> None:
    build_calls: list[dict[str, object]] = []
    allowed_build_kwargs = set(
        inspect.signature(process.build_process_agent).parameters
    )

    class _DummyAccountClient:
        async def close(self) -> None:
            return None

    async def fake_get_client():
        return _DummyAccountClient()

    async def fake_resolve_project_id(*, project_id=None):
        del project_id
        return "project-123"

    def fake_build_process_agent(**kwargs):
        build_calls.append(kwargs)
        return type("DummyProcessAgent", (), {})

    def fail_build_chatbot(**kwargs):
        del kwargs
        raise AssertionError("process join should not use chatbot builder")

    monkeypatch.setenv("MESHAGENT_TOKEN", "test-token")
    monkeypatch.setattr(process, "get_client", fake_get_client)
    monkeypatch.setattr(process, "resolve_project_id", fake_resolve_project_id)
    monkeypatch.setattr(process, "resolve_room", lambda room_name=None: room_name)
    monkeypatch.setattr(process, "build_process_agent", fake_build_process_agent)
    monkeypatch.setattr(process, "build_chatbot", fail_build_chatbot)
    monkeypatch.setattr(process, "get_deferred", lambda: True)
    monkeypatch.setattr(
        process.sys,
        "argv",
        [
            "meshagent",
            "process",
            "join",
            "--agent-name",
            "helper",
            "--room",
            "quickstart",
            "--channel",
            "chat",
            "--context-management",
            "none",
            "--compaction-threshold",
            "90000",
            "--max-output-tokens",
            "2048",
            "--reasoning-effort",
            "high",
        ],
    )

    async def invoke_join() -> None:
        await process.join(
            project_id=None,
            room="quickstart",
            agent_name="helper",
            channel=["chat"],
            thread_storage="dataset",
            context_management="none",
            compaction_threshold=90000,
            max_output_tokens=2048,
            reasoning_effort="high",
        )

    root_command = TyperCommand("meshagent")
    process_command = TyperCommand("process")
    join_command = TyperCommand("join")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            process_command,
            info_name="process",
            parent=root_context,
        ) as process_context:
            with click.Context(
                join_command,
                info_name="join",
                parent=process_context,
            ):
                asyncio.run(invoke_join())

    assert len(build_calls) == 1
    _assert_builder_kwargs_match_signature(
        allowed=allowed_build_kwargs,
        kwargs=build_calls[0],
    )
    assert build_calls[0]["channels"] == ["chat"]
    assert "local_shell" not in build_calls[0]
    assert "shell" not in build_calls[0]
    assert "script_tool" not in build_calls[0]
    assert "mcp" not in build_calls[0]
    assert build_calls[0]["require_mcp"] is False
    assert build_calls[0]["api_key"] == "test-token"
    assert build_calls[0]["thread_storage"] == "dataset"
    assert build_calls[0]["context_management"] == "none"
    assert build_calls[0]["compaction_threshold"] == 90000
    assert build_calls[0]["max_output_tokens"] == 2048
    assert build_calls[0]["reasoning_effort"] == "high"


def test_process_join_mints_participant_token_without_active_api_key(
    monkeypatch,
) -> None:
    build_calls: list[dict[str, object]] = []
    mint_calls: list[dict[str, object]] = []

    class _DummyAccountClient:
        async def close(self) -> None:
            return None

    async def fake_get_client():
        return _DummyAccountClient()

    async def fake_resolve_project_id(*, project_id=None):
        del project_id
        return "project-123"

    async def fake_mint_participant_token(**kwargs):
        mint_calls.append(kwargs)
        return "router-minted-token"

    def fake_build_process_agent(**kwargs):
        build_calls.append(kwargs)
        return type("DummyProcessAgent", (), {})

    def fail_build_chatbot(**kwargs):
        del kwargs
        raise AssertionError("process join should not use chatbot builder")

    monkeypatch.delenv("MESHAGENT_TOKEN", raising=False)
    monkeypatch.delenv("MESHAGENT_API_KEY", raising=False)
    monkeypatch.delenv("MESHAGENT_SECRET", raising=False)
    monkeypatch.setattr(process, "get_client", fake_get_client)
    monkeypatch.setattr(process, "resolve_project_id", fake_resolve_project_id)
    monkeypatch.setattr(
        process, "mint_participant_token_for_cli", fake_mint_participant_token
    )
    monkeypatch.setattr(process, "resolve_room", lambda room_name=None: room_name)
    monkeypatch.setattr(process, "build_process_agent", fake_build_process_agent)
    monkeypatch.setattr(process, "build_chatbot", fail_build_chatbot)
    monkeypatch.setattr(process, "get_deferred", lambda: True)
    monkeypatch.setattr(
        process.sys,
        "argv",
        [
            "meshagent",
            "process",
            "join",
            "--agent-name",
            "helper",
            "--room",
            "quickstart",
            "--channel",
            "chat",
        ],
    )

    async def invoke_join() -> None:
        await process.join(
            project_id=None,
            room="quickstart",
            agent_name="helper",
            channel=["chat"],
        )

    root_command = TyperCommand("meshagent")
    process_command = TyperCommand("process")
    join_command = TyperCommand("join")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            process_command,
            info_name="process",
            parent=root_context,
        ) as process_context:
            with click.Context(
                join_command,
                info_name="join",
                parent=process_context,
            ):
                asyncio.run(invoke_join())

    assert len(build_calls) == 1
    assert build_calls[0]["api_key"] == "router-minted-token"
    assert mint_calls == [
        {
            "project_id": "project-123",
            "name": "helper",
            "room_name": "quickstart",
            "role": "agent",
            "api_scope": ApiScope.agent_default(tunnels=False),
            "key": None,
        }
    ]


def test_process_join_requires_at_least_one_channel(monkeypatch) -> None:
    printed: list[str] = []
    monkeypatch.setattr(
        chatbot,
        "print",
        lambda *args, **kwargs: printed.append(" ".join(str(arg) for arg in args)),
    )

    async def invoke_join() -> None:
        await chatbot.join(
            project_id=None,
            room="quickstart",
            agent_name="helper",
            channel=[],
        )

    root_command = TyperCommand("meshagent")
    process_command = TyperCommand("process")
    join_command = TyperCommand("join")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            process_command,
            info_name="process",
            parent=root_context,
        ) as process_context:
            with click.Context(
                join_command,
                info_name="join",
                parent=process_context,
            ):
                with pytest.raises(click.exceptions.Exit) as exc_info:
                    asyncio.run(invoke_join())

    assert exc_info.value.exit_code == 1
    assert printed == [
        "[bold red]at least one channel is required for process agents[/bold red]"
    ]


def test_process_join_requires_room(monkeypatch) -> None:
    printed: list[str] = []
    monkeypatch.delenv("MESHAGENT_ROOM", raising=False)
    monkeypatch.setattr(
        process,
        "print",
        lambda *args, **kwargs: printed.append(" ".join(str(arg) for arg in args)),
    )
    monkeypatch.setattr(process, "resolve_room", lambda room_name=None: None)

    async def invoke_join() -> None:
        await process.join(
            project_id=None,
            room=None,
            agent_name="helper",
            channel=["chat"],
        )

    root_command = TyperCommand("meshagent")
    process_command = TyperCommand("process")
    join_command = TyperCommand("join")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            process_command,
            info_name="process",
            parent=root_context,
        ) as process_context:
            with click.Context(
                join_command,
                info_name="join",
                parent=process_context,
            ):
                with pytest.raises(click.exceptions.Exit) as exc_info:
                    asyncio.run(invoke_join())

    assert exc_info.value.exit_code == 1
    assert printed == [
        "[bold red]--room is required (or set MESHAGENT_ROOM)[/bold red]"
    ]


def test_process_service_requires_at_least_one_channel(monkeypatch) -> None:
    printed: list[str] = []
    monkeypatch.setattr(
        chatbot,
        "print",
        lambda *args, **kwargs: printed.append(" ".join(str(arg) for arg in args)),
    )

    async def invoke_service() -> None:
        await chatbot.service(agent_name="helper", channel=[])

    root_command = TyperCommand("meshagent")
    process_command = TyperCommand("process")
    service_command = TyperCommand("service")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            process_command,
            info_name="process",
            parent=root_context,
        ) as process_context:
            with click.Context(
                service_command,
                info_name="service",
                parent=process_context,
            ):
                with pytest.raises(click.exceptions.Exit) as exc_info:
                    asyncio.run(invoke_service())

    assert exc_info.value.exit_code == 1
    assert printed == [
        "[bold red]at least one channel is required for process agents[/bold red]"
    ]


@pytest.mark.asyncio
async def test_process_run_starts_room_agent_and_uses_ask_tui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _DummyAccountClient:
        async def close(self) -> None:
            captured["account_closed"] = True

    class _DummyParticipant:
        def get_attribute(self, name: str) -> str:
            return f"agent-{name}"

    class _DummyProtocol:
        async def wait_for_close(self) -> None:
            await asyncio.Future()

    class _DummyRoomClient:
        def __init__(self) -> None:
            self.local_participant = _DummyParticipant()
            self.protocol = _DummyProtocol()
            self.enter_calls = 0
            self.exit_calls = 0

        async def __aenter__(self):
            self.enter_calls += 1
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            del exc_type
            del exc
            del tb
            self.exit_calls += 1

    class _DummyProcessAgent:
        def __init__(self) -> None:
            self.start_calls = 0
            self.stop_calls = 0
            self.started_room = None

        async def start(self, *, room) -> None:
            self.start_calls += 1
            self.started_room = room

        async def stop(self) -> None:
            self.stop_calls += 1

    class _DummyWebSocketClientProtocol:
        def __init__(self, *, url: str, token: str) -> None:
            captured["websocket_url"] = url
            captured["websocket_token"] = token

        def create_factory(self):
            return object()

    room_client = _DummyRoomClient()
    process_agent = _DummyProcessAgent()

    async def fake_get_client():
        return _DummyAccountClient()

    async def fake_resolve_project_id(*, project_id=None):
        del project_id
        return "project-123"

    def fake_room_client(*, protocol_factory):
        captured["protocol_factory"] = protocol_factory
        return room_client

    def fake_build_runtime_agent(**kwargs):
        captured["runtime"] = kwargs["runtime"]
        captured["channels"] = kwargs["channels"]
        captured["thread_storage"] = kwargs["thread_storage"]
        return lambda: process_agent

    async def fake_run_process_run_tui(**kwargs):
        captured["process_tui_kwargs"] = kwargs

    async def fail_chat_with(**kwargs):
        del kwargs
        raise AssertionError("process run should use ask TUI, not chat_with")

    monkeypatch.setenv("MESHAGENT_TOKEN", "test-token")
    monkeypatch.setattr(process, "get_client", fake_get_client)
    monkeypatch.setattr(process, "resolve_project_id", fake_resolve_project_id)
    monkeypatch.setattr(process, "resolve_room", lambda room_name=None: room_name)
    monkeypatch.setattr(process, "RoomClient", fake_room_client)
    monkeypatch.setattr(
        process, "WebSocketClientProtocol", _DummyWebSocketClientProtocol
    )
    monkeypatch.setattr(process, "_build_runtime_agent", fake_build_runtime_agent)
    monkeypatch.setattr(process, "_run_process_run_tui", fake_run_process_run_tui)
    monkeypatch.setattr(process, "chat_with", fail_chat_with)
    monkeypatch.setattr(process, "_current_command_runtime", lambda: "process")

    await process.run(
        project_id=None,
        room="quickstart",
        agent_name="helper",
    )

    assert captured["runtime"] == "process"
    assert captured["channels"] == ["memory"]
    assert captured["thread_storage"] == ["dataset"]
    assert room_client.enter_calls == 1
    assert room_client.exit_calls == 1
    assert process_agent.start_calls == 1
    assert process_agent.stop_calls == 1
    assert process_agent.started_room is room_client
    assert captured["process_tui_kwargs"] == {
        "bot": process_agent,
        "room": room_client,
        "model": ["gpt-6.1-sol"],
        "thread_path": None,
        "thread_storage": "dataset",
        "agent_name": "helper",
        "thread_dir": "dataset://agents/helper/threads",
        "threading_mode": "default-new",
        "message": None,
        "working_dir": None,
        "turn_detection": process.DEFAULT_OPENAI_REALTIME_TURN_DETECTION,
        "realtime_protocols": process.DEFAULT_OPENAI_REALTIME_PROTOCOLS,
        "output_modalities": [],
    }
    assert captured["account_closed"] is True


@pytest.mark.asyncio
async def test_process_run_no_room_starts_local_agent_and_uses_oauth_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _DummyProcessAgent:
        def __init__(self) -> None:
            self.start_calls = 0
            self.stop_calls = 0
            self.started_room = "unset"

        async def start(self, *, room) -> None:
            self.start_calls += 1
            self.started_room = room

        async def stop(self) -> None:
            self.stop_calls += 1

    process_agent = _DummyProcessAgent()

    async def fail_get_client():
        raise AssertionError("no-room process run should not open an API client")

    async def fake_get_access_token():
        captured["oauth_requested"] = True
        return "oauth-token"

    def fail_room_client(*, protocol_factory):
        del protocol_factory
        raise AssertionError("no-room process run should not open a room client")

    def fake_build_runtime_agent(**kwargs):
        captured["client"] = kwargs["client"]
        captured["api_key"] = kwargs["api_key"]
        captured["meshagent_project_id"] = kwargs["meshagent_project_id"]
        captured["runtime"] = kwargs["runtime"]
        captured["thread_storage"] = kwargs["thread_storage"]
        captured["channels"] = kwargs["channels"]
        return lambda: process_agent

    async def fake_run_process_run_tui(**kwargs):
        captured["process_tui_kwargs"] = kwargs

    monkeypatch.delenv("MESHAGENT_TOKEN", raising=False)
    monkeypatch.setattr(process, "get_client", fail_get_client)
    monkeypatch.setattr(process.auth_async, "get_access_token", fake_get_access_token)
    monkeypatch.setattr(
        process,
        "resolve_project_id",
        lambda project_id=None: asyncio.sleep(0, "project-123"),
    )
    monkeypatch.setattr(process, "RoomClient", fail_room_client)
    monkeypatch.setattr(process, "_build_runtime_agent", fake_build_runtime_agent)
    monkeypatch.setattr(process, "_run_process_run_tui", fake_run_process_run_tui)
    monkeypatch.setattr(process, "_current_command_runtime", lambda: "process")

    await process.run(
        project_id=None,
        room=None,
        no_room=True,
        model=["openai/gpt-5.6-sol"],
        thread_storage="none",
        agent_name="helper",
        channel=["chat"],
    )

    assert captured["oauth_requested"] is True
    assert captured["client"] is None
    assert captured["api_key"] == "oauth-token"
    assert captured["meshagent_project_id"] == "project-123"
    assert captured["runtime"] == "process"
    assert captured["thread_storage"] == ["none"]
    assert captured["channels"] == ["chat"]
    assert process_agent.start_calls == 1
    assert process_agent.stop_calls == 1
    assert process_agent.started_room is None
    assert captured["process_tui_kwargs"] == {
        "bot": process_agent,
        "room": None,
        "model": ["openai/gpt-5.6-sol"],
        "thread_path": None,
        "thread_storage": "none",
        "agent_name": "helper",
        "thread_dir": "tmp://agents/helper/threads",
        "threading_mode": "default-new",
        "message": None,
        "working_dir": None,
        "turn_detection": process.DEFAULT_OPENAI_REALTIME_TURN_DETECTION,
        "realtime_protocols": process.DEFAULT_OPENAI_REALTIME_PROTOCOLS,
        "output_modalities": [],
    }


@pytest.mark.asyncio
async def test_process_run_no_room_defaults_to_memory_channel_and_ephemeral_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _DummyProcessAgent:
        async def start(self, *, room) -> None:
            captured["started_room"] = room

        async def stop(self) -> None:
            captured["stopped"] = True

    async def fake_get_access_token():
        return "oauth-token"

    def fake_build_runtime_agent(**kwargs):
        captured["channels"] = kwargs["channels"]
        captured["thread_storage"] = kwargs["thread_storage"]
        captured["meshagent_project_id"] = kwargs["meshagent_project_id"]
        captured["thread_dir"] = kwargs["thread_dir"]
        return _DummyProcessAgent

    async def fake_run_process_run_tui(**kwargs):
        captured["process_tui_kwargs"] = kwargs

    monkeypatch.delenv("MESHAGENT_TOKEN", raising=False)
    monkeypatch.setattr(process.auth_async, "get_access_token", fake_get_access_token)
    monkeypatch.setattr(
        process,
        "resolve_project_id",
        lambda project_id=None: asyncio.sleep(0, "project-123"),
    )
    monkeypatch.setattr(process, "_build_runtime_agent", fake_build_runtime_agent)
    monkeypatch.setattr(process, "_run_process_run_tui", fake_run_process_run_tui)
    monkeypatch.setattr(process, "_current_command_runtime", lambda: "process")

    await process.run(
        project_id=None,
        room=None,
        no_room=True,
        model=["openai/gpt-5.6-sol"],
        agent_name="helper",
    )

    assert captured["channels"] == ["memory"]
    assert captured["thread_storage"] == ["none"]
    assert captured["meshagent_project_id"] == "project-123"
    assert captured["thread_dir"] == "tmp://agents/helper/threads"
    assert captured["started_room"] is None
    assert captured["stopped"] is True
    assert captured["process_tui_kwargs"]["room"] is None
    assert captured["process_tui_kwargs"]["thread_storage"] == "none"
    assert captured["process_tui_kwargs"]["thread_dir"] == "tmp://agents/helper/threads"


@pytest.mark.asyncio
async def test_process_run_no_room_allows_codex_storage_without_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _DummyProcessAgent:
        async def start(self, *, room) -> None:
            captured["started_room"] = room

        async def stop(self) -> None:
            captured["stopped"] = True

    async def fake_get_access_token():
        captured["oauth_requested"] = True
        return None

    def fake_build_runtime_agent(**kwargs):
        captured["client"] = kwargs["client"]
        captured["api_key"] = kwargs["api_key"]
        captured["thread_storage"] = kwargs["thread_storage"]
        return _DummyProcessAgent

    async def fake_run_process_run_tui(**kwargs):
        captured["process_tui_kwargs"] = kwargs

    monkeypatch.delenv("MESHAGENT_TOKEN", raising=False)
    monkeypatch.setattr(process.auth_async, "get_access_token", fake_get_access_token)
    monkeypatch.setattr(process, "_build_runtime_agent", fake_build_runtime_agent)
    monkeypatch.setattr(process, "_run_process_run_tui", fake_run_process_run_tui)
    monkeypatch.setattr(process, "_current_command_runtime", lambda: "process")

    await process.run(
        project_id=None,
        room=None,
        no_room=True,
        model=["codex/gpt-5.6-sol"],
        thread_storage="codex",
        agent_name="helper",
        channel=["chat"],
    )

    assert captured["oauth_requested"] is True
    assert captured["client"] is None
    assert captured["api_key"] is None
    assert captured["thread_storage"] == ["codex"]
    assert captured["started_room"] is None
    assert captured["stopped"] is True


@pytest.mark.asyncio
async def test_process_run_no_room_rejects_room_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    printed: list[str] = []
    monkeypatch.setattr(
        process,
        "print",
        lambda *args, **kwargs: printed.append(" ".join(str(arg) for arg in args)),
    )

    async def fail_get_client():
        raise AssertionError("process run should fail before opening an API client")

    monkeypatch.setattr(process, "get_client", fail_get_client)
    monkeypatch.setattr(process, "_current_command_runtime", lambda: "process")

    with pytest.raises(click.exceptions.Exit) as exc_info:
        await process.run(
            project_id=None,
            room=None,
            no_room=True,
            model=["codex/gpt-5.6-sol"],
            thread_storage="dataset",
            agent_name="helper",
            channel=["chat"],
        )

    assert exc_info.value.exit_code == 1
    assert printed == [
        "[bold red]--no-room cannot be used because these options require a room: "
        "--thread-storage=dataset[/bold red]"
    ]


@pytest.mark.asyncio
async def test_process_threads_codex_does_not_require_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    page = ThreadListPage(
        threads=[
            ThreadListEntry(
                name="Thread",
                path="codex-thread-1",
                created_at="2026-01-01T00:00:00Z",
                modified_at="2026-01-02T00:00:00Z",
            )
        ],
        total=1,
        offset=0,
        limit=20,
    )

    async def fake_list_codex_threads(**kwargs):
        captured["list_kwargs"] = kwargs
        return page

    async def fail_get_client():
        raise AssertionError("codex thread listing should not open a room client")

    monkeypatch.setattr(process, "_list_codex_threads", fake_list_codex_threads)
    monkeypatch.setattr(process, "get_client", fail_get_client)
    monkeypatch.setattr(process, "_current_command_runtime", lambda: "process")
    monkeypatch.setattr(
        process,
        "print_thread_list",
        lambda **kwargs: captured.update({"print_kwargs": kwargs}),
    )

    await process.list_threads_command(
        project_id=None,
        room=None,
        agent_name=None,
        thread_dir=None,
        thread_storage="codex",
        limit=20,
        offset=0,
        output="text",
    )

    assert captured["list_kwargs"] == {"limit": 20, "offset": 0}
    assert captured["print_kwargs"] == {
        "page": page,
        "title": "Codex threads",
        "output": "text",
    }


@pytest.mark.asyncio
async def test_process_messages_codex_does_not_require_room(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def fake_load_codex_thread_agent_messages(**kwargs):
        captured["load_kwargs"] = kwargs
        return []

    async def fail_get_client():
        raise AssertionError("codex message listing should not open a room client")

    monkeypatch.setattr(
        process,
        "_load_codex_thread_agent_messages",
        fake_load_codex_thread_agent_messages,
    )
    monkeypatch.setattr(process, "get_client", fail_get_client)
    monkeypatch.setattr(
        process,
        "print_thread_messages",
        lambda **kwargs: captured.update({"print_kwargs": kwargs}),
    )

    await process.list_messages_command(
        project_id=None,
        room=None,
        agent_name="codex",
        thread_dir=None,
        thread_storage="codex",
        thread_id="codex-thread-1",
        output="json",
    )

    assert captured["load_kwargs"] == {"thread_id": "codex-thread-1"}
    assert captured["print_kwargs"] == {"messages": [], "output": "json"}


def test_process_messages_relative_thread_id_uses_agent_thread_dir() -> None:
    assert (
        process._resolve_process_inspect_thread_path(
            thread_id="abc123",
            agent_name="helper",
            thread_dir=None,
            thread_storage="dataset",
        )
        == "dataset://agents/helper/threads/abc123"
    )


@pytest.mark.asyncio
async def test_process_run_no_room_rejects_room_tools(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    printed: list[str] = []
    monkeypatch.setattr(
        process,
        "print",
        lambda *args, **kwargs: printed.append(" ".join(str(arg) for arg in args)),
    )
    monkeypatch.setattr(process, "_current_command_runtime", lambda: "process")

    with pytest.raises(click.exceptions.Exit) as exc_info:
        await process.run(
            project_id=None,
            room=None,
            no_room=True,
            model=["codex/gpt-5.6-sol"],
            thread_storage="codex",
            agent_name="helper",
            channel=["chat"],
            storage=True,
        )

    assert exc_info.value.exit_code == 1
    assert printed == [
        "[bold red]--no-room cannot be used because these options require a room: "
        "--storage[/bold red]"
    ]


@pytest.mark.asyncio
async def test_process_run_no_room_rejects_image_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    printed: list[str] = []
    monkeypatch.setattr(
        process,
        "print",
        lambda *args, **kwargs: printed.append(" ".join(str(arg) for arg in args)),
    )
    monkeypatch.setattr(process, "_current_command_runtime", lambda: "process")

    with pytest.raises(click.exceptions.Exit) as exc_info:
        await process.run(
            project_id=None,
            room=None,
            no_room=True,
            model=["gpt-5.6-sol"],
            thread_storage="none",
            agent_name="helper",
            channel=["chat"],
            image_generation="gpt-image-2",
        )

    assert exc_info.value.exit_code == 1
    assert printed == [
        "[bold red]--no-room cannot be used because these options require a room: "
        "--image-generation[/bold red]"
    ]


def test_process_run_thread_id_uses_dataset_scheme_for_dataset_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(process.uuid, "uuid4", lambda: "fixed-id")

    assert (
        process._process_run_thread_id(
            thread_path=None,
            thread_storage="dataset",
            agent_name=None,
            thread_dir=None,
        )
        == "dataset://process-run/fixed-id"
    )
    assert (
        process._process_run_thread_id(
            thread_path="/threads/custom",
            thread_storage="dataset",
            agent_name=None,
            thread_dir=None,
        )
        == "dataset://threads/custom"
    )
    assert (
        process._process_run_thread_id(
            thread_path="dataset://threads/custom",
            thread_storage="dataset",
            agent_name=None,
            thread_dir=None,
        )
        == "dataset://threads/custom"
    )
    assert (
        process._process_run_thread_id(
            thread_path=None,
            thread_storage="dataset",
            agent_name="helper",
            thread_dir="threads/custom",
        )
        == "dataset://threads/custom/main"
    )
    assert (
        process._process_run_thread_id(
            thread_path=None,
            thread_storage="dataset",
            agent_name="helper",
            thread_dir="dataset://agents/helper/threads",
        )
        == "dataset://agents/helper/threads/main"
    )
    assert (
        process._process_run_thread_id(
            thread_path=None,
            thread_storage="dataset",
            agent_name="helper",
            thread_dir=None,
        )
        == "dataset://.threads/helper/main"
    )
    assert (
        process._process_run_thread_id(
            thread_path=None,
            thread_storage="dataset",
            agent_name="helper",
            thread_dir="threads/custom",
            threading_mode="default-new",
        )
        == "dataset://threads/custom/fixed-id"
    )
    assert (
        process._process_run_thread_id(
            thread_path=None,
            thread_storage="none",
            agent_name="helper",
            thread_dir="threads/custom",
        )
        == "tmp://threads/custom/main"
    )


def test_process_thread_storage_options_preserve_first_backend_as_default() -> None:
    assert process._normalize_thread_storage_backends(["none", "dataset"]) == [
        "none",
        "dataset",
    ]


def test_process_thread_storage_defaults_to_dataset() -> None:
    assert process._normalize_thread_storage_backends(None) == ["dataset"]


def test_process_thread_dir_is_normalized_per_storage_backend() -> None:
    assert (
        process._thread_dir_for_storage_backend(
            thread_dir="/agents/helper/threads",
            thread_storage="dataset",
        )
        == "dataset://agents/helper/threads"
    )
    assert (
        process._thread_dir_for_storage_backend(
            thread_dir="/agents/helper/threads",
            thread_storage="none",
        )
        == "tmp://agents/helper/threads"
    )


@pytest.mark.asyncio
async def test_process_run_tui_reuses_ask_tui(monkeypatch: pytest.MonkeyPatch) -> None:
    from meshagent.cli import ask as ask_module

    captured: dict[str, object] = {}

    class _DummySupervisor:
        def __init__(self) -> None:
            self.subscribed_queue = None
            self.unsubscribed_queue = None
            self.sent_messages: list[Message] = []
            self.processes: list[object] = []

        def subscribe_local_events(self):
            self.subscribed_queue = asyncio.Queue()
            return self.subscribed_queue

        def unsubscribe_local_events(self, queue) -> None:
            self.unsubscribed_queue = queue

        def send(self, message: Message) -> None:
            self.sent_messages.append(message)
            if isinstance(message.data, OpenThread):
                assert message.data.load is True
                self.subscribed_queue.put_nowait(
                    Message(
                        data=ThreadLoaded(
                            type=AGENT_EVENT_THREAD_LOADED,
                            thread_id=message.data.thread_id,
                            source_message_id=message.data.message_id,
                        )
                    )
                )

        async def route(self, message: Message) -> None:
            self.sent_messages.append(message)

    class _DummyBot:
        def __init__(self) -> None:
            self._supervisor = _DummySupervisor()

    async def fake_run_ask_tui(**kwargs):
        captured.update(kwargs)
        captured["image_dataset_client"] = kwargs["image_dataset_client"]

    bot = _DummyBot()
    room = type("Room", (), {"datasets": object()})()
    monkeypatch.setattr(ask_module, "_run_ask_tui", fake_run_ask_tui)

    await process._run_process_run_tui(
        bot=bot,
        room=room,
        model=["gpt-realtime", "gpt-5.4"],
        thread_path="dataset://threads/process-run",
        thread_storage="dataset",
        agent_name="helper",
        thread_dir=None,
        threading_mode="none",
        message=None,
        working_dir="/tmp",
    )

    assert captured["model"] == "llm/openai-realtime/gpt-realtime"
    assert captured["title"] == "meshagent process run"
    assert captured["command_handler"] is not None
    assert captured["model_label_provider"]() == "llm/openai-realtime/gpt-realtime"
    assert isinstance(captured["image_dataset_client"], process.ImageDatasetClient)
    assert captured["image_dataset_client"].client is room.datasets
    command_options = captured["command_options_provider"]("/model")
    assert [option.command for option in command_options] == [
        "/model llm/openai-realtime/gpt-realtime",
        "/model llm/openai/gpt-5.4",
    ]
    loaded_command_options = await captured["command_options_loader"]("/model")
    assert [option.command for option in loaded_command_options] == [
        "/model llm/openai-realtime/gpt-realtime",
        "/model llm/openai/gpt-5.4",
    ]
    modality_options = captured["command_options_provider"]("/output")
    assert [option.command for option in modality_options] == [
        "/output text",
        "/output audio",
    ]
    assert command_options[0].active is True
    assert isinstance(captured["session"], process.ChatThreadSession)
    assert captured["current_working_directory"] == "/tmp"
    assert bot._supervisor.unsubscribed_queue is bot._supervisor.subscribed_queue


@pytest.mark.asyncio
async def test_process_run_tui_sends_selected_backend_for_mixed_backends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meshagent.cli import ask as ask_module

    class _DummySupervisor:
        def __init__(self) -> None:
            self.events: asyncio.Queue[Message] = asyncio.Queue()
            self.sent_messages: list[Message] = []
            self.processes: list[object] = []

        def subscribe_local_events(self):
            return self.events

        def unsubscribe_local_events(self, queue) -> None:
            del queue

        def send(self, message: Message) -> None:
            self.sent_messages.append(message)
            if isinstance(message.data, OpenThread):
                assert message.data.load is True
                self.events.put_nowait(
                    Message(
                        data=ThreadLoaded(
                            type=AGENT_EVENT_THREAD_LOADED,
                            thread_id=message.data.thread_id,
                            source_message_id=message.data.message_id,
                        )
                    )
                )

        async def route(self, message: Message) -> None:
            self.sent_messages.append(message)

    class _DummyBot:
        def __init__(self) -> None:
            self._supervisor = _DummySupervisor()

    async def fake_run_ask_tui(**kwargs):
        assert kwargs["model"] == "llm/openai/gpt-5.6-sol"
        await kwargs["session"].send_text(text="hi")

    bot = _DummyBot()
    monkeypatch.setattr(ask_module, "_run_ask_tui", fake_run_ask_tui)

    await process._run_process_run_tui(
        bot=bot,
        room=None,
        model=["openai/gpt-5.6-sol", "codex/gpt-5.6-sol"],
        thread_path="/threads/process-run.thread",
        thread_storage="dataset",
        agent_name="helper",
        thread_dir=None,
        threading_mode="none",
        message=None,
        working_dir="/tmp",
    )

    turn_start = next(
        message.data
        for message in bot._supervisor.sent_messages
        if isinstance(message.data, TurnStart)
    )
    assert turn_start.backend == "llm"
    assert turn_start.provider == "openai"
    assert turn_start.model == "gpt-5.6-sol"


@pytest.mark.asyncio
async def test_process_run_tui_closes_local_events_after_supervisor_detaches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meshagent.cli import ask as ask_module

    class _DummySupervisor:
        def __init__(self) -> None:
            self.subscribed_queue = None
            self.unsubscribed_queue = None
            self.processes: list[object] = []

        def subscribe_local_events(self):
            self.subscribed_queue = asyncio.Queue()
            return self.subscribed_queue

        def unsubscribe_local_events(self, queue) -> None:
            self.unsubscribed_queue = queue

        def send(self, message: Message) -> None:
            if isinstance(message.data, OpenThread):
                assert message.data.load is True
                self.subscribed_queue.put_nowait(
                    Message(
                        data=ThreadLoaded(
                            type=AGENT_EVENT_THREAD_LOADED,
                            thread_id=message.data.thread_id,
                            source_message_id=message.data.message_id,
                        )
                    )
                )

        async def route(self, message: Message) -> None:
            del message

    class _DummyBot:
        def __init__(self) -> None:
            self._supervisor = _DummySupervisor()

    bot = _DummyBot()
    supervisor = bot._supervisor

    async def fake_run_ask_tui(**kwargs):
        del kwargs
        bot._supervisor = None

    monkeypatch.setattr(ask_module, "_run_ask_tui", fake_run_ask_tui)

    await process._run_process_run_tui(
        bot=bot,
        model="gpt-5.6-sol",
        thread_path="dataset://threads/process-run",
        thread_storage="dataset",
        agent_name="helper",
        thread_dir=None,
        threading_mode="none",
        message=None,
        working_dir="/tmp",
    )

    assert supervisor.unsubscribed_queue is supervisor.subscribed_queue


@pytest.mark.asyncio
async def test_process_model_command_lists_and_changes_models() -> None:
    class _FakeModelSession:
        def __init__(self) -> None:
            self.current_model = AgentModelChanged(
                type=process.AGENT_EVENT_MODEL_CHANGED,
                thread_id="/threads/process-run.thread",
                backend="llm",
                provider="openai-realtime",
                model="gpt-realtime",
            )
            self.changes: list[tuple[str | None, str | None]] = []
            self.models_response: ModelsResponse | None = None
            self.output_modalities: tuple[Literal["text", "audio"], ...] = ("text",)
            self.new_thread_calls = 0

        @property
        def thread_id(self) -> str:
            return "/threads/process-run.thread"

        async def request_models(self) -> ModelsResponse:
            self.models_response = ModelsResponse(
                type=process.AGENT_MESSAGE_MODELS_RESPONSE,
                source_message_id="models-request",
                providers=[
                    AgentProviderInfo(
                        name="openai-realtime",
                        friendly_name="OpenAI Realtime",
                        backend="llm",
                        default_model="gpt-realtime",
                        models=[
                            AgentModelInfo(
                                name="gpt-realtime",
                                friendly_name="GPT Realtime",
                                modalities=["text", "audio"],
                            )
                        ],
                    ),
                    AgentProviderInfo(
                        name="openai",
                        friendly_name="OpenAI",
                        backend="llm",
                        default_model="gpt-5.4",
                        models=[
                            AgentModelInfo(name="gpt-5.4"),
                            AgentModelInfo(name="gpt-5.6-sol"),
                        ],
                    ),
                ],
            )
            return self.models_response

        def select_model(self, model: AgentModelChanged) -> None:
            self.current_model = model

        def set_output_modalities(
            self, output_modalities: tuple[Literal["text", "audio"], ...]
        ) -> None:
            self.output_modalities = output_modalities

        def toggle_output_modalities(self) -> tuple[Literal["text", "audio"], ...]:
            self.output_modalities = (
                ("audio",) if self.output_modalities == ("text",) else ("text",)
            )
            return self.output_modalities

        async def new_thread(self) -> None:
            self.new_thread_calls += 1

        async def change_model(
            self,
            *,
            backend: str | None,
            provider: str | None,
            model: str | None,
        ) -> AgentModelChanged:
            del backend
            self.changes.append((provider, model))
            return AgentModelChanged(
                type=process.AGENT_EVENT_MODEL_CHANGED,
                thread_id="/threads/process-run.thread",
                backend="llm",
                provider=provider or "openai",
                model=model or "gpt-5.4",
            )

    session = _FakeModelSession()

    model_list = await process._handle_process_model_command("/model", session=session)
    assert model_list is not None
    assert "* llm/openai-realtime/gpt-realtime" in model_list
    assert "  llm/openai/gpt-5.4" in model_list

    provider_list = await process._handle_process_model_command(
        "/provider",
        session=session,
    )
    assert provider_list is not None
    assert "* llm/openai-realtime" in provider_list
    assert "  llm/openai" in provider_list

    changed = await process._handle_process_model_command(
        "/model llm/openai/gpt-5.4",
        session=session,
    )
    assert changed == "Using llm/openai/gpt-5.4"
    assert session.current_model.provider == "openai"
    assert session.current_model.model == "gpt-5.4"
    assert session.changes == []

    changed = await process._handle_process_model_command(
        "/provider openai-realtime",
        session=session,
    )
    assert changed == "Using llm/openai-realtime/gpt-realtime"
    assert session.current_model.provider == "openai-realtime"
    assert session.current_model.model == "gpt-realtime"
    assert session.changes == []

    changed = await process._handle_process_model_command(
        "/output audio",
        session=session,
    )
    assert changed == "Using audio responses"
    assert session.output_modalities == ("audio",)

    changed = await process._handle_process_model_command(
        "/output text,audio",
        session=session,
    )
    assert changed == "Usage: /output [text|audio]"
    assert session.output_modalities == ("audio",)

    changed = await process._handle_process_model_command(
        "/model openai/gpt-5.4",
        session=session,
    )
    assert changed == "Using llm/openai/gpt-5.4"
    changed = await process._handle_process_model_command(
        "/output audio",
        session=session,
    )
    assert changed == "llm/openai/gpt-5.4 does not support audio responses"

    changed = await process._handle_process_model_command("/new", session=session)
    assert changed == "New thread"
    assert session.new_thread_calls == 1


@pytest.mark.asyncio
async def test_process_run_tui_loads_existing_thread_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meshagent.cli import ask as ask_module

    captured: dict[str, object] = {}

    class _DummySupervisor:
        def __init__(self) -> None:
            self.events: asyncio.Queue[Message] = asyncio.Queue()
            self.sent_messages: list[Message] = []
            self.processes: list[object] = []

        def subscribe_local_events(self):
            return self.events

        def unsubscribe_local_events(self, queue) -> None:
            assert queue is self.events

        def send(self, message: Message) -> None:
            self.sent_messages.append(message)
            if not isinstance(message.data, OpenThread):
                return
            assert message.data.load is True
            self.events.put_nowait(
                Message(
                    data=TurnStart(
                        type=AGENT_MESSAGE_TURN_START,
                        thread_id="dataset://threads/process-run",
                        message_id="existing-1",
                        content=[AgentTextContent(type="text", text="existing prompt")],
                        sender_name="alex",
                    )
                )
            )
            self.events.put_nowait(
                Message(
                    data=AgentTextContentDelta(
                        type=AGENT_EVENT_TEXT_CONTENT_DELTA,
                        thread_id="dataset://threads/process-run",
                        message_id="existing-2",
                        turn_id="turn-existing",
                        item_id="existing-2",
                        text="existing answer",
                        sender_name="helper",
                    )
                )
            )
            self.events.put_nowait(
                Message(
                    data=ThreadLoaded(
                        type=AGENT_EVENT_THREAD_LOADED,
                        thread_id=message.data.thread_id,
                        source_message_id=message.data.message_id,
                    )
                )
            )

        async def route(self, message: Message) -> None:
            self.send(message)

    class _DummyBot:
        def __init__(self) -> None:
            self._supervisor = _DummySupervisor()

    async def fake_run_ask_tui(**kwargs):
        captured["messages"] = kwargs["session"].messages

    monkeypatch.setattr(ask_module, "_run_ask_tui", fake_run_ask_tui)

    bot = _DummyBot()
    await process._run_process_run_tui(
        bot=bot,
        model="gpt-5.6-sol",
        thread_path="dataset://threads/process-run",
        thread_storage="dataset",
        agent_name="helper",
        thread_dir=None,
        threading_mode="none",
        message=None,
        working_dir="/tmp",
    )

    assert len(captured["messages"]) == 2
    turn_start = captured["messages"][0]
    assert isinstance(turn_start, TurnStart)
    assert turn_start.thread_id == "dataset://threads/process-run"
    assert turn_start.message_id == "existing-1"
    assert turn_start.content == [AgentTextContent(type="text", text="existing prompt")]
    assert turn_start.sender_name == "alex"

    text_delta = captured["messages"][1]
    assert isinstance(text_delta, AgentTextContentDelta)
    assert text_delta.thread_id == "dataset://threads/process-run"
    assert text_delta.message_id == "existing-2"
    assert text_delta.turn_id == "turn-existing"
    assert text_delta.item_id == "existing-2"
    assert text_delta.text == "existing answer"
    assert text_delta.sender_name == "helper"
    open_thread = next(
        message.data
        for message in bot._supervisor.sent_messages
        if isinstance(message.data, OpenThread)
    )
    assert open_thread.load is True


@pytest.mark.asyncio
async def test_process_run_tui_default_new_does_not_open_implicit_thread_on_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meshagent.cli import ask as ask_module

    captured: dict[str, object] = {}

    class _DummySupervisor:
        def __init__(self) -> None:
            self.events: asyncio.Queue[Message] = asyncio.Queue()
            self.routed_messages: list[Message] = []

        def subscribe_local_events(self):
            return self.events

        def unsubscribe_local_events(self, queue) -> None:
            assert queue is self.events

        def send(self, message: Message) -> None:
            del message

        async def route(self, message: Message) -> None:
            self.routed_messages.append(message)

    class _DummyBot:
        def __init__(self) -> None:
            self._supervisor = _DummySupervisor()

    bot = _DummyBot()

    async def fake_run_ask_tui(**kwargs):
        captured["messages"] = kwargs["session"].messages

    monkeypatch.setattr(ask_module, "_run_ask_tui", fake_run_ask_tui)

    await process._run_process_run_tui(
        bot=bot,
        model="gpt-5.6-sol",
        thread_path=None,
        thread_storage="dataset",
        agent_name="helper",
        thread_dir="shelltest",
        threading_mode="default-new",
        message=None,
        working_dir="/tmp",
    )

    assert captured["messages"] == ()
    assert bot._supervisor.routed_messages == []


@pytest.mark.asyncio
async def test_process_run_direct_session_uses_thread_status_messages() -> None:
    class _DummySupervisor:
        def __init__(self) -> None:
            self.events: asyncio.Queue[Message] = asyncio.Queue()
            self.sent_messages: list[Message] = []
            self.processes = []

        def subscribe_local_events(self):
            return self.events

        def unsubscribe_local_events(self, queue) -> None:
            assert queue is self.events

        def send(self, message: Message) -> None:
            self.sent_messages.append(message)
            if isinstance(message.data, TurnStart):
                self.events.put_nowait(
                    Message(
                        data=AgentThreadStatus(
                            type=AGENT_EVENT_THREAD_STATUS,
                            thread_id=message.data.thread_id,
                            status="Planning",
                        )
                    )
                )
                self.events.put_nowait(
                    Message(
                        data=TurnStarted(
                            type=AGENT_EVENT_TURN_STARTED,
                            thread_id=message.data.thread_id,
                            turn_id="turn-1",
                            source_message_id=message.data.message_id,
                        )
                    )
                )
                self.events.put_nowait(
                    Message(
                        data=AgentThreadStatus(
                            type=AGENT_EVENT_THREAD_STATUS,
                            thread_id=message.data.thread_id,
                            turn_id="turn-1",
                            status="Running tools",
                        )
                    )
                )
                self.events.put_nowait(
                    Message(
                        data=AgentTextContentDelta(
                            type=AGENT_EVENT_TEXT_CONTENT_DELTA,
                            thread_id=message.data.thread_id,
                            turn_id="turn-1",
                            item_id="text-1",
                            text="local response",
                        )
                    )
                )
                self.events.put_nowait(
                    Message(
                        data=TurnEnded(
                            type=AGENT_EVENT_TURN_ENDED,
                            thread_id=message.data.thread_id,
                            turn_id="turn-1",
                            error=None,
                        )
                    )
                )

        async def route(self, message: Message) -> None:
            self.send(message)

    supervisor = _DummySupervisor()
    events = supervisor.subscribe_local_events()
    client = process.LocalChatClient(
        thread_path="/threads/process-run.thread",
        send_message=supervisor.send,
        events=events,
        on_close=lambda: supervisor.unsubscribe_local_events(events),
    )
    session = client.thread_session
    statuses: list[str | None] = []

    def _on_message(message) -> None:
        if isinstance(message, AgentThreadStatus):
            statuses.append(message.status)

    try:
        await client.start()
        result = await session.ask(prompt="hello local", on_message=_on_message)
    finally:
        await session.close(close_client=False)
        await client.close()

    assert result == "local response"
    assert statuses == ["Working", "Planning", "Running tools", None]


@pytest.mark.asyncio
async def test_process_run_direct_session_ignores_stale_turn_end_before_started() -> (
    None
):
    class _DummySupervisor:
        def __init__(self) -> None:
            self.events: asyncio.Queue[Message] = asyncio.Queue()
            self.sent_messages: list[Message] = []
            self.processes = []

        def subscribe_local_events(self):
            return self.events

        def unsubscribe_local_events(self, queue) -> None:
            assert queue is self.events

        def send(self, message: Message) -> None:
            self.sent_messages.append(message)
            if not isinstance(message.data, TurnStart):
                return
            self.events.put_nowait(
                Message(
                    data=TurnEnded(
                        type=AGENT_EVENT_TURN_ENDED,
                        thread_id=message.data.thread_id,
                        turn_id="stale-turn",
                        error=None,
                    )
                )
            )
            self.events.put_nowait(
                Message(
                    data=TurnStartAccepted(
                        type=AGENT_EVENT_TURN_START_ACCEPTED,
                        thread_id=message.data.thread_id,
                        turn_id="turn-2",
                        source_message_id=message.data.message_id,
                    )
                )
            )
            self.events.put_nowait(
                Message(
                    data=AgentTextContentDelta(
                        type=AGENT_EVENT_TEXT_CONTENT_DELTA,
                        thread_id=message.data.thread_id,
                        turn_id="turn-2",
                        item_id="text-2",
                        text="second response",
                    )
                )
            )
            self.events.put_nowait(
                Message(
                    data=TurnStarted(
                        type=AGENT_EVENT_TURN_STARTED,
                        thread_id=message.data.thread_id,
                        turn_id="turn-2",
                        source_message_id=message.data.message_id,
                    )
                )
            )
            self.events.put_nowait(
                Message(
                    data=TurnEnded(
                        type=AGENT_EVENT_TURN_ENDED,
                        thread_id=message.data.thread_id,
                        turn_id="turn-2",
                        error=None,
                    )
                )
            )

        async def route(self, message: Message) -> None:
            self.send(message)

    supervisor = _DummySupervisor()
    events = supervisor.subscribe_local_events()
    client = process.LocalChatClient(
        thread_path="/threads/process-run.thread",
        send_message=supervisor.send,
        events=events,
        on_close=lambda: supervisor.unsubscribe_local_events(events),
    )
    session = client.thread_session
    messages: list[AgentMessage] = []

    try:
        await client.start()
        result = await session.ask(prompt="second", on_message=messages.append)
    finally:
        await session.close(close_client=False)
        await client.close()

    assert result == "second response"
    assert any(
        isinstance(message, AgentTextContentDelta) and message.text == "second response"
        for message in messages
    )


@pytest.mark.asyncio
async def test_process_use_routes_to_chat_channel_ask_tui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _DummyAccountClient:
        async def close(self) -> None:
            captured["account_closed"] = True

    async def fake_get_client():
        return _DummyAccountClient()

    async def fake_resolve_project_id(*, project_id=None):
        del project_id
        return "project-123"

    async def fake_run_process_use_tui(**kwargs):
        captured["process_use_kwargs"] = kwargs

    async def fail_chat_with(**kwargs):
        del kwargs
        raise AssertionError("process use should not use chatbot chat_with")

    monkeypatch.setattr(process, "get_client", fake_get_client)
    monkeypatch.setattr(process, "resolve_project_id", fake_resolve_project_id)
    monkeypatch.setattr(process, "resolve_room", lambda room_name=None: room_name)
    monkeypatch.setattr(process, "_run_process_use_tui", fake_run_process_use_tui)
    monkeypatch.setattr(process, "chat_with", fail_chat_with)

    root_command = TyperCommand("meshagent")
    process_command = TyperCommand("process")
    use_command = TyperCommand("use")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            process_command,
            info_name="process",
            parent=root_context,
        ) as process_context:
            with click.Context(
                use_command,
                info_name="use",
                parent=process_context,
            ):
                await process.use(
                    project_id=None,
                    room="quickstart",
                    agent_name="remote-helper",
                    thread_path="/threads/remote.thread",
                    message=None,
                )

    assert captured["process_use_kwargs"] == {
        "account_client": captured["process_use_kwargs"]["account_client"],
        "project_id": "project-123",
        "room": "quickstart",
        "agent_name": "remote-helper",
        "thread_path": "/threads/remote.thread",
        "message": None,
        "websocket_url": None,
        "user": "you",
        "websocket_auth": "iap",
        "iap_token": None,
    }
    assert captured["account_closed"] is True


@pytest.mark.asyncio
async def test_process_use_routes_to_websocket_with_none_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def fail_get_client():
        raise AssertionError("websocket process use should not open an API client")

    async def fake_run_process_use_tui(**kwargs):
        captured["process_use_kwargs"] = kwargs

    monkeypatch.setattr(process, "get_client", fail_get_client)
    monkeypatch.setattr(process, "resolve_room", lambda room_name=None: room_name)
    monkeypatch.setattr(process, "_run_process_use_tui", fake_run_process_use_tui)

    root_command = TyperCommand("meshagent")
    process_command = TyperCommand("process")
    use_command = TyperCommand("use")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            process_command,
            info_name="process",
            parent=root_context,
        ) as process_context:
            with click.Context(
                use_command,
                info_name="use",
                parent=process_context,
            ):
                await process.use(
                    project_id=None,
                    room="quickstart",
                    agent_name="remote-helper",
                    thread_path="/threads/remote.thread",
                    message=None,
                    websocket_url="ws://127.0.0.1:8080/",
                    user="caller",
                    websocket_auth="none",
                )

    assert captured["process_use_kwargs"] == {
        "account_client": None,
        "project_id": "",
        "room": "quickstart",
        "agent_name": "remote-helper",
        "thread_path": "/threads/remote.thread",
        "message": None,
        "websocket_url": "ws://127.0.0.1:8080/",
        "user": "caller",
        "websocket_auth": "none",
        "iap_token": None,
    }


@pytest.mark.asyncio
async def test_process_use_routes_to_websocket_with_iap_cookie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _Connection:
        jwt = "room-connect-jwt"

    class _DummyAccountClient:
        async def connect_room(self, *, project_id: str, room: str):
            captured["connect_project_id"] = project_id
            captured["connect_room"] = room
            return _Connection()

        async def close(self) -> None:
            captured["account_closed"] = True

    async def fake_get_client():
        return _DummyAccountClient()

    async def fake_resolve_project_id(*, project_id=None):
        del project_id
        return "project-123"

    async def fake_run_process_use_tui(**kwargs):
        captured["process_use_kwargs"] = kwargs

    monkeypatch.setattr(process, "get_client", fake_get_client)
    monkeypatch.setattr(process, "resolve_project_id", fake_resolve_project_id)
    monkeypatch.setattr(process, "resolve_room", lambda room_name=None: room_name)
    monkeypatch.setattr(process, "_run_process_use_tui", fake_run_process_use_tui)

    root_command = TyperCommand("meshagent")
    process_command = TyperCommand("process")
    use_command = TyperCommand("use")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            process_command,
            info_name="process",
            parent=root_context,
        ) as process_context:
            with click.Context(
                use_command,
                info_name="use",
                parent=process_context,
            ):
                await process.use(
                    project_id=None,
                    room="quickstart",
                    agent_name="remote-helper",
                    thread_path="/threads/remote.thread",
                    message=None,
                    websocket_url="wss://agent.example.com/",
                    user="caller",
                )

    assert captured["connect_project_id"] == "project-123"
    assert captured["connect_room"] == "quickstart"
    assert captured["process_use_kwargs"] == {
        "account_client": captured["process_use_kwargs"]["account_client"],
        "project_id": "project-123",
        "room": "quickstart",
        "agent_name": "remote-helper",
        "thread_path": "/threads/remote.thread",
        "message": None,
        "websocket_url": "wss://agent.example.com/",
        "user": "caller",
        "websocket_auth": "iap",
        "iap_token": "room-connect-jwt",
    }
    assert captured["account_closed"] is True


@pytest.mark.asyncio
async def test_process_use_requires_room(monkeypatch: pytest.MonkeyPatch) -> None:
    printed: list[str] = []
    monkeypatch.delenv("MESHAGENT_ROOM", raising=False)
    monkeypatch.setattr(
        process,
        "print",
        lambda *args, **kwargs: printed.append(" ".join(str(arg) for arg in args)),
    )
    monkeypatch.setattr(process, "resolve_room", lambda room_name=None: None)

    async def fail_get_client():
        raise AssertionError("process use should fail before opening an API client")

    monkeypatch.setattr(process, "get_client", fail_get_client)

    root_command = TyperCommand("meshagent")
    process_command = TyperCommand("process")
    use_command = TyperCommand("use")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            process_command,
            info_name="process",
            parent=root_context,
        ) as process_context:
            with click.Context(
                use_command,
                info_name="use",
                parent=process_context,
            ):
                with pytest.raises(click.exceptions.Exit) as exc_info:
                    await process.use(
                        project_id=None,
                        room=None,
                        agent_name="remote-helper",
                        thread_path=None,
                        message="hello",
                    )

    assert exc_info.value.exit_code == 1
    assert printed == [
        "[bold red]--room is required (or set MESHAGENT_ROOM)[/bold red]"
    ]


@pytest.mark.asyncio
async def test_chatbot_use_routes_to_chat_with_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _DummyAccountClient:
        async def close(self) -> None:
            captured["account_closed"] = True

    async def fake_get_client():
        return _DummyAccountClient()

    async def fake_resolve_project_id(*, project_id=None):
        del project_id
        return "project-123"

    async def fake_chat_with(**kwargs):
        captured["chat_with_kwargs"] = kwargs

    async def fail_process_use_tui(**kwargs):
        del kwargs
        raise AssertionError("chatbot use should not use process use TUI")

    monkeypatch.setattr(chatbot, "get_client", fake_get_client)
    monkeypatch.setattr(chatbot, "resolve_project_id", fake_resolve_project_id)
    monkeypatch.setattr(chatbot, "resolve_room", lambda room_name=None: room_name)
    monkeypatch.setattr(chatbot, "chat_with", fake_chat_with)
    monkeypatch.setattr(chatbot, "_run_process_use_tui", fail_process_use_tui)

    root_command = TyperCommand("meshagent")
    chatbot_command = TyperCommand("chatbot")
    use_command = TyperCommand("use")
    with click.Context(root_command, info_name="meshagent") as root_context:
        with click.Context(
            chatbot_command,
            info_name="chatbot",
            parent=root_context,
        ) as chatbot_context:
            with click.Context(
                use_command,
                info_name="use",
                parent=chatbot_context,
            ):
                await chatbot.use(
                    project_id=None,
                    room="quickstart",
                    agent_name="legacy-helper",
                    thread_path="/threads/legacy.thread",
                    message="hello legacy",
                )

    assert captured["chat_with_kwargs"] == {
        "participant_name": "legacy-helper",
        "room": "quickstart",
        "project_id": "project-123",
        "thread_path": "/threads/legacy.thread",
        "message": "hello legacy",
    }
    assert captured["account_closed"] is True


@pytest.mark.asyncio
async def test_process_use_tui_uses_chat_channel_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meshagent.cli import ask as ask_module

    captured: dict[str, object] = {}

    class _DummyRoomClient:
        def __init__(self) -> None:
            self.exit_calls = 0

        async def __aexit__(self, exc_type, exc, tb) -> None:
            del exc_type
            del exc
            del tb
            self.exit_calls += 1

    class _DummyChatClient:
        def __init__(self) -> None:
            self.room = object()
            self.client = self
            self.has_thread_path = True
            self.thread_path = "/threads/remote.thread"
            self.local_participant_name = "local-user"
            self.models_response = None
            self.current_model = None
            self.sent_payloads: list[object] = []
            self.events: asyncio.Queue[dict[str, object]] = asyncio.Queue()
            self.exit_calls = 0
            self.accepted_input_callback = None
            self._messages = []

        def set_accepted_input_callback(self, callback) -> None:
            self.accepted_input_callback = callback

        async def send(self, payload) -> None:
            self.sent_payloads.append(payload)
            if isinstance(payload, TurnStart):
                self.events.put_nowait(
                    TurnStarted(
                        type=AGENT_EVENT_TURN_STARTED,
                        thread_id=payload.thread_id,
                        turn_id="turn-1",
                        source_message_id=payload.message_id,
                    ).model_dump(mode="json")
                )
                self.events.put_nowait(
                    AgentTextContentDelta(
                        type=AGENT_EVENT_TEXT_CONTENT_DELTA,
                        thread_id=payload.thread_id,
                        turn_id="turn-1",
                        item_id="text-1",
                        text="remote response",
                    ).model_dump(mode="json")
                )
                self.events.put_nowait(
                    TurnEnded(
                        type=AGENT_EVENT_TURN_ENDED,
                        thread_id=payload.thread_id,
                        turn_id="turn-1",
                        error=None,
                    ).model_dump(mode="json")
                )

        async def start_thread(self, payload) -> None:
            raise AssertionError("start_thread should not be called")

        async def receive(self) -> dict[str, object]:
            return await self.events.get()

        async def ask(self, *, prompt: str, on_message=None):
            payload = TurnStart(
                type=AGENT_MESSAGE_TURN_START,
                thread_id=self.thread_path,
                content=[AgentTextContent(type="text", text=prompt)],
            )
            await self.send(payload)
            output: list[str] = []
            while True:
                event = await self.receive()
                if event["type"] == AGENT_EVENT_TEXT_CONTENT_DELTA:
                    message = AgentTextContentDelta.model_validate(event)
                    output.append(message.text)
                    if on_message is not None:
                        on_message(message)
                if event["type"] == AGENT_EVENT_TURN_ENDED:
                    return "".join(output)

        @property
        def messages(self):
            return tuple(self._messages)

        def add_agent_message(self, message) -> None:
            self._messages.append(message)

        def clear_applied_queued_agent_inputs(self) -> None:
            pass

        async def list_threads(self, *, limit: int, offset: int):
            del limit
            del offset
            return type("ThreadListResponse", (), {"threads": []})()

        def add_event_listener(self, callback) -> None:
            del callback
            return None

        async def __aexit__(self, exc_type, exc, tb) -> None:
            del exc_type
            del exc
            del tb
            self.exit_calls += 1

    room_client = _DummyRoomClient()
    chat_client = _DummyChatClient()

    async def fake_open_process_use_chat_session(**kwargs):
        captured["open_kwargs"] = kwargs
        return room_client, chat_client

    async def fake_run_ask_tui(**kwargs):
        captured["tui_model"] = kwargs["model"]
        captured["tui_title"] = kwargs["title"]
        captured["assistant_name"] = kwargs["assistant_name"]
        session = kwargs["session"]
        captured["session_cwd"] = kwargs.get("current_working_directory")
        captured["initial_messages"] = session.messages
        deltas: list[str] = []

        def _on_message(message) -> None:
            if isinstance(message, AgentTextContentDelta):
                deltas.append(message.text)

        captured["ask_result"] = await session.ask(
            prompt="hello remote",
            on_message=_on_message,
        )
        captured["deltas"] = deltas

    async def fake_load_thread_agent_messages(**kwargs):
        captured["load_messages_kwargs"] = kwargs
        return [
            TurnStart(
                type=AGENT_MESSAGE_TURN_START,
                thread_id="/threads/remote.thread",
                message_id="existing-remote-1",
                content=[AgentTextContent(type="text", text="stored remote prompt")],
                sender_name="local-user",
            )
        ]

    monkeypatch.setattr(
        process,
        "_open_process_use_chat_session",
        fake_open_process_use_chat_session,
    )
    monkeypatch.setattr(
        process,
        "_load_thread_agent_messages",
        fake_load_thread_agent_messages,
    )
    monkeypatch.setattr(ask_module, "_run_ask_tui", fake_run_ask_tui)

    await process._run_process_use_tui(
        account_client=object(),
        project_id="project-123",
        room="quickstart",
        agent_name="remote-helper",
        thread_path="/threads/remote.thread",
        message=None,
    )

    assert captured["open_kwargs"]["project_id"] == "project-123"
    assert captured["open_kwargs"]["room"] == "quickstart"
    assert captured["open_kwargs"]["participant_name"] == "remote-helper"
    assert captured["open_kwargs"]["thread_path"] == "/threads/remote.thread"
    assert captured["tui_model"] == "remote"
    assert captured["tui_title"] == "meshagent process use: remote-helper"
    assert captured["assistant_name"] == "remote-helper"
    assert captured["initial_messages"] == ()
    assert captured["ask_result"] == "remote response"
    assert captured["deltas"] == ["remote response"]
    assert len(chat_client.sent_payloads) == 1
    sent_payload = chat_client.sent_payloads[0]
    assert isinstance(sent_payload, TurnStart)
    assert sent_payload.type == AGENT_MESSAGE_TURN_START
    assert sent_payload.thread_id == "/threads/remote.thread"
    assert sent_payload.content == [AgentTextContent(type="text", text="hello remote")]
    assert chat_client.exit_calls == 1
    assert room_client.exit_calls == 1


@pytest.mark.asyncio
async def test_open_process_use_chat_session_does_not_start_room_client_twice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _DummyParticipant:
        def get_attribute(self, name: str) -> str:
            assert name == "name"
            return "local-user"

    class _DummyRoomClient:
        local_participant = _DummyParticipant()

        async def __aenter__(self):
            raise AssertionError(
                "room client was already opened by _open_process_room_client"
            )

        async def __aexit__(self, exc_type, exc, tb) -> None:
            del exc_type
            del exc
            del tb

    class _DummyChatSession:
        pass

    class _DummyMessagingChatClient:
        def __init__(self, *, room, participant_name: str) -> None:
            self.room = room
            self.participant_name = participant_name
            self.enter_calls = 0
            self.open_thread_calls: list[dict[str, object]] = []

        async def __aenter__(self):
            self.enter_calls += 1
            return self

        async def __aexit__(self, exc_type, exc, tb) -> None:
            del exc_type
            del exc
            del tb

        async def open_thread(self, thread_path: str, **kwargs):
            self.open_thread_calls.append({"thread_path": thread_path, **kwargs})
            return _DummyChatSession()

    room_client = _DummyRoomClient()
    created_chat_clients: list[_DummyMessagingChatClient] = []

    async def fake_open_process_room_client(**kwargs):
        del kwargs
        return room_client

    def fake_messaging_chat_client(**kwargs):
        client = _DummyMessagingChatClient(**kwargs)
        created_chat_clients.append(client)
        return client

    monkeypatch.setattr(
        process, "_open_process_room_client", fake_open_process_room_client
    )
    monkeypatch.setattr(process, "MessagingChatClient", fake_messaging_chat_client)

    opened_room, chat_session = await process._open_process_use_chat_session(
        account_client=object(),
        project_id="project-123",
        room="quickstart",
        participant_name="assistant",
        thread_path="/threads/remote.thread",
    )

    assert opened_room is room_client
    assert isinstance(chat_session, _DummyChatSession)
    assert len(created_chat_clients) == 1
    assert created_chat_clients[0].room is room_client
    assert created_chat_clients[0].participant_name == "assistant"
    assert created_chat_clients[0].enter_calls == 1
    assert created_chat_clients[0].open_thread_calls == [
        {
            "thread_path": "/threads/remote.thread",
            "local_participant_name": "local-user",
            "close_client_on_close": True,
            "load": True,
        }
    ]


@pytest.mark.asyncio
async def test_process_chat_channel_direct_session_uses_thread_status_messages() -> (
    None
):
    class _DummyChatClient:
        def __init__(self) -> None:
            self.has_thread_path = True
            self.thread_path = "/threads/remote.thread"
            self.local_participant_name = None
            self.models_response = None
            self.current_model = None
            self.sent_payloads: list[object] = []
            self.events: asyncio.Queue[dict[str, object]] = asyncio.Queue()
            self.accepted_input_callback = None

        def set_accepted_input_callback(self, callback) -> None:
            self.accepted_input_callback = callback

        async def send(self, payload) -> None:
            self.sent_payloads.append(payload)
            if isinstance(payload, TurnStart):
                self.events.put_nowait(
                    AgentThreadStatus(
                        type=AGENT_EVENT_THREAD_STATUS,
                        thread_id=payload.thread_id,
                        status="Searching files",
                    ).model_dump(mode="json")
                )
                self.events.put_nowait(
                    TurnStarted(
                        type=AGENT_EVENT_TURN_STARTED,
                        thread_id=payload.thread_id,
                        turn_id="turn-1",
                        source_message_id=payload.message_id,
                    ).model_dump(mode="json")
                )
                self.events.put_nowait(
                    AgentThreadStatus(
                        type=AGENT_EVENT_THREAD_STATUS,
                        thread_id=payload.thread_id,
                        turn_id="turn-1",
                        status="Editing file",
                    ).model_dump(mode="json")
                )
                self.events.put_nowait(
                    AgentTextContentDelta(
                        type=AGENT_EVENT_TEXT_CONTENT_DELTA,
                        thread_id=payload.thread_id,
                        turn_id="turn-1",
                        item_id="text-1",
                        text="remote response",
                    ).model_dump(mode="json")
                )
                self.events.put_nowait(
                    TurnEnded(
                        type=AGENT_EVENT_TURN_ENDED,
                        thread_id=payload.thread_id,
                        turn_id="turn-1",
                        error=None,
                    ).model_dump(mode="json")
                )

        async def start_thread(self, payload) -> None:
            raise AssertionError("start_thread should not be called")

        async def receive(self) -> dict[str, object]:
            return await self.events.get()

        async def ask(self, *, prompt: str, on_message=None):
            payload = TurnStart(
                type=AGENT_MESSAGE_TURN_START,
                thread_id=self.thread_path,
                content=[AgentTextContent(type="text", text=prompt)],
            )
            await self.send(payload)
            if on_message is not None:
                on_message(
                    AgentThreadStatus(
                        type=AGENT_EVENT_THREAD_STATUS,
                        thread_id=self.thread_path,
                        status="Working",
                    )
                )
            output: list[str] = []
            while True:
                event = await self.receive()
                if event["type"] == AGENT_EVENT_THREAD_STATUS:
                    message = AgentThreadStatus.model_validate(event)
                    if on_message is not None:
                        on_message(message)
                if event["type"] == AGENT_EVENT_TEXT_CONTENT_DELTA:
                    message = AgentTextContentDelta.model_validate(event)
                    output.append(message.text)
                    if on_message is not None:
                        on_message(message)
                if event["type"] == AGENT_EVENT_TURN_ENDED:
                    if on_message is not None:
                        on_message(
                            AgentThreadStatus(
                                type=AGENT_EVENT_THREAD_STATUS,
                                thread_id=self.thread_path,
                                status=None,
                            )
                        )
                    return "".join(output)

        def clear_applied_queued_agent_inputs(self) -> None:
            pass

    chat_client = _DummyChatClient()

    statuses: list[str | None] = []

    def _on_message(message) -> None:
        if isinstance(message, AgentThreadStatus):
            statuses.append(message.status)

    result = await chat_client.ask(
        prompt="hello remote",
        on_message=_on_message,
    )

    assert result == "remote response"
    assert statuses == ["Working", "Searching files", "Editing file", None]


@pytest.mark.asyncio
async def test_process_use_chat_channel_client_opens_thread_and_tracks_status() -> None:
    class _Participant:
        id = "agent-1"

        def get_attribute(self, name: str):
            if name == "name":
                return "remote-helper"
            if name == "supports_agent_messages":
                return True
            if name == "thread.status.text./threads/remote.thread":
                return "stale attribute status"
            return None

    class _Messaging:
        def __init__(self) -> None:
            self.is_enabled = True
            self.handlers: list[object] = []
            self.sent_payloads: list[object] = []
            self.participant = _Participant()

        def on(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.append(handler)

        def off(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.remove(handler)

        def get_participants(self) -> list[_Participant]:
            return [self.participant]

        async def enable(self) -> None:
            self.is_enabled = True

        async def send_message(
            self,
            *,
            to,
            type: str,
            message: dict[str, object],
            attachment,
        ) -> None:
            assert to is self.participant
            assert type == "agent-message"
            assert attachment is None
            self.sent_payloads.append(message)

    class _Room:
        def __init__(self) -> None:
            self.messaging = _Messaging()

        def on(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

        def off(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

    class _RoomMessage:
        from_participant_id = "agent-1"
        type = "agent-message"

        def __init__(self, payload: dict[str, object]) -> None:
            self.message = payload

    room = _Room()
    client = process.MessagingChatClient(
        room=room,
        participant_name="remote-helper",
        timeout=0.1,
    )

    await client.start()
    session = await client.open_thread("/threads/remote.thread")
    assert isinstance(
        OpenThread.model_validate(room.messaging.sent_payloads[0]), OpenThread
    )
    assert room.messaging.sent_payloads[0]["type"] == AGENT_MESSAGE_THREAD_OPEN
    assert session.thread_status_text is None

    status_payload = AgentThreadStatus(
        type=AGENT_EVENT_THREAD_STATUS,
        thread_id="/threads/remote.thread",
        status="Reviewing changes",
        total_bytes=240,
        lines_added=3,
        lines_removed=1,
    ).model_dump(mode="json")
    room.messaging.handlers[0](_RoomMessage(status_payload))

    assert session.thread_status_text == "Reviewing changes"
    assert session.thread_status is not None
    assert session.thread_status.total_bytes == 240
    assert session.thread_status.lines_added == 3
    assert session.thread_status.lines_removed == 1
    assert await session.receive() == status_payload

    local_turn_start = TurnStart(
        type=AGENT_MESSAGE_TURN_START,
        thread_id="/threads/remote.thread",
        message_id="message-1",
        content=[AgentTextContent(type="text", text="queued prompt")],
    )
    await session.send(local_turn_start)
    assert session.messages == (local_turn_start,)

    accepted_payload = {
        "type": AGENT_EVENT_TURN_START_ACCEPTED,
        "thread_id": "/threads/remote.thread",
        "source_message_id": "message-1",
        "sender_name": "self",
        "content": [{"type": "text", "text": "queued prompt"}],
    }
    room.messaging.handlers[0](_RoomMessage(accepted_payload))

    assert session.queued_message_labels == ("user: queued prompt",)
    assert await session.receive() == accepted_payload

    applied_payload = {
        "type": AGENT_EVENT_TURN_STARTED,
        "thread_id": "/threads/remote.thread",
        "turn_id": "turn-1",
        "source_message_id": "message-1",
    }
    room.messaging.handlers[0](_RoomMessage(applied_payload))

    assert session.queued_message_labels == ()
    assert await session.receive() == applied_payload

    text_delta_payload_1 = AgentTextContentDelta(
        type=AGENT_EVENT_TEXT_CONTENT_DELTA,
        thread_id="/threads/remote.thread",
        turn_id="turn-1",
        item_id="item-1",
        text="Hello ",
    ).model_dump(mode="json")
    room.messaging.handlers[0](_RoomMessage(text_delta_payload_1))
    assert await session.receive() == text_delta_payload_1

    text_delta_payload_2 = AgentTextContentDelta(
        type=AGENT_EVENT_TEXT_CONTENT_DELTA,
        thread_id="/threads/remote.thread",
        turn_id="turn-1",
        item_id="item-1",
        text="world",
    ).model_dump(mode="json")
    room.messaging.handlers[0](_RoomMessage(text_delta_payload_2))
    assert await session.receive() == text_delta_payload_2

    assert len(session.messages) == 2
    accumulated_delta = session.messages[1]
    assert isinstance(accumulated_delta, AgentTextContentDelta)
    assert accumulated_delta.text == "Hello world"

    ended_payload = {
        "type": AGENT_EVENT_TURN_ENDED,
        "thread_id": "/threads/remote.thread",
        "turn_id": "turn-1",
    }
    room.messaging.handlers[0](_RoomMessage(ended_payload))

    assert session.queued_message_labels == ()
    assert session.thread_status_text is None
    assert await session.receive() == ended_payload

    await session.close()
    await client.stop()
    assert isinstance(
        CloseThread.model_validate(room.messaging.sent_payloads[-1]),
        CloseThread,
    )
    assert room.messaging.sent_payloads[-1]["type"] == AGENT_MESSAGE_THREAD_CLOSE


@pytest.mark.asyncio
async def test_process_use_chat_channel_client_routes_multiple_threads() -> None:
    class _Participant:
        id = "agent-1"

        def get_attribute(self, name: str):
            if name == "name":
                return "remote-helper"
            if name == "supports_agent_messages":
                return True
            return None

    class _Messaging:
        def __init__(self) -> None:
            self.is_enabled = True
            self.handlers: list[object] = []
            self.sent_payloads: list[object] = []
            self.participant = _Participant()

        def on(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.append(handler)

        def off(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.remove(handler)

        def get_participants(self) -> list[_Participant]:
            return [self.participant]

        async def enable(self) -> None:
            self.is_enabled = True

        async def send_message(
            self,
            *,
            to,
            type: str,
            message: dict[str, object],
            attachment,
        ) -> None:
            assert to is self.participant
            assert type == "agent-message"
            assert attachment is None
            self.sent_payloads.append(message)

    class _Room:
        def __init__(self) -> None:
            self.messaging = _Messaging()

        def on(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

        def off(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

    class _RoomMessage:
        from_participant_id = "agent-1"
        type = "agent-message"

        def __init__(self, payload: dict[str, object]) -> None:
            self.message = payload

    room = _Room()
    client = process.MessagingChatClient(
        room=room,
        participant_name="remote-helper",
        timeout=0.1,
    )

    await client.start()
    first = await client.open_thread("/threads/first.thread")
    second = await client.open_thread("/threads/second.thread")

    first_status = AgentThreadStatus(
        type=AGENT_EVENT_THREAD_STATUS,
        thread_id="/threads/first.thread",
        status="First",
    ).model_dump(mode="json")
    second_status = AgentThreadStatus(
        type=AGENT_EVENT_THREAD_STATUS,
        thread_id="/threads/second.thread",
        status="Second",
    ).model_dump(mode="json")

    room.messaging.handlers[0](_RoomMessage(second_status))
    room.messaging.handlers[0](_RoomMessage(first_status))

    assert first.thread_status_text == "First"
    assert second.thread_status_text == "Second"
    assert await first.receive() == first_status
    assert await second.receive() == second_status

    await first.close()
    await second.close()
    await client.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attributes", "expected_thread_path"),
    [
        (
            {"meshagent.chatbot.thread-path": "dataset://agents/helper/threads/main"},
            "dataset://agents/helper/threads/main",
        ),
        (
            {"meshagent.chatbot.thread-dir": "dataset://agents/helper/threads"},
            "dataset://agents/helper/threads/main",
        ),
        ({}, ".threads/remote-helper/main.thread"),
    ],
)
async def test_process_use_chat_channel_client_resolves_studio_thread_path(
    attributes: dict[str, str],
    expected_thread_path: str,
) -> None:
    class _Participant:
        id = "agent-1"

        def get_attribute(self, name: str):
            if name == "name":
                return "remote-helper"
            if name == "supports_agent_messages":
                return True
            return attributes.get(name)

    class _Messaging:
        def __init__(self) -> None:
            self.is_enabled = True
            self.handlers: list[object] = []
            self.sent_payloads: list[object] = []
            self.participant = _Participant()

        def on(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.append(handler)

        def off(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.remove(handler)

        def get_participants(self) -> list[_Participant]:
            return [self.participant]

        async def enable(self) -> None:
            self.is_enabled = True

        async def send_message(
            self,
            *,
            to,
            type: str,
            message: dict[str, object],
            attachment,
        ) -> None:
            assert to is self.participant
            assert type == "agent-message"
            assert attachment is None
            self.sent_payloads.append(message)

    class _Room:
        def __init__(self) -> None:
            self.messaging = _Messaging()

        def on(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

        def off(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

    room = _Room()
    client = process.MessagingChatClient(
        room=room,
        participant_name="remote-helper",
        timeout=0.1,
    )

    await client.start()
    resolved_thread_path = process._resolve_process_use_chat_thread_path(
        room=room,
        participant_name="remote-helper",
        thread_path=None,
    )
    assert resolved_thread_path == expected_thread_path
    session = await client.open_thread(resolved_thread_path)

    assert session.thread_path == expected_thread_path
    assert OpenThread.model_validate(room.messaging.sent_payloads[0]).thread_id == (
        expected_thread_path
    )

    await session.close()
    await client.stop()


@pytest.mark.asyncio
async def test_process_use_chat_channel_client_starts_default_new_thread_with_message() -> (
    None
):
    class _Participant:
        id = "agent-1"

        def get_attribute(self, name: str):
            if name == "name":
                return "remote-helper"
            if name == "meshagent.chatbot.threading":
                return "default-new"
            if name == "meshagent.chatbot.thread-dir":
                return ".threads/remote-helper"
            if name == "supports_agent_messages":
                return True
            return None

    class _Messaging:
        def __init__(self) -> None:
            self.is_enabled = True
            self.handlers: list[object] = []
            self.sent_payloads: list[object] = []
            self.participant = _Participant()

        def on(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.append(handler)

        def off(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.remove(handler)

        def get_participants(self) -> list[_Participant]:
            return [self.participant]

        async def enable(self) -> None:
            self.is_enabled = True

        async def send_message(
            self,
            *,
            to,
            type: str,
            message: dict[str, object],
            attachment,
        ) -> None:
            assert to is self.participant
            assert type == "agent-message"
            assert attachment is None
            self.sent_payloads.append(message)

    class _Room:
        def __init__(self) -> None:
            self.messaging = _Messaging()

        def on(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

        def off(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

    class _RoomMessage:
        from_participant_id = "agent-1"
        type = "agent-message"

        def __init__(self, payload: dict[str, object]) -> None:
            self.message = payload

    room = _Room()
    client = process.MessagingChatClient(
        room=room,
        participant_name="remote-helper",
        timeout=0.1,
    )

    await client.start()
    resolved_thread_path = process._resolve_process_use_chat_thread_path(
        room=room,
        participant_name="remote-helper",
        thread_path=None,
    )
    assert resolved_thread_path is None
    session = process.ChatThreadSession(client=client, thread_path=None)
    assert session.has_thread_path is False
    assert room.messaging.sent_payloads == []

    start_thread = StartThread(
        type=AGENT_MESSAGE_THREAD_START,
        message_id="start-thread-1",
        content=[AgentTextContent(type="text", text="hello")],
    )
    await session.close()
    pending_sessions = []
    start_task = asyncio.create_task(
        client.start_thread(start_thread, on_pending_session=pending_sessions.append)
    )
    await asyncio.sleep(0)

    assert room.messaging.sent_payloads[0]["type"] == AGENT_MESSAGE_THREAD_START
    assert room.messaging.sent_payloads[0]["message_id"] == "start-thread-1"
    assert len(pending_sessions) == 1
    assert [message.message_id for message in pending_sessions[0].messages] == [
        "start-thread-1"
    ]

    room.messaging.handlers[0](
        _RoomMessage(
            {
                "type": AGENT_EVENT_THREAD_STARTED,
                "message_id": "thread-started-1",
                "source_message_id": "start-thread-1",
                "thread_id": ".threads/remote-helper/new.thread",
            }
        )
    )
    session = await start_task

    assert session.thread_path == ".threads/remote-helper/new.thread"
    assert room.messaging.sent_payloads[1]["type"] == AGENT_MESSAGE_THREAD_OPEN
    assert room.messaging.sent_payloads[1]["thread_id"] == (
        ".threads/remote-helper/new.thread"
    )

    await session.close()
    await client.stop()


@pytest.mark.asyncio
async def test_process_use_chat_channel_client_uses_main_thread_for_default_new_without_agent_message_support() -> (
    None
):
    class _Participant:
        id = "agent-1"

        def get_attribute(self, name: str):
            if name == "name":
                return "remote-helper"
            if name == "meshagent.chatbot.threading":
                return "default-new"
            if name == "meshagent.chatbot.thread-dir":
                return ".threads/remote-helper"
            return None

    class _Messaging:
        def __init__(self) -> None:
            self.is_enabled = True
            self.handlers: list[object] = []
            self.sent_payloads: list[object] = []
            self.participant = _Participant()

        def on(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.append(handler)

        def off(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.remove(handler)

        def get_participants(self) -> list[_Participant]:
            return [self.participant]

        async def enable(self) -> None:
            self.is_enabled = True

        async def send_message(
            self,
            *,
            to,
            type: str,
            message: dict[str, object],
            attachment,
        ) -> None:
            assert to is self.participant
            assert type == "agent-message"
            assert attachment is None
            self.sent_payloads.append(message)

    class _Room:
        def __init__(self) -> None:
            self.messaging = _Messaging()

        def on(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

        def off(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

    room = _Room()
    client = process.MessagingChatClient(
        room=room,
        participant_name="remote-helper",
        timeout=0.1,
    )

    await client.start()
    resolved_thread_path = process._resolve_process_use_chat_thread_path(
        room=room,
        participant_name="remote-helper",
        thread_path=None,
    )
    assert resolved_thread_path == ".threads/remote-helper/main.thread"
    session = await client.open_thread(resolved_thread_path)

    assert session.thread_path == ".threads/remote-helper/main.thread"
    assert len(room.messaging.sent_payloads) == 1
    assert OpenThread.model_validate(room.messaging.sent_payloads[0]).thread_id == (
        ".threads/remote-helper/main.thread"
    )

    await session.close()
    await client.stop()


@pytest.mark.asyncio
async def test_process_use_chat_channel_client_reports_accepted_remote_inputs() -> None:
    accepted_inputs: list[object] = []

    class _Participant:
        id = "agent-1"

        def get_attribute(self, name: str):
            if name == "name":
                return "remote-helper"
            if name == "supports_agent_messages":
                return True
            return None

    class _Messaging:
        def __init__(self) -> None:
            self.is_enabled = True
            self.handlers: list[object] = []
            self.sent_payloads: list[object] = []
            self.participant = _Participant()

        def on(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.append(handler)

        def off(self, event: str, handler) -> None:
            assert event in {
                "message",
                "participant_added",
                "participant_removed",
                "messaging_enabled",
            }
            if event == "message":
                self.handlers.remove(handler)

        def get_participants(self) -> list[_Participant]:
            return [self.participant]

        async def enable(self) -> None:
            self.is_enabled = True

        async def send_message(
            self,
            *,
            to,
            type: str,
            message: dict[str, object],
            attachment,
        ) -> None:
            assert to is self.participant
            assert type == "agent-message"
            assert attachment is None
            self.sent_payloads.append(message)

    class _Room:
        def __init__(self) -> None:
            self.messaging = _Messaging()

        def on(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

        def off(self, event: str, handler) -> None:
            assert event in {"room.status", "connected", "disconnected", "reconnected"}

    class _RoomMessage:
        from_participant_id = "agent-1"
        type = "agent-message"

        def __init__(self, payload: dict[str, object]) -> None:
            self.message = payload

    room = _Room()
    client = process.MessagingChatClient(
        room=room,
        participant_name="remote-helper",
        timeout=0.1,
    )

    await client.start()
    session = await client.open_thread(
        "/threads/remote.thread",
        local_participant_name="local-user",
    )
    session.set_accepted_input_callback(accepted_inputs.append)
    accepted_payload = {
        "type": AGENT_EVENT_TURN_START_ACCEPTED,
        "thread_id": "/threads/remote.thread",
        "source_message_id": "remote-message-1",
        "sender_name": "other-user",
        "content": [{"type": "text", "text": "hello from elsewhere"}],
    }
    room.messaging.handlers[0](_RoomMessage(accepted_payload))

    assert len(accepted_inputs) == 1
    assert accepted_inputs[0].message_id == "remote-message-1"
    assert accepted_inputs[0].role == "other-user"
    assert accepted_inputs[0].text == "hello from elsewhere"

    local_payload = {
        "type": AGENT_EVENT_TURN_START_ACCEPTED,
        "thread_id": "/threads/remote.thread",
        "source_message_id": "local-message-1",
        "sender_name": "local-user",
        "content": [{"type": "text", "text": "hello from here"}],
    }
    room.messaging.handlers[0](_RoomMessage(local_payload))

    assert len(accepted_inputs) == 2
    assert accepted_inputs[1].message_id == "local-message-1"
    assert accepted_inputs[1].role == "you"
    assert accepted_inputs[1].text == "hello from here"

    started_payload = {
        "type": AGENT_EVENT_TURN_STARTED,
        "thread_id": "/threads/remote.thread",
        "turn_id": "remote-turn-1",
        "source_message_id": "remote-message-1",
    }
    room.messaging.handlers[0](_RoomMessage(started_payload))
    first_delta_payload = {
        "type": AGENT_EVENT_TEXT_CONTENT_DELTA,
        "thread_id": "/threads/remote.thread",
        "turn_id": "remote-turn-1",
        "item_id": "text-1",
        "text": "remote ",
    }
    room.messaging.handlers[0](_RoomMessage(first_delta_payload))
    second_delta_payload = {
        "type": AGENT_EVENT_TEXT_CONTENT_DELTA,
        "thread_id": "/threads/remote.thread",
        "turn_id": "remote-turn-1",
        "item_id": "text-1",
        "text": "response",
    }
    room.messaging.handlers[0](_RoomMessage(second_delta_payload))
    ended_payload = {
        "type": AGENT_EVENT_TURN_ENDED,
        "thread_id": "/threads/remote.thread",
        "turn_id": "remote-turn-1",
        "error": None,
    }
    room.messaging.handlers[0](_RoomMessage(ended_payload))

    assert len(accepted_inputs) == 3
    assert accepted_inputs[2].message_id == "remote-turn-1"
    assert accepted_inputs[2].role == "remote-helper"
    assert accepted_inputs[2].text == "remote response"

    await session.close()
    await client.stop()


class _FakeRoomClient:
    def __init__(self) -> None:
        self.enter_calls = 0
        self.exit_calls = 0

    async def __aenter__(self) -> "_FakeRoomClient":
        self.enter_calls += 1
        return self

    async def __aexit__(self, exc_type, exc, tb) -> None:
        del exc_type
        del exc
        del tb
        self.exit_calls += 1
        await asyncio.sleep(0)


class _FakeBot:
    def __init__(self) -> None:
        self.start_calls = 0
        self.stop_calls = 0
        self.started_room: _FakeRoomClient | None = None

    async def start(self, *, room) -> None:
        self.start_calls += 1
        self.started_room = room

    async def stop(self) -> None:
        self.stop_calls += 1
        await asyncio.sleep(0)


class _FakeShellProtocol:
    def __init__(self) -> None:
        self.token = "test-token"


class _FakeShellRoom:
    def __init__(self) -> None:
        self.protocol = _FakeShellProtocol()


@pytest.mark.asyncio
async def test_run_agent_room_session_cleans_up_on_cancellation() -> None:
    client = _FakeRoomClient()
    bot = _FakeBot()

    async def runner(client_arg: _FakeRoomClient) -> None:
        assert client_arg is client
        await asyncio.Future()

    task = asyncio.create_task(
        chatbot._run_agent_room_session(
            client=client,  # type: ignore[arg-type]
            bot=bot,
            runner=runner,
        )
    )

    await asyncio.sleep(0)
    await asyncio.sleep(0)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert bot.start_calls == 1
    assert bot.stop_calls == 1
    assert bot.started_room is client
    assert client.enter_calls == 1
    assert client.exit_calls == 1


class _FakeParticipant:
    def __init__(self, *, id: str = "participant-1", role: str = "user") -> None:
        self.id = id
        self.role = role
        self.attributes: dict[str, object] = {}

    def get_attribute(self, name: str):
        return self.attributes.get(name)

    async def set_attribute(self, name: str, value) -> None:
        if value is None:
            self.attributes.pop(name, None)
            return
        self.attributes[name] = value


class _FakeProcessRoom(RoomClient):
    def __init__(self) -> None:
        self._local_participant = _FakeParticipant()
        self._protocol = _FakeProcessProtocol()
        self.datasets = object()

    @property
    def local_participant(self):
        return self._local_participant

    @property
    def protocol(self):
        return self._protocol


class _FakeProcessState:
    def __init__(self) -> None:
        self.thread_id = "threads/example"
        self.thread_storage = None
        self.supervisor = None
        self.session_context = None


class _FakeProcessProtocol:
    token = "token"


class _FakeMessagingClient:
    def __init__(self) -> None:
        self.remote_participants: list[_FakeParticipant] = [
            _FakeParticipant(id="agent-1", role="agent")
        ]
        self.remote_participants[0].attributes.update(
            {
                "name": "testcli",
                "supports_agent_messages": True,
            }
        )
        self.sent_messages: list[dict[str, object]] = []

    async def send_message(self, *, to, type: str, message: dict, attachment=None):
        self.sent_messages.append(
            {
                "to": to,
                "type": type,
                "message": message,
                "attachment": attachment,
            }
        )


class _FakeProcessRoomClient(RoomClient):
    def __init__(self) -> None:
        self._local_participant = _FakeParticipant()
        self._protocol = _FakeProcessProtocol()
        self._messaging = _FakeMessagingClient()
        self._datasets = object()

    @property
    def local_participant(self):
        return self._local_participant

    @property
    def protocol(self):
        return self._protocol

    @property
    def messaging(self):
        return self._messaging

    @property
    def datasets(self):
        return self._datasets


class _FakeProcessThreadAdapter:
    def __init__(
        self,
        *,
        room,
        path: str,
        persist_deltas: bool = False,
        persist_audio_input: bool = False,
    ) -> None:
        del room
        self.path = path
        self.persist_deltas = persist_deltas
        self.persist_audio_input = persist_audio_input

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def set_pending_messages(self, *, pending_messages: list[dict]) -> None:
        del pending_messages

    async def set_thread_turn_id(self, *, turn_id: str | None) -> None:
        del turn_id

    def push_message(self, *, message, sender=None) -> None:
        del message
        del sender

    def agent_messages(self):
        return []

    async def restore_session_context(
        self, *, context, llm_adapter=None, file_reader=None
    ) -> None:
        del context
        del llm_adapter
        del file_reader

    def make_toolkit(self):
        return Toolkit(name="thread", tools=[])


class _FakeDatasetThreadStorage(_FakeProcessThreadAdapter):
    upsert_calls: list[dict[str, object]] = []

    def __init__(
        self,
        *,
        room,
        path: str | None = None,
        thread_dir: str | None = None,
        **kwargs,
    ) -> None:
        super().__init__(room=room, path=path or "", **kwargs)
        self._repository_thread_dir = thread_dir

    @classmethod
    def reset_calls(cls) -> None:
        cls.upsert_calls = []

    async def upsert_thread(
        self,
        *,
        path: str,
        name: str | None = None,
        created_at: str | None = None,
        modified_at: str | None = None,
    ) -> None:
        self.upsert_calls.append(
            {
                "room": self._room,
                "thread_dir": self._repository_thread_dir,
                "path": path,
                "name": name,
                "created_at": created_at,
                "modified_at": modified_at,
            }
        )

    async def watch_threads(self, *, poll_interval: float = 1.0):
        del poll_interval
        await asyncio.Event().wait()
        if False:
            yield


class _SteeringRecordingAdapter:
    def __init__(self) -> None:
        self.session = AgentSessionContext()
        self.call_started = asyncio.Event()
        self.release_tool_boundary = asyncio.Event()
        self.calls: list[dict[str, object]] = []
        self.tool_call_approval_handler = None

    def default_model(self) -> str:
        return "gpt-5.6-sol"

    def provider_name(self) -> str:
        return "openai"

    def create_session(self, *, usage_callback=None) -> AgentSessionContext:
        return self.session

    async def start_session(
        self,
        *,
        context: AgentSessionContext,
        event_handler=None,
    ) -> None:
        del context
        del event_handler

    async def stop_session(self, *, context: AgentSessionContext) -> None:
        del context

    def set_tool_call_approval_handler(self, handler) -> None:
        self.tool_call_approval_handler = handler

    def needs_compaction(self, *, context: AgentSessionContext) -> bool:
        del context
        return False

    def make_agent_event_publisher(
        self,
        *,
        turn_id,
        thread_id,
        callback,
        custom_event_callback=None,
    ):
        del turn_id
        del thread_id
        del callback
        del custom_event_callback
        return lambda message: None

    async def project_agent_messages(
        self,
        *,
        messages: list[AgentMessage],
        file_reader=None,
        callbacks=None,
    ) -> list[dict[str, object]]:
        del file_reader
        del callbacks
        projected: list[dict[str, object]] = []
        for message in messages:
            if not isinstance(message, (TurnStart, TurnSteer)):
                continue
            text = "\n".join(
                item.text
                for item in message.content
                if isinstance(item, AgentTextContent) and item.text != ""
            )
            if text != "":
                projected.append({"role": "user", "content": text})
        return projected

    async def create_response(
        self,
        *,
        context: AgentSessionContext,
        caller,
        toolkits: list[Toolkit],
        output_schema=None,
        event_handler=None,
        steering_callback=None,
        model: str | None = None,
        on_behalf_of=None,
        options=None,
        tool_choice=None,
    ) -> dict[str, object]:
        del caller
        del toolkits
        del output_schema
        del event_handler
        del model
        del on_behalf_of
        del options
        del tool_choice

        call: dict[str, object] = {
            "messages_before_boundary": [*context.messages],
        }
        self.calls.append(call)
        self.call_started.set()
        await self.release_tool_boundary.wait()
        if steering_callback is not None:
            call["steered"] = await steering_callback()
        else:
            call["steered"] = False
        call["messages_after_boundary"] = [*context.messages]
        return {"ok": True}


async def _wait_for(predicate, *, timeout: float = 1) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() >= deadline:
            raise asyncio.TimeoutError()
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_process_thread_sidebar_applies_watch_events_without_relisting() -> None:
    class _ThreadSource:
        list_calls = 0
        listener = None

        @classmethod
        async def list_threads(cls):
            cls.list_calls += 1
            return []

        @classmethod
        def subscribe(cls, callback):
            cls.listener = callback

            def _unsubscribe():
                cls.listener = None

            return _unsubscribe

    sidebar = process._ProcessThreadSidebar(
        list_threads=_ThreadSource.list_threads,
        subscribe_thread_events=_ThreadSource.subscribe,
        current_thread_path=lambda: None,
        switch_thread=lambda _path: asyncio.sleep(0),
        delete_thread=lambda _path: asyncio.sleep(0),
        rename_thread=lambda _path, _name: asyncio.sleep(0),
    )
    await sidebar.start()
    try:
        await _wait_for(lambda: _ThreadSource.list_calls == 1)
        assert _ThreadSource.listener is not None
        _ThreadSource.listener(
            ThreadListEvent(
                type="upserted",
                path="dataset://agents/testcli/threads/new",
                entry=ThreadListEntry(
                    name="New Thread",
                    path="dataset://agents/testcli/threads/new",
                    created_at="2026-05-13T08:55:00Z",
                    modified_at="2026-05-13T08:55:00Z",
                ),
            )
        )
        await _wait_for(
            lambda: [entry.name for entry in sidebar._entries] == ["New Thread"]
        )
        assert _ThreadSource.list_calls == 1
    finally:
        await sidebar.close()
    assert _ThreadSource.listener is None


@pytest.mark.asyncio
async def test_process_agent_thread_control_messages_mutate_thread_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeAdapter:
        def __init__(self, **kwargs) -> None:
            del kwargs

        def default_model(self) -> str:
            return "gpt-5.6-sol"

        def create_session(self, *, usage_callback=None) -> AgentSessionContext:
            del usage_callback
            return AgentSessionContext()

    class _ThreadStorage:
        delete_calls: list[dict[str, object]] = []
        list_calls: list[dict[str, object]] = []
        rename_calls: list[dict[str, object]] = []

        def __init__(self, *, room, thread_dir: str) -> None:
            self.room = room
            self.thread_dir = thread_dir

        @property
        def is_ephemeral(self) -> bool:
            return False

        async def watch_threads(self):
            await asyncio.Future()
            yield

        async def delete_thread(self, *, path: str) -> None:
            self.delete_calls.append(
                {"room": self.room, "thread_dir": self.thread_dir, "path": path}
            )

        async def list_threads(self, *, limit: int, offset: int):
            self.list_calls.append(
                {
                    "room": self.room,
                    "thread_dir": self.thread_dir,
                    "limit": limit,
                    "offset": offset,
                }
            )
            return ThreadListPage(
                threads=[
                    ThreadListEntry(
                        name="First",
                        path="dataset://agents/testcli/threads/first",
                        created_at="2026-05-13T08:55:00Z",
                        modified_at="2026-05-13T08:55:00Z",
                    )
                ],
                total=1,
                offset=offset,
                limit=limit,
            )

        async def rename_thread(self, *, path: str, name: str) -> None:
            self.rename_calls.append(
                {
                    "room": self.room,
                    "thread_dir": self.thread_dir,
                    "path": path,
                    "name": name,
                }
            )

    monkeypatch.setattr(process, "OpenAIResponsesAdapter", _FakeAdapter)
    monkeypatch.setattr(
        process,
        "_thread_storage_class_for_backend",
        lambda thread_storage: _ThreadStorage if thread_storage == "dataset" else None,
    )

    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
        thread_storage="dataset",
        thread_dir="dataset://agents/testcli/threads",
    )
    agent = agent_cls()
    room = _FakeProcessRoomClient()

    async def _skip_install_requirements() -> None:
        return None

    monkeypatch.setattr(agent, "install_requirements", _skip_install_requirements)

    await agent.start(room=room)  # type: ignore[arg-type]
    try:
        await agent._supervisor.route(
            Message(
                data=DeleteThread(
                    type=AGENT_MESSAGE_THREAD_DELETE,
                    thread_id="dataset://agents/testcli/threads/first",
                )
            )
        )
        await agent._supervisor.route(
            Message(
                data=RenameThread(
                    type=AGENT_MESSAGE_THREAD_RENAME,
                    thread_id="dataset://agents/testcli/threads/first",
                    name="  First Renamed  ",
                )
            )
        )
        page = await agent._supervisor.list_threads(
            list_threads=ListThreads(
                type="meshagent.agent.thread.list",
                limit=100,
                offset=0,
            ),
            sender=None,
        )
    finally:
        await agent.stop()

    assert _ThreadStorage.delete_calls == [
        {
            "room": room,
            "thread_dir": "dataset://agents/testcli/threads",
            "path": "dataset://agents/testcli/threads/first",
        }
    ]
    assert _ThreadStorage.rename_calls == [
        {
            "room": room,
            "thread_dir": "dataset://agents/testcli/threads",
            "path": "dataset://agents/testcli/threads/first",
            "name": "First Renamed",
        }
    ]
    assert _ThreadStorage.list_calls == [
        {
            "room": room,
            "thread_dir": "dataset://agents/testcli/threads",
            "limit": 100,
            "offset": 0,
        }
    ]
    assert [entry.name for entry in page.threads] == ["First"]


@pytest.mark.asyncio
async def test_process_run_direct_session_lists_threads_through_local_protocol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from meshagent.agents.process import Channel

    class _FakeAdapter:
        def __init__(self, **kwargs) -> None:
            del kwargs

        def default_model(self) -> str:
            return "gpt-5.6-sol"

        def create_session(self, *, usage_callback=None) -> AgentSessionContext:
            del usage_callback
            return AgentSessionContext()

    class _ParticipantResponseChannel(Channel):
        def __init__(self) -> None:
            super().__init__()
            self.direct_payloads: list[AgentMessage] = []

        def send_agent_message_to_participant(
            self,
            *,
            participant: Participant,
            payload: AgentMessage,
        ) -> bool:
            del participant
            self.direct_payloads.append(payload)
            return True

    class _ThreadStorage:
        list_calls: list[dict[str, object]] = []

        def __init__(self, *, room, thread_dir: str) -> None:
            self.room = room
            self.thread_dir = thread_dir

        @property
        def is_ephemeral(self) -> bool:
            return False

        async def watch_threads(self):
            await asyncio.Future()
            yield

        async def list_threads(self, *, limit: int, offset: int):
            self.list_calls.append(
                {
                    "room": self.room,
                    "thread_dir": self.thread_dir,
                    "limit": limit,
                    "offset": offset,
                }
            )
            return ThreadListPage(
                threads=[
                    ThreadListEntry(
                        name="First",
                        path="dataset://agents/testcli/threads/first",
                        created_at="2026-05-13T08:55:00Z",
                        modified_at="2026-05-13T08:55:00Z",
                    )
                ],
                total=1,
                offset=offset,
                limit=limit,
            )

    monkeypatch.setattr(process, "OpenAIResponsesAdapter", _FakeAdapter)
    monkeypatch.setattr(
        process,
        "_thread_storage_class_for_backend",
        lambda thread_storage: _ThreadStorage if thread_storage == "dataset" else None,
    )

    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
        thread_storage="dataset",
        thread_dir="dataset://agents/testcli/threads",
    )
    agent = agent_cls()
    room = _FakeProcessRoomClient()

    async def _skip_install_requirements() -> None:
        return None

    monkeypatch.setattr(agent, "install_requirements", _skip_install_requirements)

    await agent.start(room=room)  # type: ignore[arg-type]
    participant_channel = _ParticipantResponseChannel()
    agent._supervisor.add_channel(participant_channel)
    events = agent._supervisor.subscribe_local_events()
    client = process.LocalChatClient(
        thread_path=None,
        send_message=agent._supervisor.send,
        events=events,
        on_close=lambda: agent._supervisor.unsubscribe_local_events(events),
    )
    session = client.thread_session
    try:
        await client.start()
        response = await asyncio.wait_for(
            session.list_threads(limit=100, offset=0),
            timeout=1,
        )
        entries = [
            process._thread_list_entry_from_agent_entry(entry)
            for entry in response.threads
        ]
    finally:
        await session.close(close_client=False)
        await client.close()
        await agent.stop()

    assert _ThreadStorage.list_calls == [
        {
            "room": room,
            "thread_dir": "dataset://agents/testcli/threads",
            "limit": 100,
            "offset": 0,
        }
    ]
    assert [entry.name for entry in entries] == ["First"]
    assert participant_channel.direct_payloads == []


@pytest.mark.asyncio
async def test_process_thread_sidebar_can_send_control_messages_locally() -> None:
    deleted_paths: list[str] = []

    async def delete_thread(path: str) -> None:
        deleted_paths.append(path)

    sidebar = process._ProcessThreadSidebar(
        list_threads=lambda: asyncio.sleep(0, result=[]),
        current_thread_path=lambda: "dataset://agents/testcli/threads/first",
        switch_thread=lambda _path: asyncio.sleep(0),
        delete_thread=delete_thread,
        rename_thread=lambda _path, _name: asyncio.sleep(0),
    )
    sidebar._entries = [
        ThreadListEntry(
            name="First",
            path="dataset://agents/testcli/threads/first",
            created_at="2026-05-13T08:55:00Z",
            modified_at="2026-05-13T08:55:00Z",
        ),
    ]

    await sidebar.handle_key("backspace", None)
    await sidebar.handle_key("backspace", None)

    assert deleted_paths == ["dataset://agents/testcli/threads/first"]
    assert sidebar._message is None


@pytest.mark.asyncio
async def test_process_thread_sidebar_keeps_focused_selection_and_handles_clicks() -> (
    None
):
    opened_paths: list[str] = []
    deleted_paths: list[str] = []
    renamed_threads: list[tuple[str, str]] = []

    async def switch_thread(path: str) -> None:
        opened_paths.append(path)

    sidebar = process._ProcessThreadSidebar(
        list_threads=lambda: asyncio.sleep(0, result=[]),
        current_thread_path=lambda: "dataset://agents/testcli/threads/first",
        switch_thread=switch_thread,
        delete_thread=lambda path: deleted_paths.append(path) or asyncio.sleep(0),
        rename_thread=lambda path, name: (
            renamed_threads.append((path, name)) or asyncio.sleep(0)
        ),
    )
    sidebar._entries = [
        ThreadListEntry(
            name="First",
            path="dataset://agents/testcli/threads/first",
            created_at="2026-05-13T08:55:00Z",
            modified_at="2026-05-13T08:55:00Z",
        ),
        ThreadListEntry(
            name="Second",
            path="dataset://agents/testcli/threads/second",
            created_at="2026-05-13T08:56:00Z",
            modified_at="2026-05-13T08:56:00Z",
        ),
    ]

    sidebar.render(focused=False)
    assert sidebar._selected_index == 0

    await sidebar.handle_key("down", None)
    rendered = sidebar.render(focused=True)
    assert sidebar._selected_index == 1
    assert "focused" not in rendered.plain
    assert "\nFirst" in rendered.plain
    assert "\nSecond" in rendered.plain

    sidebar._entries = [
        ThreadListEntry(
            name="a long thread title that should use the sidebar width",
            path="dataset://agents/testcli/threads/long",
            created_at="2026-05-13T08:57:00Z",
            modified_at="2026-05-13T08:57:00Z",
        ),
    ]
    assert "a long thread title that sho..." in sidebar.render(focused=True).plain
    assert (
        "a long thread title that should use..."
        in sidebar.render(focused=True, width=40).plain
    )
    assert (
        "a long thread title that should use the sidebar width"
        in sidebar.render(focused=True, width=60).plain
    )
    sidebar._entries = [
        ThreadListEntry(
            name="First",
            path="dataset://agents/testcli/threads/first",
            created_at="2026-05-13T08:55:00Z",
            modified_at="2026-05-13T08:55:00Z",
        ),
        ThreadListEntry(
            name="Second",
            path="dataset://agents/testcli/threads/second",
            created_at="2026-05-13T08:56:00Z",
            modified_at="2026-05-13T08:56:00Z",
        ),
    ]

    await sidebar.handle_click(0, 1)
    assert sidebar._selected_index == 0
    assert opened_paths == ["dataset://agents/testcli/threads/first"]
    assert sidebar._message is None

    await sidebar.handle_key("r", None)
    for character in " Renamed":
        await sidebar.handle_key(character, character)
    await sidebar.handle_key("enter", None)
    assert renamed_threads == [
        ("dataset://agents/testcli/threads/first", "First Renamed")
    ]
    assert sidebar._message is None

    await sidebar.handle_key("backspace", None)
    await sidebar.handle_key("backspace", None)
    assert deleted_paths == ["dataset://agents/testcli/threads/first"]
    assert sidebar._message is None


@pytest.mark.asyncio
async def test_process_thread_sidebar_scrolls_visible_thread_window() -> None:
    sidebar = process._ProcessThreadSidebar(
        list_threads=lambda: asyncio.sleep(0, result=[]),
        current_thread_path=lambda: None,
        switch_thread=lambda path: asyncio.sleep(0),
        delete_thread=lambda path: asyncio.sleep(0),
        rename_thread=lambda path, name: asyncio.sleep(0),
    )
    sidebar._entries = [
        ThreadListEntry(
            name=f"Thread {index}",
            path=f"dataset://agents/testcli/threads/{index}",
            created_at="2026-05-13T08:55:00Z",
            modified_at="2026-05-13T08:55:00Z",
        )
        for index in range(8)
    ]

    rendered = sidebar.render(focused=True, height=4)
    assert "Thread 0" in rendered.plain
    assert "Thread 2" in rendered.plain
    assert "Thread 3" not in rendered.plain

    await sidebar.handle_key("down", None)
    await sidebar.handle_key("down", None)
    await sidebar.handle_key("down", None)
    rendered = sidebar.render(focused=True, height=4)
    assert "Thread 0" not in rendered.plain
    assert "Thread 1" in rendered.plain
    assert "Thread 3" in rendered.plain

    await sidebar.handle_key("scroll_down", None)
    rendered = sidebar.render(focused=True, height=4)
    assert "Thread 1" not in rendered.plain
    assert "Thread 2" in rendered.plain
    assert "Thread 4" in rendered.plain


@pytest.mark.asyncio
async def test_process_turn_toolkits_keep_computer_toolkit_top_level(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_computer_use=True,
        require_table_read=[],
        require_table_write=[],
    )
    agent = agent_cls()
    agent._room = _FakeProcessRoom()

    async def _fake_get_required_toolkits(*, context):
        del context
        return []

    monkeypatch.setattr(agent, "get_required_toolkits", _fake_get_required_toolkits)

    combined_toolkits = await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="gpt-5.6-sol",
        turns=[
            TurnStart(
                type="meshagent.agent.turn.start",
                thread_id="threads/example",
                content=[AgentTextContent(type="text", text="hello")],
            )
        ],
    )

    assert any(isinstance(toolkit, ComputerToolkit) for toolkit in combined_toolkits)
    tool_wrapper = next(
        (
            toolkit
            for toolkit in combined_toolkits
            if isinstance(toolkit, Toolkit) and toolkit.name == "tools"
        ),
        None,
    )
    if tool_wrapper is not None:
        assert all(not isinstance(tool, ComputerToolkit) for tool in tool_wrapper.tools)


@pytest.mark.asyncio
async def test_process_turn_toolkits_use_dataset_backed_image_generation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        api_key="test-key",
        rule=[],
        toolkit=[],
        schema=[],
        require_image_generation="gpt-image-test",
        require_table_read=[],
        require_table_write=[],
    )
    agent = agent_cls()
    agent._room = _FakeProcessRoom()

    async def _fake_get_required_toolkits(*, context):
        del context
        return []

    monkeypatch.setattr(agent, "get_required_toolkits", _fake_get_required_toolkits)

    combined_toolkits = await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="gpt-5.6-sol",
        turns=[
            TurnStart(
                type="meshagent.agent.turn.start",
                thread_id="threads/example",
                content=[AgentTextContent(type="text", text="hello")],
            )
        ],
    )

    image_toolkit = next(
        toolkit for toolkit in combined_toolkits if toolkit.name == "image-generation"
    )
    assert isinstance(image_toolkit, ImageGenerationToolkit)
    assert [tool.name for tool in image_toolkit.tools] == [
        "imagegen",
        "read_image",
        "delete_image",
        "export_image",
        "import_image",
    ]
    assert all(
        tool.name != "image_generation"
        for toolkit in combined_toolkits
        for tool in toolkit.tools
    )


@pytest.mark.asyncio
async def test_process_turn_toolkits_preserve_required_toolkit_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_cls = chatbot.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_storage=True,
        default_room_storage_mount=True,
        require_time=True,
        require_uuid=True,
        require_table_read=[],
        require_table_write=[],
    )
    agent = agent_cls()
    agent._room = _FakeProcessRoom()

    async def _fake_get_required_toolkits(*, context):
        del context
        return []

    monkeypatch.setattr(agent, "get_required_toolkits", _fake_get_required_toolkits)

    combined_toolkits = await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="gpt-5.6-sol",
        turns=[
            TurnStart(
                type="meshagent.agent.turn.start",
                thread_id="threads/example",
                content=[AgentTextContent(type="text", text="hello")],
            )
        ],
    )

    toolkit_names = [
        toolkit.name for toolkit in combined_toolkits if isinstance(toolkit, Toolkit)
    ]
    assert "storage" in toolkit_names
    assert "datetime" in toolkit_names
    assert "uuid" in toolkit_names
    assert "tools" not in toolkit_names


@pytest.mark.asyncio
async def test_process_turn_toolkits_pass_room_context_to_required_toolkits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_cls = chatbot.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
    )
    agent = agent_cls()
    agent._room = _FakeProcessRoom()

    contexts: list[RoomToolContext] = []

    async def _fake_get_required_toolkits(*, context):
        contexts.append(context)
        return []

    monkeypatch.setattr(agent, "get_required_toolkits", _fake_get_required_toolkits)

    await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="gpt-5.6-sol",
        turns=[
            TurnStart(
                type="meshagent.agent.turn.start",
                thread_id="threads/example",
                content=[AgentTextContent(type="text", text="hello")],
            )
        ],
    )

    assert len(contexts) == 1
    assert isinstance(contexts[0], RoomToolContext)
    assert contexts[0].room is agent._room


@pytest.mark.asyncio
async def test_process_turn_toolkits_agent_tool_search_uses_static_agent_toolkits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=["RequiredAssistant"],
        schema=[],
        require_storage=True,
        default_room_storage_mount=True,
        require_shell=True,
        require_time=True,
        tool_search="agent",
        require_table_read=[],
        require_table_write=[],
    )
    agent = agent_cls()
    agent._room = _FakeProcessRoom()
    required_toolkit = Toolkit(name="RequiredAssistant", tools=[])

    async def _fake_get_required_toolkits(*, context):
        del context
        return [required_toolkit]

    monkeypatch.setattr(agent, "get_required_toolkits", _fake_get_required_toolkits)

    combined_toolkits = await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="gpt-5.6-sol",
        turns=[
            TurnStart(
                type="meshagent.agent.turn.start",
                thread_id="threads/example",
                content=[AgentTextContent(type="text", text="hello")],
            )
        ],
    )

    toolkit_names = [toolkit.name for toolkit in combined_toolkits]
    assert "storage" in toolkit_names
    assert "shell" in toolkit_names
    assert "datetime" in toolkit_names
    assert "RequiredAssistant" in toolkit_names


@pytest.mark.asyncio
async def test_process_turn_toolkits_room_tool_search_adds_annotated_room_toolkits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=["RequiredAssistant"],
        schema=[],
        require_storage=True,
        default_room_storage_mount=True,
        require_shell=True,
        require_time=True,
        tool_search="room",
        require_table_read=[],
        require_table_write=[],
    )
    agent = agent_cls()
    agent._room = _FakeProcessRoom()
    required_toolkit = Toolkit(name="RequiredAssistant", tools=[])
    room_toolkit = Toolkit(name="SearchableAssistant", tools=[])

    async def _fake_get_required_toolkits(*, context):
        del context
        return [required_toolkit]

    async def _fake_get_tool_search_toolkits(*, context):
        del context
        return [room_toolkit]

    monkeypatch.setattr(agent, "get_required_toolkits", _fake_get_required_toolkits)
    monkeypatch.setattr(
        agent,
        "get_tool_search_toolkits",
        _fake_get_tool_search_toolkits,
    )

    combined_toolkits = await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="gpt-5.6-sol",
        turns=[
            TurnStart(
                type="meshagent.agent.turn.start",
                thread_id="threads/example",
                content=[AgentTextContent(type="text", text="hello")],
            )
        ],
    )

    toolkit_names = [toolkit.name for toolkit in combined_toolkits]
    assert "storage" in toolkit_names
    assert "shell" in toolkit_names
    assert "datetime" in toolkit_names
    assert "RequiredAssistant" in toolkit_names
    assert "SearchableAssistant" in toolkit_names


@pytest.mark.asyncio
async def test_build_process_agent_uses_selected_dataset_thread_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meshagent.agents as agents_module

    monkeypatch.setattr(
        agents_module,
        "DatasetThreadStorage",
        _FakeDatasetThreadStorage,
    )
    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
        thread_storage="dataset",
    )
    agent = agent_cls()
    monkeypatch.setattr(agent, "install_requirements", lambda: asyncio.sleep(0))
    monkeypatch.setattr(agent, "get_exposed_toolkits", lambda: asyncio.sleep(0, []))

    room = _FakeProcessRoomClient()
    await agent.start(room=room)  # type: ignore[arg-type]
    try:
        supervisor = agent._supervisor
        assert supervisor is not None

        process_state = supervisor.create_thread_process("dataset://threads/example")
        assert isinstance(process_state.thread_storage, _FakeDatasetThreadStorage)
        assert process_state.thread_storage.path == "dataset://threads/example"
        assert process_state.thread_storage.persist_deltas is False
        assert process_state.thread_id == "dataset://threads/example"
        status_publisher = process_state.thread_status_publisher
        assert isinstance(
            status_publisher,
            AgentMessageThreadStatusPublisher,
        )
    finally:
        await agent.stop()


@pytest.mark.asyncio
async def test_build_process_agent_enables_verbose_dataset_thread_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meshagent.agents as agents_module

    monkeypatch.setattr(
        agents_module,
        "DatasetThreadStorage",
        _FakeDatasetThreadStorage,
    )
    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
        thread_storage="dataset",
        verbose_dataset=True,
    )
    agent = agent_cls()
    monkeypatch.setattr(agent, "install_requirements", lambda: asyncio.sleep(0))
    monkeypatch.setattr(agent, "get_exposed_toolkits", lambda: asyncio.sleep(0, []))

    room = _FakeProcessRoomClient()
    await agent.start(room=room)  # type: ignore[arg-type]
    try:
        supervisor = agent._supervisor
        assert supervisor is not None

        process_state = supervisor.create_thread_process("dataset://threads/example")
        assert isinstance(process_state.thread_storage, _FakeDatasetThreadStorage)
        assert process_state.thread_storage.persist_deltas is True
    finally:
        await agent.stop()


@pytest.mark.asyncio
async def test_build_process_agent_can_disable_thread_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meshagent.agents as agents_module

    monkeypatch.setattr(
        agents_module,
        "DatasetThreadStorage",
        _FakeDatasetThreadStorage,
    )
    agent_cls = process.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
        thread_storage="none",
    )
    agent = agent_cls()
    monkeypatch.setattr(agent, "install_requirements", lambda: asyncio.sleep(0))
    monkeypatch.setattr(agent, "get_exposed_toolkits", lambda: asyncio.sleep(0, []))

    room = _FakeProcessRoomClient()
    await agent.start(room=room)  # type: ignore[arg-type]
    try:
        supervisor = agent._supervisor
        assert supervisor is not None

        process_state = supervisor.create_thread_process("tmp://threads/example")
        assert process_state.thread_storage is None
        assert process_state.thread_id == "tmp://threads/example"
        status_publisher = process_state.thread_status_publisher
        assert isinstance(
            status_publisher,
            AgentMessageThreadStatusPublisher,
        )
    finally:
        await agent.stop()


@pytest.mark.asyncio
async def test_build_process_agent_forwards_tool_boundary_steering_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meshagent.agents as agents_module

    fake_adapter = _SteeringRecordingAdapter()
    monkeypatch.setattr(
        chatbot,
        "OpenAIResponsesAdapter",
        lambda **kwargs: fake_adapter,
    )
    monkeypatch.setattr(
        agents_module,
        "DatasetThreadStorage",
        _FakeDatasetThreadStorage,
    )
    agent_cls = chatbot.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )
    agent = agent_cls()
    monkeypatch.setattr(agent, "install_requirements", lambda: asyncio.sleep(0))
    monkeypatch.setattr(agent, "get_exposed_toolkits", lambda: asyncio.sleep(0, []))
    monkeypatch.setattr(
        agent,
        "init_session",
        lambda: asyncio.sleep(0, fake_adapter.create_session()),
    )

    async def _fake_get_process_turn_toolkits(**kwargs):
        del kwargs
        return []

    monkeypatch.setattr(
        agent, "get_process_turn_toolkits", _fake_get_process_turn_toolkits
    )

    room = _FakeProcessRoomClient()
    await agent.start(room=room)  # type: ignore[arg-type]
    try:
        supervisor = agent._supervisor
        assert supervisor is not None

        supervisor.send(
            Message(
                data=TurnStart(
                    type=AGENT_MESSAGE_TURN_START,
                    thread_id="threads/example",
                    content=[AgentTextContent(type="text", text="first")],
                )
            )
        )

        await asyncio.wait_for(fake_adapter.call_started.wait(), timeout=1)
        await _wait_for(lambda: len(supervisor.processes) == 1)
        process = supervisor.processes[0]
        turn_id = process.turn_id
        assert turn_id is not None

        supervisor.send(
            Message(
                data=TurnSteer(
                    type=AGENT_MESSAGE_TURN_STEER,
                    thread_id="threads/example",
                    turn_id=turn_id,
                    content=[AgentTextContent(type="text", text="second")],
                )
            )
        )

        await _wait_for(
            lambda: (
                process._active_turn_queue is not None
                and process._active_turn_queue.qsize() >= 1
            )
        )
        fake_adapter.release_tool_boundary.set()
        await _wait_for(
            lambda: fake_adapter.calls[0].get("messages_after_boundary") is not None
        )

        assert fake_adapter.calls[0]["steered"] is True
        assert fake_adapter.calls[0]["messages_before_boundary"] == [
            {"role": "user", "content": "first"}
        ]
        assert fake_adapter.calls[0]["messages_after_boundary"] == [
            {"role": "user", "content": "first"},
            {"role": "user", "content": "second"},
        ]
    finally:
        await agent.stop()


@pytest.mark.asyncio
async def test_process_agent_require_shell_uses_process_shell_for_selected_claude_model_without_image(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_process_agent = chatbot.build_process_agent(
        model="gpt-5",
        rule=[],
        toolkit=[],
        schema=[],
        require_shell=True,
        shell_image="none",
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )
    agent = custom_process_agent()
    agent._room = _FakeProcessRoom()

    async def _fake_get_required_toolkits(*, context):
        del context
        return []

    monkeypatch.setattr(agent, "get_required_toolkits", _fake_get_required_toolkits)

    combined_toolkits = await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="claude-3-7-sonnet",
        turns=[
            TurnStart(
                type="meshagent.agent.turn.start",
                thread_id="threads/example",
                content=[AgentTextContent(type="text", text="hello")],
            )
        ],
    )

    shell_toolkit = next(
        toolkit
        for toolkit in combined_toolkits
        if isinstance(toolkit, Toolkit) and toolkit.name == "shell"
    )

    assert len(shell_toolkit.tools) == 1
    assert isinstance(shell_toolkit.tools[0], ProcessShellTool)


@pytest.mark.asyncio
async def test_process_agent_require_shell_reuses_container_shell_tool_across_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_process_agent = chatbot.build_process_agent(
        model="claude-3-7-sonnet",
        rule=[],
        toolkit=[],
        schema=[],
        require_shell=True,
        working_dir="/workspace",
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )
    agent = custom_process_agent()
    agent._room = _FakeProcessRoom()

    async def _fake_get_required_toolkits(*, context):
        del context
        return []

    monkeypatch.setattr(agent, "get_required_toolkits", _fake_get_required_toolkits)

    turns = [
        TurnStart(
            type="meshagent.agent.turn.start",
            thread_id="threads/example",
            content=[AgentTextContent(type="text", text="hello")],
        )
    ]

    first_toolkits = await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="claude-3-7-sonnet",
        turns=turns,
    )
    second_toolkits = await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="claude-3-7-sonnet",
        turns=turns,
    )

    first_shell_toolkit = next(
        toolkit
        for toolkit in first_toolkits
        if isinstance(toolkit, Toolkit) and toolkit.name == "shell"
    )
    second_shell_toolkit = next(
        toolkit
        for toolkit in second_toolkits
        if isinstance(toolkit, Toolkit) and toolkit.name == "shell"
    )

    assert isinstance(first_shell_toolkit.tools[0], ContainerShellTool)
    assert first_shell_toolkit.tools[0] is second_shell_toolkit.tools[0]


@pytest.mark.asyncio
async def test_process_agent_optional_shell_reuses_container_shell_toolkit_across_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_process_agent = chatbot.build_process_agent(
        model="claude-3-7-sonnet",
        rule=[],
        toolkit=[],
        schema=[],
        require_shell=True,
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )
    agent = custom_process_agent()
    agent._room = _FakeProcessRoom()

    async def _fake_get_required_toolkits(*, context):
        del context
        return []

    monkeypatch.setattr(agent, "get_required_toolkits", _fake_get_required_toolkits)

    turns = [
        TurnStart(
            type="meshagent.agent.turn.start",
            thread_id="threads/example",
            content=[AgentTextContent(type="text", text="hello")],
            toolkits={"shell": {}},
        )
    ]

    first_toolkits = await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="claude-3-7-sonnet",
        turns=turns,
    )
    second_toolkits = await agent.get_process_turn_toolkits(
        process=_FakeProcessState(),
        sender=None,
        model="claude-3-7-sonnet",
        turns=turns,
    )

    first_shell_toolkit = next(
        toolkit
        for toolkit in first_toolkits
        if isinstance(toolkit, Toolkit) and toolkit.name == "shell"
    )
    second_shell_toolkit = next(
        toolkit
        for toolkit in second_toolkits
        if isinstance(toolkit, Toolkit) and toolkit.name == "shell"
    )

    assert isinstance(first_shell_toolkit.tools[0], ContainerShellTool)
    assert first_shell_toolkit.tools[0] is second_shell_toolkit.tools[0]


@pytest.mark.asyncio
async def test_chatbot_require_shell_uses_none_sentinel(monkeypatch) -> None:
    custom_chatbot = chatbot.build_chatbot(
        model="gpt-5",
        rule=[],
        toolkit=[],
        schema=[],
        require_shell=True,
        shell_image="none",
    )

    async def fake_start(self, *, room) -> None:
        self._room = room

    monkeypatch.setattr(custom_chatbot.__mro__[1], "start", fake_start)

    agent = custom_chatbot()

    await agent.start(room=_FakeShellRoom())

    assert agent.shell_tool is not None
    assert agent.shell_tool.image is None


@pytest.mark.asyncio
async def test_chatbot_require_shell_uses_container_shell_for_non_gpt_model(
    monkeypatch,
) -> None:
    custom_chatbot = chatbot.build_chatbot(
        model="claude-3-7-sonnet",
        rule=[],
        toolkit=[],
        schema=[],
        require_shell=True,
        working_dir="/workspace",
    )

    async def fake_start(self, *, room) -> None:
        self._room = room

    monkeypatch.setattr(custom_chatbot.__mro__[1], "start", fake_start)

    agent = custom_chatbot()

    await agent.start(room=_FakeShellRoom())

    assert isinstance(agent.shell_tool, ContainerShellTool)
    assert agent.shell_tool.working_dir == "/workspace"


def test_chatbot_rejects_computer_use() -> None:
    with pytest.raises(click.exceptions.Exit) as exc_info:
        chatbot.build_chatbot(
            model="gpt-5",
            rule=[],
            toolkit=[],
            schema=[],
            require_computer_use=True,
        )

    assert exc_info.value.exit_code == 1


@pytest.mark.asyncio
async def test_chatbot_get_rules_loads_instructions_from_configured_storage(
    tmp_path: Path,
) -> None:
    instructions_file = tmp_path / "instructions.txt"
    instructions_file.write_text(
        "global instruction\n[web]\nweb instruction\n",
        encoding="utf-8",
    )

    class _RulesParticipant:
        def __init__(self, *, client: str | None) -> None:
            self._client = client

        def get_attribute(self, name: str) -> str | None:
            if name == "client":
                return self._client
            return None

    custom_chatbot = chatbot.build_chatbot(
        client=_FakeProcessRoomClient(),
        model="gpt-5",
        rule=["base rule"],
        toolkit=[],
        schema=[],
        instructions=["instructions.txt"],
        require_storage=True,
        storage_tool_local_paths=[f"{tmp_path}:/:ro"],
    )
    agent = custom_chatbot()

    rules = await agent.get_rules(
        thread_context=None,
        participant=_RulesParticipant(client="web"),
    )

    assert "base rule" in rules
    assert "global instruction" in rules
    assert "web instruction" in rules


@pytest.mark.asyncio
async def test_process_agent_get_rules_adds_default_preamble_rule() -> None:
    custom_process_agent = process.build_process_agent(
        model="gpt-5",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )
    agent = custom_process_agent()

    rules = await agent.get_rules(participant=None)

    assert process.DEFAULT_PREAMBLE_RULE in rules


@pytest.mark.asyncio
async def test_process_agent_get_rules_can_disable_default_preamble_rule() -> None:
    custom_process_agent = process.build_process_agent(
        model="gpt-5",
        rule=[],
        toolkit=[],
        schema=[],
        require_table_read=[],
        require_table_write=[],
        channels=[],
        preamble_rule=False,
    )
    agent = custom_process_agent()

    rules = await agent.get_rules(participant=None)

    assert process.DEFAULT_PREAMBLE_RULE not in rules


@pytest.mark.asyncio
async def test_process_agent_get_rules_loads_instructions_from_current_working_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.chdir(tmp_path)
    instructions_file = tmp_path / "instructions.txt"
    instructions_file.write_text(
        "cwd instruction\n",
        encoding="utf-8",
    )

    custom_process_agent = chatbot.build_process_agent(
        model="gpt-5",
        rule=["base rule"],
        toolkit=[],
        schema=[],
        instructions=["instructions.txt"],
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )
    agent = custom_process_agent()

    rules = await agent.get_rules(participant=None)

    assert "base rule" in rules
    assert "cwd instruction" in rules


@pytest.mark.asyncio
async def test_process_agent_get_rules_loads_instructions_from_parent_relative_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    app_dir = tmp_path / "app"
    app_dir.mkdir()
    monkeypatch.chdir(app_dir)

    instructions_file = tmp_path / "shared" / "instructions.txt"
    instructions_file.parent.mkdir()
    instructions_file.write_text(
        "shared instruction\n",
        encoding="utf-8",
    )

    custom_process_agent = chatbot.build_process_agent(
        model="gpt-5",
        rule=["base rule"],
        toolkit=[],
        schema=[],
        instructions=["../shared/instructions.txt"],
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )
    agent = custom_process_agent()

    rules = await agent.get_rules(participant=None)

    assert "base rule" in rules
    assert "shared instruction" in rules


@pytest.mark.asyncio
async def test_process_agent_get_rules_warns_when_instructions_file_is_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.chdir(tmp_path)
    caplog.set_level("WARNING")

    custom_process_agent = chatbot.build_process_agent(
        model="gpt-5",
        rule=["base rule"],
        toolkit=[],
        schema=[],
        instructions=["missing.txt"],
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )
    agent = custom_process_agent()

    rules = await agent.get_rules(participant=None)

    assert "base rule" in rules
    assert "unable to load instructions from missing.txt" in caplog.text


@pytest.mark.asyncio
async def test_chatbot_require_advanced_shell_uses_container_toolkit_with_shell_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COPIED_ENV", "copied")
    custom_chatbot = chatbot.build_chatbot(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_advanced_shell=True,
        working_dir="/workspace",
        shell_image="python:3.13",
        shell_copy_env=["COPIED_ENV"],
        shell_set_env=["SET_ENV=set"],
        delegate_shell_token=True,
    )

    async def fake_start(self, *, room) -> None:
        self._room = room

    monkeypatch.setattr(custom_chatbot.__mro__[1], "start", fake_start)

    agent = custom_chatbot()

    await agent.start(room=_FakeShellRoom())

    assert isinstance(agent.advanced_shell_toolkit, ContainerToolkit)
    assert agent.advanced_shell_toolkit.default_working_dir == "/workspace"
    assert agent.advanced_shell_toolkit.default_image == "python:3.13"
    assert agent.advanced_shell_toolkit.default_env == {
        "COPIED_ENV": "copied",
        "SET_ENV": "set",
        "MESHAGENT_TOKEN": "test-token",
        "OPENAI_API_KEY": "test-token",
        "ANTHROPIC_API_KEY": "test-token",
        "GROK_API_KEY": "test-token",
        "XAI_API_KEY": "test-token",
    }


@pytest.mark.asyncio
async def test_process_agent_require_advanced_shell_uses_container_toolkit_with_shell_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meshagent.agents.process as process_module

    monkeypatch.setenv("COPIED_ENV", "copied")
    custom_process_agent = chatbot.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_advanced_shell=True,
        working_dir="/workspace",
        shell_image="python:3.13",
        shell_copy_env=["COPIED_ENV"],
        shell_set_env=["SET_ENV=set"],
        delegate_shell_token=True,
        channels=[],
    )
    agent = custom_process_agent()

    async def fake_install_requirements() -> None:
        return None

    async def fake_supervisor_start(self) -> None:
        return None

    async def fake_supervisor_stop(self) -> None:
        return None

    monkeypatch.setattr(agent, "install_requirements", fake_install_requirements)
    monkeypatch.setattr(process_module.AgentSupervisor, "start", fake_supervisor_start)
    monkeypatch.setattr(process_module.AgentSupervisor, "stop", fake_supervisor_stop)

    await agent.start(room=_FakeProcessRoomClient())
    try:
        assert isinstance(agent._advanced_shell_toolkit, ContainerToolkit)
        assert agent._advanced_shell_toolkit.default_working_dir == "/workspace"
        assert agent._advanced_shell_toolkit.default_image == "python:3.13"
        assert agent._advanced_shell_toolkit.default_env == {
            "COPIED_ENV": "copied",
            "SET_ENV": "set",
            "MESHAGENT_TOKEN": "token",
            "OPENAI_API_KEY": "token",
            "ANTHROPIC_API_KEY": "token",
            "GROK_API_KEY": "token",
            "XAI_API_KEY": "token",
        }
    finally:
        await agent.stop()


@pytest.mark.asyncio
async def test_process_agent_require_advanced_shell_reuses_container_toolkit_across_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import meshagent.agents.process as process_module

    custom_process_agent = chatbot.build_process_agent(
        model="gpt-5.6-sol",
        rule=[],
        toolkit=[],
        schema=[],
        require_advanced_shell=True,
        working_dir="/workspace",
        shell_image="python:3.13",
        require_table_read=[],
        require_table_write=[],
        channels=[],
    )
    agent = custom_process_agent()

    async def fake_install_requirements() -> None:
        return None

    async def fake_supervisor_start(self) -> None:
        return None

    async def fake_supervisor_stop(self) -> None:
        return None

    async def _fake_get_required_toolkits(*, context):
        del context
        return []

    monkeypatch.setattr(agent, "install_requirements", fake_install_requirements)
    monkeypatch.setattr(agent, "get_required_toolkits", _fake_get_required_toolkits)
    monkeypatch.setattr(process_module.AgentSupervisor, "start", fake_supervisor_start)
    monkeypatch.setattr(process_module.AgentSupervisor, "stop", fake_supervisor_stop)

    await agent.start(room=_FakeProcessRoomClient())
    try:
        turns = [
            TurnStart(
                type="meshagent.agent.turn.start",
                thread_id="threads/example",
                content=[AgentTextContent(type="text", text="hello")],
            )
        ]

        first_toolkits = await agent.get_process_turn_toolkits(
            process=_FakeProcessState(),
            sender=None,
            model="gpt-5.6-sol",
            turns=turns,
        )
        second_toolkits = await agent.get_process_turn_toolkits(
            process=_FakeProcessState(),
            sender=None,
            model="gpt-5.6-sol",
            turns=turns,
        )

        first_advanced_toolkit = next(
            toolkit
            for toolkit in first_toolkits
            if isinstance(toolkit, ContainerToolkit)
        )
        second_advanced_toolkit = next(
            toolkit
            for toolkit in second_toolkits
            if isinstance(toolkit, ContainerToolkit)
        )

        assert first_advanced_toolkit is agent._advanced_shell_toolkit
        assert second_advanced_toolkit is agent._advanced_shell_toolkit
    finally:
        await agent.stop()
