"""Argo CD. Releases a commit that is already in the repository the Application tracks."""
from typing import Any
from urllib.parse import quote

from pydantic import SecretStr

from src.lifecycle.contracts import (
    DeployRequest,
    DeployStatus,
    DeployTarget,
    ProviderError,
    ProviderOptions,
    RevertRequiredError,
    RunState,
)
from src.lifecycle.http import ApiClient
from src.lifecycle.registry import register


class ArgoCDOptions(ProviderOptions):
    url: str
    application: str
    token: SecretStr
    project: str | None = None


@register("deploy")
class ArgoCD(DeployTarget):
    name = "argocd"
    Options = ArgoCDOptions
    options: ArgoCDOptions

    def __init__(self, options: ArgoCDOptions):
        super().__init__(options)
        self._path = f"/api/v1/applications/{quote(options.application, safe='')}"
        self._scope = {"project": options.project} if options.project else {}
        self._api = ApiClient(
            options.url, headers={"Authorization": f"Bearer {options.token.get_secret_value()}"}
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    async def _read(self, **params: str) -> dict[str, Any]:
        return await self._api.json("GET", self._path, params={**self._scope, **params})

    async def snapshot(self) -> dict[str, Any]:
        app = await self._read()
        history = app["status"].get("history") or []
        return {
            "history_id": history[-1]["id"] if history else None,
            "revision": app["status"]["sync"].get("revision"),
        }

    async def deploy(self, request: DeployRequest) -> DeployStatus:
        app = await self._read(refresh="normal")
        if not _auto_sync(app):  # with auto-sync on, Argo CD picks the commit up itself
            await self._api.request(
                "POST", f"{self._path}/sync", json={**self._scope, "revision": request.commit_sha}
            )
        return await self.status(request.commit_sha)

    async def status(self, reference: str) -> DeployStatus:
        """`reference` is the expected commit, so an old "Healthy" is never taken as success."""
        app = await self._read()
        status = app["status"]
        operation = status.get("operationState") or {}
        health = status.get("health") or {}
        sync = status["sync"]
        current = (operation.get("syncResult") or {}).get("revision") == reference
        if current and operation.get("phase") in ("Failed", "Error"):
            state = RunState.FAILED
        elif current and operation.get("phase") == "Succeeded" and sync["status"] == "Synced":
            state = {"Healthy": RunState.SUCCEEDED, "Degraded": RunState.FAILED}.get(
                health.get("status"), RunState.RUNNING
            )
        else:
            state = RunState.RUNNING
        return DeployStatus(
            state=state,
            reference=reference,
            detail=f"sync={sync['status']} health={health.get('status')} {operation.get('message') or ''}",
            url=f"{self.options.url.rstrip('/')}/applications/{self.options.application}",
        )

    async def rollback(self, snapshot: dict[str, Any]) -> DeployStatus:
        if _auto_sync(await self._read()):
            raise RevertRequiredError("Argo CD refuses rollbacks while auto-sync is on")
        if snapshot["history_id"] is None:
            raise ProviderError("The application had no earlier release to return to")
        await self._api.request(
            "POST", f"{self._path}/rollback", json={**self._scope, "id": snapshot["history_id"]}
        )
        return await self.status(snapshot["revision"])


def _auto_sync(app: dict[str, Any]) -> bool:
    automated = (app["spec"].get("syncPolicy") or {}).get("automated")
    return automated is not None and automated.get("enabled", True)
