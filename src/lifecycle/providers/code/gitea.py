"""Gitea and Forgejo."""
from pydantic import Field, SecretStr

from src.lifecycle.contracts import CodeHost, ProviderOptions, PullRequest
from src.lifecycle.http import ApiClient
from src.lifecycle.polling import poll
from src.lifecycle.registry import register

_PAGE = 50


class GiteaOptions(ProviderOptions):
    url: str
    repository: str = Field(pattern=r"^[\w.\-]+/[\w.\-]+$", description="owner/name")
    username: str = Field(description="User that owns the token")
    token: SecretStr
    merge_method: str = "squash"


@register("code")
class Gitea(CodeHost):
    name = "gitea"
    Options = GiteaOptions
    options: GiteaOptions

    def __init__(self, options: GiteaOptions):
        super().__init__(options)
        self._repo = f"/repos/{options.repository}"
        self._api = ApiClient(
            f"{options.url.rstrip('/')}/api/v1",
            headers={"Authorization": f"token {options.token.get_secret_value()}"},
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    @property
    def clone_url(self) -> str:
        return f"{self.options.url.rstrip('/')}/{self.options.repository}.git"

    def git_credentials(self) -> tuple[str, str]:
        return self.options.username, self.options.token.get_secret_value()

    async def default_branch(self) -> str:
        return (await self._api.json("GET", self._repo))["default_branch"]

    async def find_open_pr(self, head_branch: str) -> PullRequest | None:
        """Gitea's list has no filter for the source branch, so match here."""
        page = 1
        while True:
            pulls = await self._api.json(
                "GET", f"{self._repo}/pulls", params={"state": "open", "page": page, "limit": _PAGE}
            )
            for pull in pulls:
                if pull["head"]["ref"] == head_branch:
                    return _pull(pull)
            if not pulls:
                return None
            page += 1

    async def create_pr(
        self, *, head_branch: str, base_branch: str, title: str, body: str
    ) -> PullRequest:
        payload = {"head": head_branch, "base": base_branch, "title": title, "body": body}
        return _pull(await self._api.json("POST", f"{self._repo}/pulls", json=payload))

    async def get_pr(self, pr_id: str) -> PullRequest:
        return _pull(await self._api.json("GET", f"{self._repo}/pulls/{pr_id}"))

    async def comment(self, pr_id: str, body: str) -> None:
        await self._api.request("POST", f"{self._repo}/issues/{pr_id}/comments", json={"body": body})

    async def merge(self, pr_id: str, expected_head_sha: str) -> PullRequest:
        await self._api.request(
            "POST",
            f"{self._repo}/pulls/{pr_id}/merge",
            json={"Do": self.options.merge_method, "head_commit_id": expected_head_sha},
        )
        return await poll(
            lambda: self.get_pr(pr_id), lambda pull: pull.state == "merged", timeout=60, interval=2
        )


def _pull(pull: dict) -> PullRequest:
    return PullRequest(
        id=str(pull["number"]),
        url=pull["html_url"],
        head_branch=pull["head"]["ref"],
        base_branch=pull["base"]["ref"],
        head_sha=pull["head"]["sha"],
        state="merged" if pull.get("merged") else pull["state"],
        merge_sha=pull.get("merge_commit_sha") if pull.get("merged") else None,
    )
