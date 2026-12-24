"""GitHub Actions. The workflow must declare `on: workflow_dispatch` to be triggered directly."""
import re

from pydantic import Field, SecretStr

from src.lifecycle.contracts import Builder, BuildRun, ProviderOptions, RunState
from src.lifecycle.http import ApiClient, tail
from src.lifecycle.registry import register

_CONCLUSIONS = {
    "success": RunState.SUCCEEDED,
    "cancelled": RunState.CANCELLED,
    "skipped": RunState.CANCELLED,
}
_LOG_TIMESTAMP = re.compile(r"^\ufeff?\d{4}-\d\d-\d\dT[\d:.]+Z ", re.M)
_ERROR_MARK = "##[error]"


class GitHubActionsOptions(ProviderOptions):
    api_url: str = "https://api.github.com"
    repository: str = Field(pattern=r"^[\w.\-]+/[\w.\-]+$", description="owner/name")
    workflow: str = Field(description="Workflow file name, for example build.yml")
    token: SecretStr
    inputs: dict[str, str] = Field(default_factory=dict)


@register("builders")
class GitHubActions(Builder):
    name = "github_actions"
    Options = GitHubActionsOptions
    options: GitHubActionsOptions

    def __init__(self, options: GitHubActionsOptions):
        super().__init__(options)
        self._repo = f"/repos/{options.repository}"
        self._api = ApiClient(
            options.api_url,
            headers={
                "Authorization": f"Bearer {options.token.get_secret_value()}",
                "Accept": "application/vnd.github+json",
                # From this version on, a dispatch returns the ID of the run it created.
                "X-GitHub-Api-Version": "2026-03-10",
            },
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    async def find_run(self, *, branch: str, commit_sha: str) -> BuildRun | None:
        body = await self._api.json(
            "GET",
            f"{self._repo}/actions/workflows/{self.options.workflow}/runs",
            params={"head_sha": commit_sha, "branch": branch, "per_page": 1},
        )
        runs = body["workflow_runs"]
        return _run(runs[0]) if runs else None

    async def trigger(self, *, branch: str, commit_sha: str) -> BuildRun:
        body = await self._api.json(
            "POST",
            f"{self._repo}/actions/workflows/{self.options.workflow}/dispatches",
            json={"ref": branch, "inputs": self.options.inputs},
        )
        return BuildRun(id=str(body["workflow_run_id"]), state=RunState.PENDING, url=body["html_url"])

    async def get(self, run_id: str) -> BuildRun:
        return _run(await self._api.json("GET", f"{self._repo}/actions/runs/{run_id}"))

    async def failure_logs(self, run_id: str, max_chars: int = 20_000) -> str:
        body = await self._api.json(
            "GET",
            f"{self._repo}/actions/runs/{run_id}/jobs",
            params={"filter": "latest", "per_page": 100},
        )
        failed = [job for job in body["jobs"] if job["conclusion"] in ("failure", "timed_out")]
        sections = []
        for job in failed:
            steps = [s["name"] for s in job.get("steps") or [] if s["conclusion"] == "failure"]
            response = await self._api.request(
                "GET", f"{self._repo}/actions/jobs/{job['id']}/logs", follow_redirects=True
            )
            text = _LOG_TIMESTAMP.sub("", response.text)
            # Clean-up steps run after the failure, so end the excerpt just past the last error.
            position = text.rfind(_ERROR_MARK)
            if position >= 0:
                text = text[: position + 1000]
            text = tail(text, max_chars // len(failed))
            sections.append(f"### {job['name']} (failed: {', '.join(steps) or 'unknown step'})\n{text}")
        return "\n\n".join(sections)

    async def cancel(self, run_id: str) -> None:
        # 409 means the run has already finished.
        await self._api.request("POST", f"{self._repo}/actions/runs/{run_id}/cancel", allow=(409,))


def _run(run: dict) -> BuildRun:
    if run["status"] == "completed":
        state = _CONCLUSIONS.get(run["conclusion"], RunState.FAILED)
    elif run["status"] == "in_progress":
        state = RunState.RUNNING
    else:
        state = RunState.PENDING
    return BuildRun(
        id=str(run["id"]),
        state=state,
        url=run["html_url"],
        commit_sha=run["head_sha"],
        detail=run["conclusion"] or run["status"],
    )
