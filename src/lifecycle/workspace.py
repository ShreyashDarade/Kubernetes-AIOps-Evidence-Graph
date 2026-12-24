"""A git checkout for one incident.

Git's metadata lives outside the checkout, so an agent that can edit files in the checkout
cannot reach hooks, remotes or configuration. The token goes to git through its environment
and is never written to a URL, a config file or the command line.
"""
import fnmatch
import os
import shutil
import stat
from pathlib import Path

from src.config import settings
from src.lifecycle.config import ProjectConfig
from src.lifecycle.contracts import CodeHost
from src.lifecycle.processes import CommandError, clean_env, run
from src.lifecycle.redaction import Redactor, find_secrets

_CREDENTIAL_HELPER = (
    '!f() { test "$1" = get && printf "username=%s\\npassword=%s\\n" "$GIT_USER" "$GIT_TOKEN"; }; f'
)


class Workspace:
    def __init__(self, incident_id: str, host: CodeHost):
        self.root = Path(settings.lifecycle_workdir).resolve() / incident_id
        self.repo = self.root / "repo"
        self.env_dir = self.root / "env"
        self._git_dir = self.root / "git"
        self._host = host

    async def _git(self, *args: str, network: bool = False, timeout: float = 120) -> str:
        config = {
            "core.hooksPath": os.devnull,
            "core.autocrlf": "false",
            "core.longpaths": "true",
            "credential.helper": "",
        }
        env = {
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
        pairs = list(config.items())
        if network:
            pairs.append(("credential.helper", _CREDENTIAL_HELPER))
            env["GIT_USER"], env["GIT_TOKEN"] = self._host.git_credentials()
        env["GIT_CONFIG_COUNT"] = str(len(pairs))
        for index, (key, value) in enumerate(pairs):
            env[f"GIT_CONFIG_KEY_{index}"], env[f"GIT_CONFIG_VALUE_{index}"] = key, value
        if args[0] != "clone":
            env["GIT_DIR"], env["GIT_WORK_TREE"] = str(self._git_dir), str(self.repo)
        cwd = self.root if args[0] == "clone" else self.repo
        code, output = await run(["git", *args], cwd=cwd, env=clean_env(env), timeout=timeout)
        if code:
            raise CommandError(f"git {args[0]} failed: {Redactor().text(output[-1500:])}")
        return output

    async def prepare(self, base_branch: str, work_branch: str) -> str:
        """Start from a clean clone. Returns the commit the fix will be based on."""
        self.remove()
        self.root.mkdir(parents=True)
        await self._git(
            "clone", "--branch", base_branch, "--separate-git-dir", str(self._git_dir),
            self._host.clone_url, str(self.repo), network=True, timeout=600,
        )  # fmt: skip
        (self.repo / ".git").unlink()
        await self._git("checkout", "-B", work_branch)
        return await self.head()

    async def head(self) -> str:
        return (await self._git("rev-parse", "HEAD")).strip()

    async def reset(self) -> None:
        """Discard uncommitted changes."""
        await self._git("reset", "--hard", "HEAD")
        await self._git("clean", "-fd")

    async def diff(self) -> str:
        """Everything not yet committed, new files included."""
        await self._git("add", "--all")
        return await self._git("diff", "--cached", "--no-ext-diff", "--no-textconv")

    async def problems(self, project: ProjectConfig) -> list[str]:
        """Fixed rules a change must pass before anything else looks at it."""
        diff = await self.diff()
        rows = (await self._git("diff", "--cached", "--numstat", "--no-renames")).splitlines()
        if not rows:
            return ["No files were changed"]
        found, lines = [], 0
        for row in rows:
            added, removed, path = row.split("\t", 2)
            if added == "-":
                found.append(f"{path}: binary files may not be changed")
                continue
            lines += int(added) + int(removed)
            names = (path, path.rsplit("/", 1)[-1])
            if any(fnmatch.fnmatch(name, rule) for name in names for rule in project.protected_paths):
                found.append(f"{path}: this path is protected")
        limits = project.limits
        if len(rows) > limits.changed_files:
            found.append(f"{len(rows)} files changed; the limit is {limits.changed_files}")
        if lines > limits.changed_lines:
            found.append(f"{lines} lines changed; the limit is {limits.changed_lines}")
        added_text = "\n".join(line[1:] for line in diff.splitlines() if line.startswith("+"))
        found += [f"The change contains a secret ({kind})" for kind in find_secrets(added_text)]
        return found

    async def commit(self, message: str, author: str, email: str) -> str:
        await self._git("add", "--all")
        await self._git(
            "-c", f"user.name={author}", "-c", f"user.email={email}", "commit", "-m", message
        )
        return await self.head()

    async def push(self, branch: str) -> None:
        """Force is limited to the bot's own branch, and only if nobody else moved it."""
        if not branch.startswith("autofix/"):
            raise ValueError(f"Refusing to push to {branch}")
        await self._git("fetch", "origin", network=True, timeout=300)
        await self._git(
            "push", "--force-with-lease", "origin", f"HEAD:refs/heads/{branch}",
            network=True, timeout=300,
        )  # fmt: skip

    async def revert(self, commit_sha: str, base_branch: str, branch: str, author: str, email: str) -> str:
        """Create `branch` from the latest base branch with `commit_sha` undone."""
        await self._git("fetch", "origin", network=True, timeout=300)
        await self._git("checkout", "--force", "-B", branch, f"origin/{base_branch}")
        parents = (await self._git("rev-list", "--parents", "-n", "1", commit_sha)).split()
        mainline = ["-m", "1"] if len(parents) > 2 else []
        await self._git(
            "-c", f"user.name={author}", "-c", f"user.email={email}",
            "revert", "--no-edit", *mainline, commit_sha,
        )  # fmt: skip
        return await self.head()

    def remove(self) -> None:
        def make_writable(function, path, _):  # git marks its object files read-only on Windows
            os.chmod(path, stat.S_IWRITE)
            function(path)

        if self.root.exists():
            shutil.rmtree(self.root, onerror=make_writable)
