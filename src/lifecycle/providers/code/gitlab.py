"""GitLab.com and self-managed GitLab."""
from urllib.parse import quote

from pydantic import Field, SecretStr

from src.lifecycle.contracts import CodeHost, ProviderOptions, PullRequest
from src.lifecycle.http import ApiClient
from src.lifecycle.polling import poll
from src.lifecycle.registry import register

_STATES = {"opened": "open", "locked": "open", "merged": "merged", "closed": "closed"}
_UNSETTLED = {"unchecked", "checking", "preparing", "approvals_syncing"}


class GitLabOptions(ProviderOptions):
    url: str = "https://gitlab.com"
    project: str = Field(description="Full project path, for example group/project")
    token: SecretStr
    squash: bool = True


@register("code")
class GitLab(CodeHost):
    name = "gitlab"
    Options = GitLabOptions
    options: GitLabOptions

    def __init__(self, options: GitLabOptions):
        super().__init__(options)
        self._project = f"/projects/{quote(options.project, safe='')}"
        self._api = ApiClient(
            f"{options.url.rstrip('/')}/api/v4",
            headers={"PRIVATE-TOKEN": options.token.get_secret_value()},
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    @property
    def clone_url(self) -> str:
        return f"{self.options.url.rstrip('/')}/{self.options.project}.git"

    def git_credentials(self) -> tuple[str, str]:
        return "oauth2", self.options.token.get_secret_value()

    async def default_branch(self) -> str:
        return (await self._api.json("GET", self._project))["default_branch"]

    async def find_open_pr(self, head_branch: str) -> PullRequest | None:
        found = await self._api.json(
            "GET",
            f"{self._project}/merge_requests",
            params={"state": "opened", "source_branch": head_branch},
        )
        return _pull(found[0]) if found else None

    async def create_pr(
        self, *, head_branch: str, base_branch: str, title: str, body: str
    ) -> PullRequest:
        payload = {
            "source_branch": head_branch,
            "target_branch": base_branch,
            "title": title,
            "description": body,
        }
        return _pull(await self._api.json("POST", f"{self._project}/merge_requests", json=payload))

    async def _merge_request(self, pr_id: str) -> dict:
        return await self._api.json("GET", f"{self._project}/merge_requests/{pr_id}")

    async def get_pr(self, pr_id: str) -> PullRequest:
        return _pull(await self._merge_request(pr_id))

    async def comment(self, pr_id: str, body: str) -> None:
        await self._api.request(
            "POST", f"{self._project}/merge_requests/{pr_id}/notes", json={"body": body}
        )

    async def merge(self, pr_id: str, expected_head_sha: str) -> PullRequest:
        # GitLab works out mergeability in the background and rejects merges until it is known.
        await poll(
            lambda: self._merge_request(pr_id),
            lambda request: request.get("detailed_merge_status") not in _UNSETTLED,
            timeout=60,
            interval=3,
        )
        merged = await self._api.json(
            "PUT",
            f"{self._project}/merge_requests/{pr_id}/merge",
            json={"sha": expected_head_sha, "squash": self.options.squash},
        )
        return _pull(merged)


def _pull(request: dict) -> PullRequest:
    merged = request["state"] == "merged"
    merge_sha = request.get("merge_commit_sha") or request.get("squash_commit_sha") or request["sha"]
    return PullRequest(
        id=str(request["iid"]),
        url=request["web_url"],
        head_branch=request["source_branch"],
        base_branch=request["target_branch"],
        head_sha=request["sha"],
        state=_STATES[request["state"]],
        merge_sha=merge_sha if merged else None,
    )
