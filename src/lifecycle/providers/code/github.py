"""GitHub and GitHub Enterprise Server."""
from pydantic import Field, SecretStr

from src.lifecycle.contracts import CodeHost, ProviderError, ProviderOptions, PullRequest
from src.lifecycle.http import ApiClient
from src.lifecycle.registry import register


class GitHubOptions(ProviderOptions):
    url: str = "https://github.com"
    api_url: str = "https://api.github.com"
    repository: str = Field(pattern=r"^[\w.\-]+/[\w.\-]+$", description="owner/name")
    token: SecretStr
    merge_method: str = Field(default="squash", pattern="^(merge|squash|rebase)$")


@register("code")
class GitHub(CodeHost):
    name = "github"
    Options = GitHubOptions
    options: GitHubOptions

    def __init__(self, options: GitHubOptions):
        super().__init__(options)
        self._repo = f"/repos/{options.repository}"
        self._api = ApiClient(
            options.api_url,
            headers={
                "Authorization": f"Bearer {options.token.get_secret_value()}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2026-03-10",
            },
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    @property
    def clone_url(self) -> str:
        return f"{self.options.url.rstrip('/')}/{self.options.repository}.git"

    def git_credentials(self) -> tuple[str, str]:
        return "x-access-token", self.options.token.get_secret_value()

    async def default_branch(self) -> str:
        return (await self._api.json("GET", self._repo))["default_branch"]

    async def find_open_pr(self, head_branch: str) -> PullRequest | None:
        owner = self.options.repository.split("/")[0]
        found = await self._api.json(
            "GET", f"{self._repo}/pulls", params={"state": "open", "head": f"{owner}:{head_branch}"}
        )
        return _pull(found[0]) if found else None

    async def create_pr(
        self, *, head_branch: str, base_branch: str, title: str, body: str
    ) -> PullRequest:
        payload = {"title": title, "head": head_branch, "base": base_branch, "body": body}
        return _pull(await self._api.json("POST", f"{self._repo}/pulls", json=payload))

    async def get_pr(self, pr_id: str) -> PullRequest:
        pull = _pull(await self._api.json("GET", f"{self._repo}/pulls/{pr_id}"))
        if pull.state == "merged":
            pull.merge_sha = await self._merge_commit(pr_id)
        return pull

    async def _merge_commit(self, pr_id: str) -> str | None:
        """This API version no longer puts the merge commit on the pull request itself."""
        page = 1
        while events := await self._api.json(
            "GET", f"{self._repo}/issues/{pr_id}/events", params={"per_page": 100, "page": page}
        ):
            for event in events:
                if event["event"] == "merged":
                    return event["commit_id"]
            page += 1
        return None

    async def comment(self, pr_id: str, body: str) -> None:
        await self._api.request("POST", f"{self._repo}/issues/{pr_id}/comments", json={"body": body})

    async def merge(self, pr_id: str, expected_head_sha: str) -> PullRequest:
        result = await self._api.json(
            "PUT",
            f"{self._repo}/pulls/{pr_id}/merge",
            json={"sha": expected_head_sha, "merge_method": self.options.merge_method},
        )
        if not result.get("merged"):
            raise ProviderError(f"GitHub did not merge the pull request: {result.get('message')}")
        return await self.get_pr(pr_id)


def _pull(pull: dict) -> PullRequest:
    merged = bool(pull.get("merged_at"))
    return PullRequest(
        id=str(pull["number"]),
        url=pull["html_url"],
        head_branch=pull["head"]["ref"],
        base_branch=pull["base"]["ref"],
        head_sha=pull["head"]["sha"],
        state="merged" if merged else pull["state"],
    )
