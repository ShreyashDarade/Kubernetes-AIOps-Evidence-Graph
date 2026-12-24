"""Azure DevOps Repos. Use an organization-scoped PAT: global PATs are being retired."""
from urllib.parse import quote

from pydantic import SecretStr

from src.lifecycle.contracts import CodeHost, ProviderError, ProviderOptions, PullRequest
from src.lifecycle.http import ApiClient
from src.lifecycle.polling import poll
from src.lifecycle.registry import register

_API = {"api-version": "7.1"}
_STATES = {"active": "open", "completed": "merged"}
_MERGE_FAILED = {"conflicts", "rejectedByPolicy", "failure"}
_BRANCH = "refs/heads/"


class AzureReposOptions(ProviderOptions):
    url: str = "https://dev.azure.com"
    organization: str
    project: str
    repository: str
    token: SecretStr
    merge_strategy: str = "squash"


@register("code")
class AzureRepos(CodeHost):
    name = "azure_repos"
    Options = AzureReposOptions
    options: AzureReposOptions

    def __init__(self, options: AzureReposOptions):
        super().__init__(options)
        root = f"{options.url.rstrip('/')}/{quote(options.organization)}/{quote(options.project)}"
        self._web = f"{root}/_git/{quote(options.repository)}"
        self._repo = f"/git/repositories/{quote(options.repository)}"
        self._api = ApiClient(f"{root}/_apis", auth=("", options.token.get_secret_value()))

    async def aclose(self) -> None:
        await self._api.aclose()

    @property
    def clone_url(self) -> str:
        return self._web

    def git_credentials(self) -> tuple[str, str]:
        return "pat", self.options.token.get_secret_value()

    async def default_branch(self) -> str:
        repo = await self._api.json("GET", self._repo, params=_API)
        return repo["defaultBranch"].removeprefix(_BRANCH)

    async def find_open_pr(self, head_branch: str) -> PullRequest | None:
        body = await self._api.json(
            "GET",
            f"{self._repo}/pullrequests",
            params={
                **_API,
                "searchCriteria.sourceRefName": f"{_BRANCH}{head_branch}",
                "searchCriteria.status": "active",
            },
        )
        return self._pull(body["value"][0]) if body["value"] else None

    async def create_pr(
        self, *, head_branch: str, base_branch: str, title: str, body: str
    ) -> PullRequest:
        payload = {
            "sourceRefName": f"{_BRANCH}{head_branch}",
            "targetRefName": f"{_BRANCH}{base_branch}",
            "title": title,
            "description": body[:4000],  # Azure's limit
        }
        return self._pull(
            await self._api.json("POST", f"{self._repo}/pullrequests", params=_API, json=payload)
        )

    async def _read(self, pr_id: str) -> dict:
        return await self._api.json("GET", f"{self._repo}/pullrequests/{pr_id}", params=_API)

    async def get_pr(self, pr_id: str) -> PullRequest:
        return self._pull(await self._read(pr_id))

    async def comment(self, pr_id: str, body: str) -> None:
        comment = {"parentCommentId": 0, "content": body, "commentType": 1}
        await self._api.request(
            "POST",
            f"{self._repo}/pullRequests/{pr_id}/threads",
            params=_API,
            json={"comments": [comment], "status": 1},
        )

    async def merge(self, pr_id: str, expected_head_sha: str) -> PullRequest:
        await self._api.request(
            "PATCH",
            f"{self._repo}/pullrequests/{pr_id}",
            params=_API,
            json={
                "status": "completed",
                "lastMergeSourceCommit": {"commitId": expected_head_sha},
                "completionOptions": {"mergeStrategy": self.options.merge_strategy},
            },
        )
        result = await poll(  # completion is asynchronous
            lambda: self._read(pr_id),
            lambda pull: pull["status"] == "completed" or pull.get("mergeStatus") in _MERGE_FAILED,
            timeout=120,
            interval=3,
        )
        if result["status"] != "completed":
            raise ProviderError(f"Azure DevOps did not merge the pull request: {result['mergeStatus']}")
        return self._pull(result)

    def _pull(self, pull: dict) -> PullRequest:
        state = _STATES.get(pull["status"], "closed")
        merge_sha = (pull.get("lastMergeCommit") or {}).get("commitId")
        return PullRequest(
            id=str(pull["pullRequestId"]),
            url=f"{self._web}/pullrequest/{pull['pullRequestId']}",
            head_branch=pull["sourceRefName"].removeprefix(_BRANCH),
            base_branch=pull["targetRefName"].removeprefix(_BRANCH),
            head_sha=(pull.get("lastMergeSourceCommit") or {}).get("commitId"),
            state=state,
            merge_sha=merge_sha if state == "merged" else None,
        )
