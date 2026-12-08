from pathlib import Path

from aiohttp import web
import pytest
import sys

from meshagent.api.client import ServerError
from meshagent.cli import cli, image
from meshagent.cli.deployment import SITE_REVISION
from meshagent.cli.testing import CliRunner


@pytest.fixture
def deployment(tmp_path: Path) -> Path:
    for name in [".meshagent", "toolkits", "dist", "data"]:
        (tmp_path / name).mkdir()
    (tmp_path / ".meshagent/deploy.yaml").write_text(
        """version: v1
kind: Deployment
services:
  - directory: toolkits
files:
  - source: data
    destination: assets/
sites:
  - source: dist
    domain: docs.example.com
    index: true
    iap: true
"""
    )
    (tmp_path / "toolkits/echo.yml").write_text(
        """version: v1
kind: Service
metadata:
  name: helper
toolkit:
  tools:
    - type: python
      name: echo
      description: Echo an input
      input_schema: {type: object}
      source: |
        async def echo(args):
            return args
"""
    )
    (tmp_path / "dist/index.html").write_text("hello")
    (tmp_path / "data/sample.txt").write_text("data")
    return tmp_path


def test_describe_and_reject_duplicate_services(deployment: Path):
    described = CliRunner().invoke(cli.app, ["deploy", "describe", str(deployment)])
    assert described.exit_code == 0, described.exception
    assert "Service: helper" in described.output
    assert "-> assets" in described.output
    assert "Site: https://docs.example.com" in described.output
    (deployment / "toolkits/duplicate.yaml").write_bytes(
        (deployment / "toolkits/echo.yml").read_bytes()
    )
    invalid = CliRunner().invoke(cli.app, ["deploy", str(deployment), "--room", "docs"])
    assert invalid.exit_code == 2
    assert "duplicate service name" in invalid.output


def test_describe_room_agents_and_reject_duplicate_names(deployment: Path):
    manifest = deployment / ".meshagent/deploy.yaml"
    manifest.write_text(
        manifest.read_text() + "agents:\n  - file: agent.yaml\n  - directory: agents\n"
    )
    (deployment / "agents").mkdir()
    spec = """version: v1
kind: ManagedAgent
metadata:
  name: assistant
allowed_models:
  - provider: openai
    model: gpt-4.1
"""
    (deployment / "agent.yaml").write_text(spec)
    second = deployment / "agents/second.yml"
    second.write_text(spec.replace("assistant", "second"))
    runner = CliRunner()

    described = runner.invoke(cli.app, ["deploy", "describe", str(deployment)])
    assert described.exit_code == 0, described.exception
    assert "Agent: assistant" in described.output
    assert "Agent: second" in described.output

    second.write_text(spec)
    invalid = runner.invoke(cli.app, ["deploy", "describe", str(deployment)])
    assert invalid.exit_code == 2
    assert "Duplicate managed agent name 'assistant'" in " ".join(
        invalid.output.replace("│", " ").split()
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
def test_run_named_script_and_its_lifecycle_from_a_subdirectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    (tmp_path / ".meshagent").mkdir()
    child = tmp_path / "src"
    child.mkdir()
    (tmp_path / ".meshagent/deploy.yaml").write_text(
        """version: v1
kind: Deployment
scripts:
  prebuild: printf before > result
  build: printf build >> result
  postbuild: printf after >> result
"""
    )
    monkeypatch.chdir(child)
    listed = CliRunner().invoke(cli.app, ["run"])
    assert listed.exit_code == 0, listed.exception
    assert "build: printf build" in listed.output
    assert not (tmp_path / "result").exists()
    result = CliRunner().invoke(cli.app, ["run", "build"])
    assert result.exit_code == 0, result.exception
    assert (tmp_path / "result").read_text() == "beforebuildafter"
    assert not (child / "result").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
def test_predeploy_failure_stops_before_reading_build_output(tmp_path: Path):
    (tmp_path / ".meshagent").mkdir()
    (tmp_path / ".meshagent/deploy.yaml").write_text(
        """version: v1
kind: Deployment
scripts:
  predeploy: exit 17
  postdeploy: touch published
sites:
  - source: dist/
    domain: docs.example.com
"""
    )
    preview = CliRunner().invoke(cli.app, ["deploy", "describe", str(tmp_path)])
    assert preview.exit_code == 0, preview.exception
    assert "predeploy: exit 17" in preview.output
    deploy = CliRunner().invoke(cli.app, ["deploy", str(tmp_path)])
    assert deploy.exit_code == 1
    assert "predeploy exited with status 17" in deploy.output
    assert not (tmp_path / "published").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
def test_create_todo_installs_dependencies_and_website_uses_public_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import os

    from meshagent.cli.deployment import load_deployment

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_npm = bin_dir / "npm"
    fake_npm.write_text(
        "#!/bin/sh\ntest -f package.json && printf '%s' \"$1\" > installed\n"
    )
    fake_npm.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ["PATH"])
    for focus, flags in [
        ("website", []),
        ("web-app", []),
        ("web-app", ["--ignore-scripts"]),
    ]:
        root = tmp_path / (focus + ("-skip" if flags else ""))
        result = CliRunner().invoke(
            cli.app, ["create", str(root), "--focus", focus, *flags]
        )
        assert result.exit_code == 0, result.exception
        plan = load_deployment(root / ".meshagent/deploy.yaml")
        assert plan is not None
        assert plan.spec.sites[0].iap == (focus == "web-app")
        if focus == "web-app" and not flags:
            assert (root / "installed").read_text() == "install"
            assert "build" in plan.spec.scripts
        else:
            assert not (root / "installed").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX shell commands")
