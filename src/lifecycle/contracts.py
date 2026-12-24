"""Data types and provider interfaces shared by every stage of the lifecycle.

The graph only talks to these interfaces, so any log source can be paired with any
code host, builder and deploy target.
"""
from abc import ABC, abstractmethod
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, ClassVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class ProviderError(RuntimeError):
    """A provider rejected a request or returned something unusable."""


class RevertRequiredError(ProviderError):
    """Git is the source of truth for this target, so undoing a release needs a revert commit."""


class RunState(StrEnum):
    """Normalised state for builds and deployments."""

    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in (RunState.SUCCEEDED, RunState.FAILED, RunState.CANCELLED)


class LogQuery(BaseModel):
    """Error logs for one service in one time window."""

    # Restricted so a service name can never break out of a provider's query language.
    service: str = Field(pattern=r"^[\w.\-/]+$")
    start: AwareDatetime
    end: AwareDatetime
    environment: str | None = Field(default=None, pattern=r"^[\w.\-/]+$")
    text: str | None = None
    errors_only: bool = True
    limit: int = Field(default=200, ge=1, le=1000)


class LogRecord(BaseModel):
    timestamp: datetime
    message: str
    severity: str = "unknown"
    service: str | None = None
    trace_id: str | None = None
    stack_trace: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class AlertEvent(BaseModel):
    """An alert received by webhook, reduced to what the lifecycle needs."""

    source: str
    external_id: str
    title: str
    service: str
    firing: bool = True
    environment: str | None = None
    severity: str = "warning"
    description: str = ""
    started_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    url: str | None = None


class PullRequest(BaseModel):
    id: str
    url: str
    head_branch: str
    base_branch: str
    head_sha: str | None = None
    state: str = Field(description="open, merged or closed")
    merge_sha: str | None = None


class BuildRun(BaseModel):
    id: str
    state: RunState
    url: str | None = None
    commit_sha: str | None = None
    detail: str | None = None


class DeployRequest(BaseModel):
    """What to release. Image targets use `image`; GitOps targets use `commit_sha`."""

    commit_sha: str
    image: str | None = None


class DeployStatus(BaseModel):
    state: RunState
    reference: str = Field(description="Provider handle used to follow this rollout")
    detail: str | None = None
    url: str | None = None


class ProviderOptions(BaseModel):
    """Base for each adapter's options. Unknown keys are errors, not silently ignored."""

    model_config = ConfigDict(extra="forbid")


class Provider(ABC):
    """Base for all adapters. Subclasses set `name` and `Options`."""

    name: ClassVar[str]
    Options: ClassVar[type[ProviderOptions]]

    def __init__(self, options: ProviderOptions):
        self.options = options

    async def aclose(self) -> None:
        """Release network resources."""


class LogSource(Provider):
    @abstractmethod
    async def search(self, query: LogQuery) -> list[LogRecord]:
        """Return matching records, newest first."""

    @abstractmethod
    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool:
        """Authenticate a webhook. Must return False when no secret is configured."""

    @abstractmethod
    def parse_webhook(self, payload: dict[str, Any]) -> list[AlertEvent]:
        """Convert the provider's webhook payload into alerts."""


class CodeHost(Provider):
    @property
    @abstractmethod
    def clone_url(self) -> str:
        """HTTPS clone URL without credentials."""

    @abstractmethod
    def git_credentials(self) -> tuple[str, str]:
        """Username and token for git over HTTPS."""

    @abstractmethod
    async def default_branch(self) -> str: ...

    @abstractmethod
    async def find_open_pr(self, head_branch: str) -> PullRequest | None: ...

    @abstractmethod
    async def create_pr(
        self, *, head_branch: str, base_branch: str, title: str, body: str
    ) -> PullRequest: ...

    @abstractmethod
    async def get_pr(self, pr_id: str) -> PullRequest: ...

    @abstractmethod
    async def comment(self, pr_id: str, body: str) -> None: ...

    @abstractmethod
    async def merge(self, pr_id: str, expected_head_sha: str) -> PullRequest:
        """Merge only if the PR head is still `expected_head_sha`."""


class Builder(Provider):
    @abstractmethod
    async def find_run(self, *, branch: str, commit_sha: str) -> BuildRun | None:
        """Find a build that a push already started for this commit."""

    @abstractmethod
    async def trigger(self, *, branch: str, commit_sha: str) -> BuildRun: ...

    @abstractmethod
    async def get(self, run_id: str) -> BuildRun:
        """Current state. The returned `id` may differ from `run_id` (a Jenkins queue item
        becomes a build), so callers must continue with the returned one."""

    @abstractmethod
    async def failure_logs(self, run_id: str, max_chars: int = 20_000) -> str:
        """Tail of the logs from the failed steps."""

    @abstractmethod
    async def cancel(self, run_id: str) -> None: ...


class DeployTarget(Provider):
    @abstractmethod
    async def snapshot(self) -> dict[str, Any]:
        """Capture what is live now, as JSON, so `rollback` can restore it."""

    @abstractmethod
    async def deploy(self, request: DeployRequest) -> DeployStatus: ...

    @abstractmethod
    async def status(self, reference: str) -> DeployStatus: ...

    @abstractmethod
    async def rollback(self, snapshot: dict[str, Any]) -> DeployStatus: ...
