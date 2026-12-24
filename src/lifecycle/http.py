"""HTTP client shared by the provider adapters: retries, clear errors and no leaked secrets."""
import asyncio
from collections.abc import Mapping
from typing import Any

import httpx

from src.lifecycle.contracts import ProviderError
from src.lifecycle.redaction import Redactor

_TRANSIENT = {429, 502, 503, 504}
_MAX_RETRY_WAIT = 30.0


class ApiError(ProviderError):
    def __init__(self, message: str, status: int):
        super().__init__(message)
        self.status = status


class ApiClient:
    """Retries only calls that are safe to repeat: GETs, and others marked `idempotent`."""

    def __init__(
        self,
        base_url: str,
        *,
        headers: Mapping[str, str] | None = None,
        auth: tuple[str, str] | None = None,
        timeout: float = 30.0,
        attempts: int = 4,
    ):
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"), headers=headers, auth=auth, timeout=timeout
        )
        self._attempts = attempts

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        idempotent: bool | None = None,
        allow: tuple[int, ...] = (),
        **kwargs: Any,
    ) -> httpx.Response:
        """Send a request. Statuses in `allow` are returned instead of raised."""
        repeatable = method == "GET" if idempotent is None else idempotent
        attempts = self._attempts if repeatable else 1
        for attempt in range(1, attempts + 1):
            try:
                response = await self._client.request(method, path, **kwargs)
            except httpx.TransportError as exc:
                if attempt == attempts:
                    raise ProviderError(f"{method} {self._where(path)}: {type(exc).__name__}: {exc}") from exc
                await asyncio.sleep(2 ** (attempt - 1))
                continue
            if response.status_code in _TRANSIENT and attempt < attempts:
                await asyncio.sleep(_retry_wait(response, attempt))
                continue
            if response.is_success or response.status_code in allow:
                return response
            body = Redactor().text(response.text[:500])
            raise ApiError(
                f"{method} {self._where(path)} returned {response.status_code}: {body}",
                response.status_code,
            )
        raise AssertionError("unreachable")

    async def json(self, method: str, path: str, **kwargs: Any) -> Any:
        response = await self.request(method, path, **kwargs)
        try:
            return response.json()
        except ValueError as exc:
            raise ProviderError(f"{method} {self._where(path)} did not return JSON") from exc

    def _where(self, path: str) -> str:
        """Host and path only: query strings can carry credentials."""
        absolute = path.startswith(("http://", "https://"))
        url = httpx.URL(path if absolute else f"{str(self._client.base_url).rstrip('/')}{path}")
        return f"{url.host}{url.path}"


def tail(text: str, max_chars: int) -> str:
    """Keep the end of a log, where the failure usually is."""
    return text if len(text) <= max_chars else "[... truncated ...]\n" + text[-max_chars:]


def _retry_wait(response: httpx.Response, attempt: int) -> float:
    try:
        return min(float(response.headers["Retry-After"]), _MAX_RETRY_WAIT)
    except (KeyError, ValueError):
        return float(2 ** (attempt - 1))
