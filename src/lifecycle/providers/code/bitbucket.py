"""Bitbucket Cloud, using a repository access token (app passwords have been removed)."""
import json

from pydantic import Field, SecretStr

from src.lifecycle.contracts import CodeHost, ProviderError, ProviderOptions, PullRequest
from src.lifecycle.http import ApiClient
from src.lifecycle.polling import poll
from src.lifecycle.registry import register

_STATES = {"OPEN": "open", "MERGED": "merged"}


class BitbucketOptions(ProviderOptions):
    url: str = "https://bitbucket.org"
    api_url: str = "https://api.bitbucket.org/2.0"
    repository: str = Field(pattern=r"^[\w.\-]+/[\w.\-]+$", description="workspace/repo_slug")
    token: SecretStr
    merge_strategy: str = "squash"


@register("code")
class Bitbucket(CodeHost):
    name = "bitbucket"
    Options = BitbucketOptions
    options: BitbucketOptions

    def __init__(self, options: BitbucketOptions):
        super().__init__(options)
        self._repo = f"/repositories/{options.repository}"
        self._api = ApiClient(
            options.api_url, headers={"Authorization": f"Bearer {options.token.get_secret_value()}"}
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    @property
    def clone_url(self) -> str:
        return f"{self.options.url.rstrip('/')}/{self.options.repository}.git"

    def git_credentials(self) -> tuple[str, str]:
        return "x-token-auth", self.options.token.get_secret_value()

    async def default_branch(self) -> str:
        return (await self._api.json("GET", self._repo))["mainbranch"]["name"]

    async def find_open_pr(self, head_branch: str) -> PullRequest | None:
        query = f'source.branch.name={json.dumps(head_branch)} AND state="OPEN"'
        body = await self._api.json("GET", f"{self._repo}/pullrequests", params={"q": query})
        return _pull(body["values"][0]) if body["values"] else None

    async def create_pr(
        self, *, head_branch: str, base_branch: str, title: str, body: str
    ) -> PullRequest:
        payload = {
            "title": title,
            "description": body,
            "source": {"branch": {"name": head_branch}},
            "destination": {"branch": {"name": base_branch}},
        }
        return _pull(await self._api.json("POST", f"{self._repo}/pullrequests", json=payload))

    async def get_pr(self, pr_id: str) -> PullRequest:
        pull = _pull(await self._api.json("GET", f"{self._repo}/pullrequests/{pr_id}"))
        if pull.merge_sha:  # pull requests carry abbreviated hashes
            commit = await self._api.json("GET", f"{self._repo}/commit/{pull.merge_sha}")
            pull.merge_sha = commit["hash"]
        return pull

    async def comment(self, pr_id: str, body: str) -> None:
        await self._api.request(
            "POST", f"{self._repo}/pullrequests/{pr_id}/comments", json={"content": {"raw": body}}
        )

    async def merge(self, pr_id: str, expected_head_sha: str) -> PullRequest:
        # The merge call has no commit guard, so compare the head immediately before merging.
        current = await self.get_pr(pr_id)
        if not current.head_sha or not expected_head_sha.startswith(current.head_sha):
            raise ProviderError("The pull request changed after it was approved")
        await self._api.request(
            "POST",
            f"{self._repo}/pullrequests/{pr_id}/merge",
            json={
                "type": "pullrequest_merge_parameters",
                "merge_strategy": self.options.merge_strategy,
            },
        )
        return await poll(
            lambda: self.get_pr(pr_id), lambda pull: pull.state == "merged", timeout=120, interval=3
        )


def _pull(pull: dict) -> PullRequest:
    return PullRequest(
        id=str(pull["id"]),
        url=pull["links"]["html"]["href"],
        head_branch=pull["source"]["branch"]["name"],
        base_branch=pull["destination"]["branch"]["name"],
        head_sha=(pull["source"].get("commit") or {}).get("hash"),
        state=_STATES.get(pull["state"], "closed"),
        merge_sha=(pull.get("merge_commit") or {}).get("hash"),
    )
