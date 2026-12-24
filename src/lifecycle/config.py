"""Lifecycle configuration: which provider each project uses at each stage, and its limits."""
from enum import StrEnum
from functools import cache
from pathlib import Path
from string import Formatter

import yaml
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from src.config import settings
from src.lifecycle.registry import ProviderConfig, resolve


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Approval(StrEnum):
    HUMAN = "human"
    AUTO = "auto"


class ModelConfig(_Strict):
    """Any LangChain chat model, as `provider:model`, with optional fallbacks."""

    model: str
    fallbacks: list[str] = Field(default_factory=list)
    options: dict[str, str | int | float | bool] = Field(default_factory=dict)


class RunConfig(_Strict):
    """How to start the service. Commands are argument lists and never go through a shell.

    `{port}` and `{env_dir}` are filled in. `env_dir` is outside the repository, so virtual
    environments and similar files never end up in the fix.
    """

    setup: list[list[str]] = Field(default_factory=list)
    start: list[str]
    health_path: str = "/health"
    env: dict[str, str] = Field(default_factory=dict)
    setup_timeout: int = 300
    startup_timeout: int = 60
    allow_unsandboxed: bool = Field(
        default=False,
        description="The service runs as an ordinary process with this account's file and network "
        "access. Enable only on a disposable machine or container, or for code you trust.",
    )


class SmokeCheck(_Strict):
    """An endpoint that works today and must still work after the fix."""

    path: str = Field(pattern=r"^/")
    status: int = 200


class Limits(_Strict):
    fix_attempts: int = Field(default=3, ge=1, le=5)
    reproduce_attempts: int = Field(default=2, ge=1, le=5)
    model_calls: int = Field(default=40, ge=5, description="Per agent run")
    changed_files: int = 8
    changed_lines: int = 300
    build_timeout: int = 1800
    deploy_timeout: int = 900
    log_window_minutes: int = 30


class ProjectConfig(_Strict):
    service: str
    environment: str | None = None
    logs: ProviderConfig
    code: ProviderConfig
    builder: ProviderConfig
    deploy: ProviderConfig
    run: RunConfig
    build_starts_on_push: bool = Field(
        default=True, description="False if the builder never starts by itself, to skip waiting for it"
    )
    image: str | None = Field(default=None, description="Built image, for example ghcr.io/me/app:{sha}")
    live_url: str | None = Field(default=None, description="Deployed base URL, probed after release")
    smoke: list[SmokeCheck] = Field(default_factory=list)
    merge_approval: Approval = Approval.HUMAN
    deploy_approval: Approval = Approval.HUMAN
    limits: Limits = Field(default_factory=Limits)
    protected_paths: list[str] = Field(
        default_factory=lambda: [
            ".github/*", ".gitlab-ci.yml", ".circleci/*", "azure-pipelines*.yml", "Jenkinsfile*",
            "Dockerfile*", "*.lock", "*lock.json", "*lock.yaml", ".env*", "*.pem", "*.key",
        ],
        description="Glob patterns a fix may not touch",
    )  # fmt: skip

    @field_validator("image")
    @classmethod
    def _image_fields(cls, value: str | None) -> str | None:
        if value and {name for _, name, _, _ in Formatter().parse(value) if name is not None} != {"sha"}:
            raise ValueError("image must contain {sha} and no other field, so each build is unique")
        return value


class LifecycleConfig(_Strict):
    llm: ModelConfig
    reviewer_llm: ModelConfig | None = Field(default=None, description="Defaults to `llm`")
    git_author: str = "AIOps Autofix"
    git_email: str = "aiops-autofix@users.noreply.github.com"
    api_token: SecretStr | None = Field(default=None, description="Usually ${LIFECYCLE_API_TOKEN}")
    projects: dict[str, ProjectConfig]


@cache
def load_config() -> LifecycleConfig:
    path = Path(settings.lifecycle_config)
    if not path.is_file():
        raise FileNotFoundError(f"Lifecycle config {path} was not found. Set LIFECYCLE_CONFIG.")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    # Provider secrets stay as references until used; these are needed up front.
    for key in ("api_token", "llm", "reviewer_llm"):
        if data.get(key):
            data[key] = resolve(data[key])
    return LifecycleConfig.model_validate(data)
