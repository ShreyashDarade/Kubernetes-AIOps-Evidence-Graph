"""Flux Kustomizations. Asks Flux to reconcile now, then waits for the commit to be healthy.

Set `spec.wait: true` on the Kustomization; without it, Ready does not cover workload health.
"""
import asyncio
from datetime import UTC, datetime
from typing import Any

from kubernetes import client

from src.lifecycle.contracts import (
    DeployRequest,
    DeployStatus,
    DeployTarget,
    ProviderError,
    ProviderOptions,
    RevertRequiredError,
    RunState,
)
from src.lifecycle.providers.deploy.kubernetes import api_client
from src.lifecycle.registry import register

_KUSTOMIZATION = ("kustomize.toolkit.fluxcd.io", "v1", "kustomizations")
_REPOSITORY = ("source.toolkit.fluxcd.io", "v1", "gitrepositories")
_FAILURES = {"PruneFailed", "BuildFailed", "HealthCheckFailed", "ReconciliationFailed"}


class FluxOptions(ProviderOptions):
    kustomization: str
    git_repository: str
    namespace: str = "flux-system"
    kubeconfig: str | None = None
    context: str | None = None


@register("deploy")
class Flux(DeployTarget):
    name = "flux"
    Options = FluxOptions
    options: FluxOptions

    def __init__(self, options: FluxOptions):
        super().__init__(options)
        self._client = api_client(options.kubeconfig, options.context)
        self._objects = client.CustomObjectsApi(self._client)

    async def aclose(self) -> None:
        self._client.close()

    async def _read(self) -> dict[str, Any]:
        group, version, plural = _KUSTOMIZATION
        return await asyncio.to_thread(
            self._objects.get_namespaced_custom_object,
            group,
            version,
            self.options.namespace,
            plural,
            self.options.kustomization,
        )

    async def _reconcile(self, kind: tuple[str, str, str], name: str) -> None:
        group, version, plural = kind
        requested = {"reconcile.fluxcd.io/requestedAt": datetime.now(UTC).isoformat()}
        await asyncio.to_thread(
            self._objects.patch_namespaced_custom_object,
            group,
            version,
            self.options.namespace,
            plural,
            name,
            {"metadata": {"annotations": requested}},
            _content_type="application/merge-patch+json",
        )

    async def snapshot(self) -> dict[str, Any]:
        return {"revision": (await self._read()).get("status", {}).get("lastAppliedRevision")}

    async def deploy(self, request: DeployRequest) -> DeployStatus:
        current = await self._read()
        if current["spec"].get("suspend"):
            raise ProviderError(f"Kustomization {self.options.kustomization} is suspended")
        if not (current["spec"].get("wait") or current["spec"].get("healthChecks")):
            raise ProviderError("The Kustomization needs spec.wait or healthChecks to report health")
        await self._reconcile(_REPOSITORY, self.options.git_repository)
        await self._reconcile(_KUSTOMIZATION, self.options.kustomization)
        return await self.status(request.commit_sha)

    async def status(self, reference: str) -> DeployStatus:
        status = (await self._read()).get("status", {})
        ready = next((c for c in status.get("conditions", []) if c["type"] == "Ready"), {})
        if ready.get("status") == "True" and reference in (status.get("lastAppliedRevision") or ""):
            state = RunState.SUCCEEDED
        elif (
            ready.get("status") == "False"
            and ready.get("reason") in _FAILURES
            and reference in (status.get("lastAttemptedRevision") or "")
        ):
            state = RunState.FAILED
        else:
            state = RunState.RUNNING
        return DeployStatus(state=state, reference=reference, detail=ready.get("message"))

    async def rollback(self, snapshot: dict[str, Any]) -> DeployStatus:
        raise RevertRequiredError("Flux applies whatever is in git")
