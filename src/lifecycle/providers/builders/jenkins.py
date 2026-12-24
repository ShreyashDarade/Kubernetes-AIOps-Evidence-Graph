"""Jenkins. Triggering returns a queue item, which becomes a build once an executor is free.

IDs are `queue:<n>` or `build:<n>`. Left queue items are kept for only five minutes, so poll
at least that often. A parameterised job must check out the ref passed in `ref_parameter`.
"""
import re
from typing import Any
from urllib.parse import quote

from pydantic import Field, SecretStr

from src.lifecycle.contracts import Builder, BuildRun, ProviderError, ProviderOptions, RunState
from src.lifecycle.http import ApiClient, tail
from src.lifecycle.registry import register

_RESULTS = {
    "SUCCESS": RunState.SUCCEEDED,
    "ABORTED": RunState.CANCELLED,
    "NOT_BUILT": RunState.CANCELLED,
}
_BUILD_FIELDS = "number,building,result,url,actions[lastBuiltRevision[SHA1],parameters[name,value]]"


class JenkinsOptions(ProviderOptions):
    url: str
    job: str = Field(description="Job path, for example folder/my-service")
    username: str
    api_token: SecretStr
    ref_parameter: str = "GIT_REF"
    sha_parameter: str | None = Field(default=None, description="Also pass the commit SHA here")
    parameters: dict[str, str] = Field(default_factory=dict)


@register("builders")
class Jenkins(Builder):
    name = "jenkins"
    Options = JenkinsOptions
    options: JenkinsOptions

    def __init__(self, options: JenkinsOptions):
        super().__init__(options)
        self._job = "".join(f"/job/{quote(part, safe='')}" for part in options.job.strip("/").split("/"))
        # API-token requests are exempt from CSRF crumbs.
        self._api = ApiClient(options.url, auth=(options.username, options.api_token.get_secret_value()))

    async def aclose(self) -> None:
        await self._api.aclose()

    async def find_run(self, *, branch: str, commit_sha: str) -> BuildRun | None:
        """Jenkins cannot search by commit, so match against the 50 latest builds."""
        body = await self._api.json(
            "GET", f"{self._job}/api/json", params={"tree": f"builds[{_BUILD_FIELDS}]{{0,50}}"}
        )
        builds = (self._run(build) for build in body.get("builds") or [])
        return next((run for run in builds if run.commit_sha == commit_sha), None)

    async def trigger(self, *, branch: str, commit_sha: str) -> BuildRun:
        parameters = {**self.options.parameters, self.options.ref_parameter: branch}
        if self.options.sha_parameter:
            parameters[self.options.sha_parameter] = commit_sha
        response = await self._api.request(
            "POST", f"{self._job}/buildWithParameters", data=parameters, allow=(302, 303)
        )
        match = re.search(r"/queue/item/(\d+)", response.headers.get("Location", ""))
        if not match:
            raise ProviderError("Jenkins accepted the request but returned no queue item")
        return BuildRun(id=f"queue:{match[1]}", state=RunState.PENDING)

    async def get(self, run_id: str) -> BuildRun:
        kind, _, number = run_id.partition(":")
        if kind == "queue":
            item = await self._api.json("GET", f"/queue/item/{number}/api/json")
            if item.get("cancelled"):
                return BuildRun(id=run_id, state=RunState.CANCELLED, detail="cancelled while queued")
            if not item.get("executable"):
                return BuildRun(id=run_id, state=RunState.PENDING, detail=item.get("why"))
            number = item["executable"]["number"]
        return self._run(
            await self._api.json("GET", f"{self._job}/{number}/api/json", params={"tree": _BUILD_FIELDS})
        )

    def _run(self, build: dict[str, Any]) -> BuildRun:
        result = build.get("result")
        finished = bool(result) and not build["building"]
        return BuildRun(
            id=f"build:{build['number']}",
            state=_RESULTS.get(result, RunState.FAILED) if finished else RunState.RUNNING,
            url=build.get("url"),
            commit_sha=self._commit(build, finished),
            detail=result,
        )

    def _commit(self, build: dict[str, Any], finished: bool) -> str | None:
        """A pipeline can record several checkouts, starting with the one its Jenkinsfile came
        from. Trust the requested commit once it was checked out, or else the last checkout."""
        actions = [action for action in build.get("actions") or [] if action]
        checkouts = [a["lastBuiltRevision"]["SHA1"] for a in actions if a.get("lastBuiltRevision")]
        parameters = {p["name"]: p.get("value") for a in actions for p in a.get("parameters") or []}
        requested = parameters.get(self.options.sha_parameter)
        if requested and requested in checkouts:
            return requested
        if requested and not finished:
            return None  # not checked out yet
        return checkouts[-1] if checkouts else None

    async def failure_logs(self, run_id: str, max_chars: int = 20_000) -> str:
        kind, _, number = run_id.partition(":")
        if kind == "queue":
            return "The build never left the Jenkins queue."
        response = await self._api.request("GET", f"{self._job}/{number}/consoleText")
        return tail(response.text, max_chars)

    async def cancel(self, run_id: str) -> None:
        kind, _, number = run_id.partition(":")
        if kind == "queue":
            await self._api.request(
                "POST", "/queue/cancelItem", params={"id": number}, allow=(302, 303, 404)
            )
        else:
            await self._api.request("POST", f"{self._job}/{number}/stop", allow=(302, 303))
