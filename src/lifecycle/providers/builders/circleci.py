"""CircleCI cloud. A run is a pipeline, whose outcome is the combined state of its workflows."""
import asyncio

from pydantic import Field, SecretStr

from src.lifecycle.contracts import Builder, BuildRun, ProviderError, ProviderOptions, RunState
from src.lifecycle.http import ApiClient, tail
from src.lifecycle.registry import register

_FAILED = {"failed", "error", "unauthorized"}
_STOPPED = {"canceled", "not_run"}


class CircleCIOptions(ProviderOptions):
    url: str = "https://circleci.com"
    project_slug: str = Field(pattern=r"^[^/]+/[^/]+/[^/]+$", description="For example gh/org/repo")
    definition_id: str = Field(description="Pipeline definition ID, from Project Settings > Pipelines")
    token: SecretStr = Field(description="Personal API token; project tokens do not work")
    parameters: dict[str, str | int | bool] = Field(default_factory=dict)


@register("builders")
class CircleCI(Builder):
    name = "circleci"
    Options = CircleCIOptions
    options: CircleCIOptions

    def __init__(self, options: CircleCIOptions):
        super().__init__(options)
        self._project = f"/api/v2/project/{options.project_slug}"
        self._api = ApiClient(
            options.url, headers={"Authorization": f"Bearer {options.token.get_secret_value()}"}
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    async def find_run(self, *, branch: str, commit_sha: str) -> BuildRun | None:
        body = await self._api.json("GET", f"{self._project}/pipeline", params={"branch": branch})
        for pipeline in body["items"]:
            if (pipeline.get("vcs") or {}).get("revision") == commit_sha:
                return await self.get(pipeline["id"])
        return None

    async def trigger(self, *, branch: str, commit_sha: str) -> BuildRun:
        body = await self._api.json(
            "POST",
            f"{self._project}/pipeline/run",
            json={
                "definition_id": self.options.definition_id,
                "config": {"branch": branch},
                "checkout": {"branch": branch},
                "parameters": self.options.parameters,
            },
        )
        if "id" not in body:
            raise ProviderError(f"CircleCI did not start a pipeline: {body.get('message')}")
        return BuildRun(id=body["id"], state=RunState.PENDING)

    async def _workflows(self, run_id: str) -> list[dict]:
        return (await self._api.json("GET", f"/api/v2/pipeline/{run_id}/workflow"))["items"]

    async def get(self, run_id: str) -> BuildRun:
        pipeline, workflows = await asyncio.gather(
            self._api.json("GET", f"/api/v2/pipeline/{run_id}"), self._workflows(run_id)
        )
        statuses = {workflow["status"] for workflow in workflows}
        if pipeline["state"] == "errored" or statuses & _FAILED:
            state = RunState.FAILED
        elif not statuses:
            state = RunState.PENDING
        elif statuses == {"success"}:
            state = RunState.SUCCEEDED
        elif statuses <= _STOPPED | {"success"}:
            state = RunState.CANCELLED
        else:
            state = RunState.RUNNING
        errors = "; ".join(e["message"] for e in pipeline.get("errors") or [])
        return BuildRun(
            id=run_id,
            state=state,
            url=f"https://app.circleci.com/pipelines/{self.options.project_slug}/{pipeline['number']}",
            commit_sha=(pipeline.get("vcs") or {}).get("revision"),
            detail=errors or ", ".join(sorted(statuses)) or pipeline["state"],
        )

    async def failure_logs(self, run_id: str, max_chars: int = 20_000) -> str:
        """Step output is only available from API v3."""
        sections = []
        for workflow in await self._workflows(run_id):
            jobs = await self._api.json("GET", f"/api/v2/workflow/{workflow['id']}/job")
            for job in jobs["items"]:
                if job["status"] in ("failed", "timedout", "infrastructure_fail"):
                    sections += await self._job_logs(job)
        if not sections:
            return (await self.get(run_id)).detail or ""
        return "\n\n".join(tail(section, max_chars // len(sections)) for section in sections)

    async def _job_logs(self, job: dict) -> list[str]:
        path = f"/api/v3/jobs/{job['id']}"
        attributes = (await self._api.json("GET", path))["data"]["attributes"]
        sections = []
        for index, execution in enumerate(attributes.get("parallel_executions") or []):
            for step in execution["steps"]:
                if step["outcome"] not in ("failed", "errored"):
                    continue
                params = {"filter[step_num]": step["num"], "filter[execution]": index}
                output, errors = await asyncio.gather(
                    self._api.request("GET", f"{path}/stdout", params=params, follow_redirects=True),
                    self._api.request("GET", f"{path}/stderr", params=params, follow_redirects=True),
                )
                sections.append(f"### {job['name']} / {step['name']}\n{output.text}\n{errors.text}")
        return sections

    async def cancel(self, run_id: str) -> None:
        for workflow in await self._workflows(run_id):
            if workflow["status"] in ("running", "on_hold", "failing"):
                await self._api.request("POST", f"/api/v2/workflow/{workflow['id']}/cancel")
