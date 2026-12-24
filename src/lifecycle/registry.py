"""Provider registry. Adding a provider means adding one module with a decorated class."""
import importlib
import os
import pkgutil
import re
from collections.abc import Callable
from functools import cache
from typing import Any, TypeVar

from pydantic import BaseModel, ConfigDict, Field

from src.lifecycle.contracts import Builder, CodeHost, DeployTarget, LogSource, Provider

KINDS: dict[str, type[Provider]] = {
    "logs": LogSource,
    "code": CodeHost,
    "builders": Builder,
    "deploy": DeployTarget,
}
_registry: dict[str, dict[str, type[Provider]]] = {kind: {} for kind in KINDS}
_ENV_REFERENCE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

P = TypeVar("P", bound=type[Provider])


class ProviderConfig(BaseModel):
    """`provider` picks the adapter; `options` may hold `${ENV_VAR}` references for secrets."""

    model_config = ConfigDict(extra="forbid")

    provider: str
    options: dict[str, Any] = Field(default_factory=dict)


def register(kind: str) -> Callable[[P], P]:
    def decorate(cls: P) -> P:
        if not issubclass(cls, KINDS[kind]):
            raise TypeError(f"{cls.__name__} must implement {KINDS[kind].__name__}")
        existing = _registry[kind].get(cls.name)
        if existing is not None and existing is not cls:
            raise ValueError(f"Duplicate {kind} provider: {cls.name}")
        _registry[kind][cls.name] = cls
        return cls

    return decorate


@cache
def _discover(kind: str) -> None:
    package = importlib.import_module(f"src.lifecycle.providers.{kind}")
    for module in pkgutil.iter_modules(package.__path__):
        importlib.import_module(f"{package.__name__}.{module.name}")


def available(kind: str) -> list[str]:
    _discover(kind)
    return sorted(_registry[kind])


def resolve(value: Any) -> Any:
    """Replace `${NAME}` with the environment variable, failing if it is not set."""
    if isinstance(value, dict):
        return {key: resolve(item) for key, item in value.items()}
    if isinstance(value, list):
        return [resolve(item) for item in value]
    if isinstance(value, str):

        def lookup(match: re.Match[str]) -> str:
            name = match.group(1)
            if not os.environ.get(name):
                raise ValueError(f"Environment variable {name} is required but not set")
            return os.environ[name]

        return _ENV_REFERENCE.sub(lookup, value)
    return value


def create(kind: str, config: ProviderConfig) -> Provider:
    _discover(kind)
    cls = _registry[kind].get(config.provider)
    if cls is None:
        raise ValueError(
            f"Unknown {kind} provider {config.provider!r}. Available: {', '.join(available(kind))}"
        )
    return cls(cls.Options.model_validate(resolve(config.options)))
