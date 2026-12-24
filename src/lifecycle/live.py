"""Check a fix against a real running server.

The probe must fail in the expected way before the change and succeed after it. The probe is
fixed before any code is edited, and this module, not a model, decides the result.
"""
import asyncio
import socket
import tempfile
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from src.lifecycle.config import ProjectConfig, RunConfig
from src.lifecycle.processes import CommandError, clean_env, run, spawn, stop
from src.lifecycle.workspace import Workspace

_REPEATS = 3
_LOG_LIMIT = 20_000


class Probe(BaseModel):
    """One HTTP request that shows the failure, and what a correct answer looks like."""

    model_config = ConfigDict(extra="forbid")

    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(pattern=r"^/([^/].*)?$", description="Path only, starting with a single slash")
    query: dict[str, str] = Field(default_factory=dict)
    json_body: dict[str, Any] | list[Any] | None = None
    failure_status: int = Field(description="HTTP status returned while the bug exists")
    failure_log: str = Field(
        min_length=4,
        description="Exact text in the server log that identifies this bug, such as the exception type",
    )
    expected_status: int = Field(description="HTTP status a correct implementation returns")
    expected_text: str | None = Field(
        default=None, description="Text the correct response body must contain, if it is known"
    )


class LiveResult(BaseModel):
    passed: bool
    summary: str
    observations: list[str] = Field(default_factory=list)
    server_log: str = ""


class LiveServer:
    def __init__(self, base_url: str, log_path: Path):
        self.base_url = base_url
        self._log_path = log_path

    def log(self) -> str:
        return self._log_path.read_text(encoding="utf-8", errors="replace")


def _fill(command: list[str], **values: str) -> list[str]:
    for name, value in values.items():
        command = [part.replace(f"{{{name}}}", value) for part in command]
    return command


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _environment(config: RunConfig) -> dict[str, str]:
    defaults = {"PYTHONUNBUFFERED": "1", "PYTHONDONTWRITEBYTECODE": "1"}
    return clean_env({**defaults, **config.env})


async def install(config: RunConfig, workspace: Workspace) -> None:
    """Run the project's setup commands once per checkout."""
    if not config.allow_unsandboxed:
        raise PermissionError(
            "Running the service needs run.allow_unsandboxed: true, because it runs without isolation"
        )
    for command in config.setup:
        filled = _fill(command, env_dir=str(workspace.env_dir))
        code, output = await run(
            filled, cwd=workspace.repo, env=_environment(config), timeout=config.setup_timeout
        )
        if code:
            raise CommandError(f"Setup command {filled[0]} failed:\n{output[-3000:]}")


@asynccontextmanager
async def serve(config: RunConfig, workspace: Workspace) -> AsyncIterator[LiveServer]:
    """Start the service on a free local port and stop its whole process tree afterwards."""
    if not config.allow_unsandboxed:
        raise PermissionError("run.allow_unsandboxed is not enabled for this project")
    port = _free_port()
    command = _fill(config.start, port=str(port), env_dir=str(workspace.env_dir))
    with tempfile.NamedTemporaryFile(dir=workspace.root, suffix=".log", delete=False) as log:
        process = await spawn(command, cwd=workspace.repo, env=_environment(config), output=log)
        server = LiveServer(f"http://127.0.0.1:{port}", Path(log.name))
        try:
            await _wait_healthy(server, process, config)
            yield server
        finally:
            await stop(process)


async def _wait_healthy(
    server: LiveServer, process: asyncio.subprocess.Process, config: RunConfig
) -> None:
    deadline = time.monotonic() + config.startup_timeout
    async with httpx.AsyncClient(base_url=server.base_url, timeout=5, trust_env=False) as client:
        while time.monotonic() < deadline:
            if process.returncode is not None:
                raise CommandError(f"The service exited while starting:\n{server.log()[-3000:]}")
            try:
                if (await client.get(config.health_path)).is_success:
                    return
            except httpx.TransportError:
                pass
            await asyncio.sleep(0.5)
    raise CommandError(
        f"The service was not healthy within {config.startup_timeout}s:\n{server.log()[-3000:]}"
    )


