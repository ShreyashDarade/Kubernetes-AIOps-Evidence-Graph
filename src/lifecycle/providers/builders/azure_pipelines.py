"""Azure Pipelines. Use an organization-scoped PAT: global PATs stop working on 2027-01-27."""
from pydantic import Field, SecretStr

from src.lifecycle.contracts import Builder, BuildRun, ProviderOptions, RunState
from src.lifecycle.http import ApiClient, tail
from src.lifecycle.registry import register

_API = {"api-version": "7.1"}
_RESULTS = {"succeeded": RunState.SUCCEEDED, "canceled": RunState.CANCELLED}


class AzurePipelinesOptions(ProviderOptions):
    url: str = "https://dev.azure.com"
    organization: str
    project: str
    pipeline_id: int
    token: SecretStr
    parameters: dict[str, str] = Field(default_factory=dict)


@register("builders")
class AzurePipelines(Builder):
    name = "azure_pipelines"
    Options = AzurePipelinesOptions
    options: AzurePipelinesOptions

    def __init__(self, options: AzurePipelinesOptions):
        super().__init__(options)
        self._api = ApiClient(
            f"{options.url.rstrip('/')}/{options.organization}/{options.project}/_apis",
            auth=("", options.token.get_secret_value()),
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    async def find_run(self, *, branch: str, commit_sha: str) -> BuildRun | None:
        """There is no commit filter, so match the branch's latest builds here."""
        body = await self._api.json(
            "GET",
            "/build/builds",
            params={
                **_API,
                "definitions": self.options.pipeline_id,
                "branchName": f"refs/heads/{branch}",
                "$top": 50,
            },
        )
        return next((_run(b) for b in body["value"] if b.get("sourceVersion") == commit_sha), None)

    async def trigger(self, *, branch: str, commit_sha: str) -> BuildRun:
        source = {"refName": f"refs/heads/{branch}", "version": commit_sha}
        body = await self._api.json(
            "POST",
            f"/pipelines/{self.options.pipeline_id}/runs",
            params=_API,
            json={
                "resources": {"repositories": {"self": source}},
                "templateParameters": self.options.parameters,
            },
        )
        return await self.get(str(body["id"]))

    async def get(self, run_id: str) -> BuildRun:
        return _run(await self._api.json("GET", f"/build/builds/{run_id}", params=_API))

    async def failure_logs(self, run_id: str, max_chars: int = 20_000) -> str:
        timeline = await self._api.json("GET", f"/build/builds/{run_id}/timeline", params=_API)
        failed = [r for r in timeline["records"] if r.get("result") == "failed" and r.get("log")]
        # A failed job repeats its tasks' output, so prefer the tasks themselves.
        records = [r for r in failed if r.get("type") == "Task"] or failed
        sections = []
        for record in records:
            response = await self._api.request(
                "GET",
                f"/build/builds/{run_id}/logs/{record['log']['id']}",
                params=_API,
                headers={"Accept": "text/plain"},
            )
            sections.append(f"### {record['name']}\n{tail(response.text, max_chars // len(records))}")
        return "\n\n".join(sections)

    async def cancel(self, run_id: str) -> None:
        await self._api.request(
            "PATCH", f"/build/builds/{run_id}", params=_API, json={"status": "cancelling"}
        )


def _run(build: dict) -> BuildRun:
    if build["status"] == "completed":
        state = _RESULTS.get(build.get("result"), RunState.FAILED)
    elif build["status"] in ("inProgress", "cancelling"):
        state = RunState.RUNNING
    else:
        state = RunState.PENDING
    return BuildRun(
        id=str(build["id"]),
        state=state,
        url=((build.get("_links") or {}).get("web") or {}).get("href"),
        commit_sha=build.get("sourceVersion"),
        detail=build.get("result") or build["status"],
    )
