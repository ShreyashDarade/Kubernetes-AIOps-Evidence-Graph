"""Subprocess helpers: a scrubbed environment and reliable cleanup of whole process trees."""
import asyncio
import os
import shutil
import signal
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import IO, Any

# Enough to find and run programs. API keys, tokens and cloud credentials are left out.
_PASSED_THROUGH = (
    "PATH", "PATHEXT", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "WINDIR", "TEMP", "TMP", "TMPDIR",
    "HOME", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "LANG", "LC_ALL",
)  # fmt: skip


class CommandError(RuntimeError):
    pass


def clean_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    kept = {key: os.environ[key] for key in _PASSED_THROUGH if key in os.environ}
    return {**kept, **(extra or {})}


async def spawn(
    command: Sequence[str], *, cwd: Path, env: Mapping[str, str], output: IO[bytes] | int
) -> asyncio.subprocess.Process:
    program = shutil.which(command[0], path=env.get("PATH"))
    if program is None:
        raise CommandError(f"Command not found: {command[0]}")
    group: dict[str, Any] = (
        {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    return await asyncio.create_subprocess_exec(
        program,
        *command[1:],
        cwd=cwd,
        env=dict(env),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=output,
        stderr=asyncio.subprocess.STDOUT,
        **group,
    )


async def stop(process: asyncio.subprocess.Process) -> None:
    """Stop a process started by `spawn`, together with everything it started."""
    if process.returncode is None:
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill", "/T", "/F", "/PID", str(process.pid),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )  # fmt: skip
            await killer.wait()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    await process.wait()


async def run(
    command: Sequence[str], *, cwd: Path, env: Mapping[str, str], timeout: float
) -> tuple[int, str]:
    """Run to completion. Returns the exit code and the combined output."""
    process = await spawn(command, cwd=cwd, env=env, output=asyncio.subprocess.PIPE)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), timeout)
    except TimeoutError as exc:
        raise CommandError(f"{command[0]} did not finish within {timeout:.0f}s") from exc
    finally:
        await stop(process)
    return process.returncode or 0, output.decode(errors="replace")