async def _send(client: httpx.AsyncClient, probe: Probe) -> httpx.Response:
    return await client.request(probe.method, probe.path, params=probe.query, json=probe.json_body)


async def _smoke(client: httpx.AsyncClient, project: ProjectConfig) -> list[str]:
    broken = []
    for check in project.smoke:
        response = await client.get(check.path)
        if response.status_code != check.status:
            broken.append(f"GET {check.path} returned {response.status_code}, expected {check.status}")
    return broken


async def reproduce(project: ProjectConfig, workspace: Workspace, probe: Probe) -> LiveResult:
    """Pass only if the unpatched service fails, every time, in exactly the way described."""
    async with serve(project.run, workspace) as server:
        async with httpx.AsyncClient(base_url=server.base_url, timeout=30, trust_env=False) as client:
            broken = await _smoke(client, project)
            already_logged = probe.failure_log in server.log()
            responses = [await _send(client, probe) for _ in range(_REPEATS)]
        await asyncio.sleep(0.5)
        log = server.log()
    seen = [f"{probe.method} {probe.path} -> {r.status_code}: {r.text[:300]}" for r in responses]
    if broken:
        summary = "Smoke checks already fail without any change: " + "; ".join(broken)
    elif already_logged:
        summary = f"{probe.failure_log!r} is in the log before the request, so it proves nothing"
    elif any(r.status_code != probe.failure_status for r in responses):
        summary = f"The request did not return {probe.failure_status} every time"
    elif probe.failure_log not in log:
        summary = f"{probe.failure_log!r} did not appear in the server log"
    else:
        summary = f"Reproduced {_REPEATS} times"
        return LiveResult(passed=True, summary=summary, observations=seen, server_log=log[-_LOG_LIMIT:])
    return LiveResult(passed=False, summary=summary, observations=seen, server_log=log[-_LOG_LIMIT:])


async def verify(project: ProjectConfig, workspace: Workspace, probe: Probe) -> LiveResult:
    """Pass only if the patched service answers correctly and nothing else broke."""
    try:
        async with serve(project.run, workspace) as server:
            result = await check_url(project, server.base_url, probe)
            await asyncio.sleep(0.5)
            log = server.log()
    except CommandError as exc:
        return LiveResult(passed=False, summary=str(exc))
    result.server_log = log[-_LOG_LIMIT:]
    if result.passed and probe.failure_log in log:
        result.passed = False
        result.summary = f"The response was right, but {probe.failure_log!r} is still being logged"
    return result


async def check_url(project: ProjectConfig, base_url: str, probe: Probe | None) -> LiveResult:
    """Send the probe, if any, and the smoke checks to a running service, local or deployed."""
    try:
        async with httpx.AsyncClient(base_url=base_url, timeout=30, trust_env=False) as client:
            responses = [await _send(client, probe) for _ in range(_REPEATS)] if probe else []
            broken = await _smoke(client, project)
    except httpx.TransportError as exc:
        return LiveResult(passed=False, summary=f"Request failed: {type(exc).__name__}: {exc}")
    seen = [f"{probe.method} {probe.path} -> {r.status_code}: {r.text[:300]}" for r in responses]
    if probe and any(r.status_code != probe.expected_status for r in responses):
        summary = f"Expected status {probe.expected_status}"
    elif probe and probe.expected_text and any(probe.expected_text not in r.text for r in responses):
        summary = f"The response does not contain {probe.expected_text!r}"
    elif broken:
        summary = "Other endpoints broke: " + "; ".join(broken)
    else:
        summary = f"{len(responses)} probe requests and {len(project.smoke)} smoke checks passed"
        return LiveResult(passed=True, summary=summary, observations=seen)
    return LiveResult(passed=False, summary=summary, observations=seen)