@pytest.mark.asyncio
async def test_deployment_reuses_site_and_keeps_route_after_failed_upload(
    deployment: Path, monkeypatch: pytest.MonkeyPatch
):
    account_root = "/accounts/projects/project"
    room = f"{account_root}/rooms/docs"
    service = {}
    routes = {}
    blobs: dict[str, bytes] = {}
    directories: set[str] = set()
    mutations = []
    fail_upload = False
    source = deployment / "source.html"
    index = deployment / "dist/index.html"
    index.rename(source)
    (deployment / "dist").rmdir()
    manifest = deployment / ".meshagent/deploy.yaml"
    manifest.write_text(
        manifest.read_text()
        + "scripts:\n  predeploy: mkdir -p dist && cp source.html dist/index.html\n"
        + "  postdeploy: touch published\n"
    )

    async def handle(request: web.Request) -> web.Response:
        nonlocal service
        path, method = request.path, request.method
        if path == "/config":
            return web.json_response({"domains": {"files": api_url}})
        if path == room:
            return web.json_response({"id": "room-id", "name": "docs", "metadata": {}})
        if path in {f"{room}/services", f"{room}/services/helper-id"}:
            mutations.append((method, path))
            service = {**await request.json(), "id": "helper-id"}
            return web.json_response({"id": "helper-id"})
        if path == f"{room}/services/by-name/helper":
            return web.json_response(service) if service else web.Response(status=404)
        if path == "/projects/project/rooms/docs/toolkits":
            return web.json_response(
                {"toolkits": [{"name": "helper", "description": "", "tools": []}]}
            )
        if path.startswith(f"{account_root}/routes"):
            if method == "GET":
                route = routes.get(path.rsplit("/", 1)[1])
                return (
                    web.json_response({"route": route})
                    if route
                    else web.Response(status=404)
                )
            spec = (await request.json())["spec"]
            directory = spec["paths"][0]["targetContent"]["subpath"]
            assert f"/project/rooms/docs/{directory}/index.html" in blobs
            mutations.append((method, path))
            routes[spec["domain"]] = {"domain": spec["domain"], "spec": spec}
            return web.json_response({})
        if path.startswith("/project/rooms/docs/"):
            if "list" in request.query:
                prefix = (
                    path.rstrip("/") + "/" + request.query["prefix"].rstrip("/") + "/"
                )
                entries = [
                    {
                        "name": name.removeprefix(prefix),
                        "is_folder": False,
                        "size": len(data),
                    }
                    for name, data in blobs.items()
                    if name.startswith(prefix) and "/" not in name.removeprefix(prefix)
                ]
                return web.json_response({"entries": entries})
            if method == "POST":
                directories.add(path)
                return web.Response(status=204)
            if method == "PUT":
                body = await request.read()
                if fail_upload and path.endswith("/index.html"):
                    return web.Response(status=503)
                mutations.append((method, path))
                blobs[path] = body
                return web.Response(status=204)
            if path in directories:
                return web.Response(headers={"X-Meshagent-Is-Folder": "true"})
            if path in blobs:
                return web.Response(body=blobs[path])
        return web.Response(status=404)

    application = web.Application()
    application.router.add_route("*", "/{tail:.*}", handle)
    runner = web.AppRunner(application)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    api_url = f"http://127.0.0.1:{runner.addresses[0][1]}"
    monkeypatch.setenv("MESHAGENT_API_URL", api_url)
    monkeypatch.setenv("MESHAGENT_API_KEY", "ma-test-token")
    kwargs = dict(pack=str(deployment), project_id="project", room="docs")

    try:
        await image.deploy_image(**kwargs)
        route = routes["docs.example.com"]
        assert route["spec"]["metadata"]["annotations"][SITE_REVISION]
        content = route["spec"]["paths"][0]["targetContent"]
        assert content["index"] and content["iap"]
        assert blobs["/project/rooms/docs/assets/sample.txt"] == b"data"
        assert mutations[-1] == ("POST", f"{account_root}/routes")
        assert (deployment / "published").exists()

        mutations.clear()
        await image.deploy_image(**kwargs)
        assert mutations == []

        toolkit = deployment / "toolkits/echo.yml"
        toolkit.write_text(
            toolkit.read_text().replace("Echo an input", "Echo the input")
        )
        source.write_text("again")
        (deployment / "published").unlink()
        fail_upload = True
        with pytest.raises(ServerError, match="503"):
            await image.deploy_image(**kwargs)
        assert routes["docs.example.com"] == route
        assert mutations == [("PUT", f"{room}/services/helper-id")]
        assert not (deployment / "published").exists()
    finally:
        await runner.cleanup()
