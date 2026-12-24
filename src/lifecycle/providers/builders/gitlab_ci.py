"""GitLab CI/CD. For code hosted elsewhere, point `project` at a pull mirror (paid tiers)."""
from urllib.parse import quote

from pydantic import Field, SecretStr

from src.lifecycle.contracts import Builder, BuildRun, ProviderOptions, RunState
from src.lifecycle.http import ApiClient, tail
from src.lifecycle.registry import register

_STATES = {
    "success": RunState.SUCCEEDED,
    "failed": RunState.FAILED,
    "canceled": RunState.CANCELLED,
    "skipped": RunState.CANCELLED,
    "running": RunState.RUNNING,
    "canceling": RunState.RUNNING,
}


class GitLabCIOptions(ProviderOptions):
    url: str = "https://gitlab.com"
    project: str = Field(description="Project path or numeric ID")
    token: SecretStr
    variables: dict[str, str] = Field(default_factory=dict)
    sync_mirror: bool = Field(default=False, description="Refresh the pull mirror before building")


@register("builders")
class GitLabCI(Builder):
    name = "gitlab_ci"
    Options = GitLabCIOptions
    options: GitLabCIOptions

    def __init__(self, options: GitLabCIOptions):
        super().__init__(options)
        self._project = f"/projects/{quote(options.project, safe='')}"
        self._api = ApiClient(
            f"{options.url.rstrip('/')}/api/v4",
            headers={"PRIVATE-TOKEN": options.token.get_secret_value()},
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    async def find_run(self, *, branch: str, commit_sha: str) -> BuildRun | None:
        if self.options.sync_mirror:
            await self._api.request("POST", f"{self._project}/mirror/pull", idempotent=True)
        found = await self._api.json(
            "GET", f"{self._project}/pipelines", params={"sha": commit_sha, "per_page": 1}
        )
        return _run(found[0]) if found else None

    async def trigger(self, *, branch: str, commit_sha: str) -> BuildRun:
        variables = [{"key": key, "value": value} for key, value in self.options.variables.items()]
        return _run(
            await self._api.json(
                "POST", f"{self._project}/pipeline", json={"ref": branch, "variables": variables}
            )
        )

    async def get(self, run_id: str) -> BuildRun:
        return _run(await self._api.json("GET", f"{self._project}/pipelines/{run_id}"))

    async def failure_logs(self, run_id: str, max_chars: int = 20_000) -> str:
        jobs = await self._api.json(
            "GET",
            f"{self._project}/pipelines/{run_id}/jobs",
            params={"scope[]": "failed", "per_page": 100},
        )
        jobs = [job for job in jobs if not job.get("allow_failure")]
        sections = []
        for job in jobs:
            response = await self._api.request(
                "GET", f"{self._project}/jobs/{job['id']}/trace", allow=(404,), follow_redirects=True
            )
            text = response.text if response.is_success else "(no log)"
            sections.append(f"### {job['stage']} / {job['name']}\n{tail(text, max_chars // len(jobs))}")
        return "\n\n".join(sections)

    async def cancel(self, run_id: str) -> None:
        await self._api.request("POST", f"{self._project}/pipelines/{run_id}/cancel")


def _run(pipeline: dict) -> BuildRun:
    return BuildRun(
        id=str(pipeline["id"]),
        state=_STATES.get(pipeline["status"], RunState.PENDING),
        url=pipeline.get("web_url"),
        commit_sha=pipeline.get("sha"),
        detail=pipeline["status"],
    )
