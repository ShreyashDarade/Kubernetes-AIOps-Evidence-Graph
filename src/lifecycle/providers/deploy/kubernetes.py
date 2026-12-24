"""Plain Kubernetes Deployments: patch the image, then follow the rollout.

Kubernetes never rolls back by itself, so the lifecycle restores the snapshot when needed.
"""
import asyncio
from typing import Any

from kubernetes import client, config
from pydantic import Field

from src.lifecycle.contracts import (
    DeployRequest,
    DeployStatus,
    DeployTarget,
    ProviderError,
    ProviderOptions,
    RunState,
)
from src.lifecycle.registry import register

_COMMIT = "aiops.lifecycle/commit"
_OWNERS = {
    "argocd.argoproj.io/tracking-id": "Argo CD",
    "argocd.argoproj.io/instance": "Argo CD",
    "kustomize.toolkit.fluxcd.io/name": "Flux",
    "helm.toolkit.fluxcd.io/name": "Flux",
    "meta.helm.sh/release-name": "Helm",
}


class KubernetesOptions(ProviderOptions):
    namespace: str = "default"
    deployment: str
    container: str
    kubeconfig: str | None = Field(default=None, description="Omit to use in-cluster credentials")
    context: str | None = None


def api_client(kubeconfig: str | None, context: str | None) -> client.ApiClient:
    """Build a client without touching the process-wide default configuration."""
    if kubeconfig or context:
        return config.new_client_from_config(config_file=kubeconfig, context=context)
    settings = client.Configuration()
    config.load_incluster_config(client_configuration=settings)
    return client.ApiClient(settings)


@register("deploy")
class Kubernetes(DeployTarget):
    name = "kubernetes"
    Options = KubernetesOptions
    options: KubernetesOptions

    def __init__(self, options: KubernetesOptions):
        super().__init__(options)
        self._client = api_client(options.kubeconfig, options.context)
        self._apps = client.AppsV1Api(self._client)

    async def aclose(self) -> None:
        self._client.close()

    async def _read(self) -> client.V1Deployment:
        return await asyncio.to_thread(
            self._apps.read_namespaced_deployment, self.options.deployment, self.options.namespace
        )

    def _container(self, deployment: client.V1Deployment) -> client.V1Container:
        for container in deployment.spec.template.spec.containers:
            if container.name == self.options.container:
                return container
        raise ProviderError(f"{self.options.deployment} has no container {self.options.container!r}")

    async def snapshot(self) -> dict[str, Any]:
        deployment = await self._read()
        annotations = deployment.spec.template.metadata.annotations or {}
        return {"image": self._container(deployment).image, "commit": annotations.get(_COMMIT)}

    async def deploy(self, request: DeployRequest) -> DeployStatus:
        if not request.image:
            raise ProviderError("A Kubernetes deployment needs an image")
        deployment = await self._read()
        self._container(deployment)
        marks = {**(deployment.metadata.labels or {}), **(deployment.metadata.annotations or {})}
        owner = next((owner for key, owner in _OWNERS.items() if key in marks), None)
        if owner:
            raise ProviderError(
                f"{self.options.deployment} is managed by {owner}, which would undo a direct change. "
                "Use that deploy provider instead."
            )
        return await self._patch(request.image, request.commit_sha)

    async def _patch(self, image: str, commit: str | None) -> DeployStatus:
        container = {"name": self.options.container, "image": image}
        body = {
            "spec": {
                "template": {
                    "metadata": {"annotations": {_COMMIT: commit}},
                    "spec": {"containers": [container]},
                }
            }
        }
        patched = await asyncio.to_thread(
            self._apps.patch_namespaced_deployment,
            self.options.deployment,
            self.options.namespace,
            body,
            _content_type="application/strategic-merge-patch+json",
        )
        return _status(patched, patched.metadata.generation)

    async def status(self, reference: str) -> DeployStatus:
        return _status(await self._read(), int(reference))

    async def rollback(self, snapshot: dict[str, Any]) -> DeployStatus:
        return await self._patch(snapshot["image"], snapshot.get("commit"))


def _status(deployment: client.V1Deployment, generation: int) -> DeployStatus:
    status, wanted = deployment.status, deployment.spec.replicas
    conditions = {condition.type: condition for condition in status.conditions or []}
    progressing = conditions.get("Progressing")

    if deployment.metadata.generation != generation:
        state, detail = RunState.CANCELLED, "Another change replaced this rollout"
    elif (status.observed_generation or 0) < generation:
        # Conditions still describe the previous rollout.
        state, detail = RunState.PENDING, "Waiting for the controller"
    elif progressing and progressing.reason == "ProgressDeadlineExceeded":
        state, detail = RunState.FAILED, progressing.message
    elif (
        progressing
        and progressing.reason == "NewReplicaSetAvailable"
        and (status.updated_replicas or 0) == wanted
        and (status.available_replicas or 0) == wanted
        and (status.replicas or 0) == wanted
    ):
        state, detail = RunState.SUCCEEDED, progressing.message
    else:
        blocked = conditions.get("ReplicaFailure")
        state = RunState.RUNNING
        detail = blocked.message if blocked else f"{status.updated_replicas or 0}/{wanted} updated"
    return DeployStatus(state=state, reference=str(generation), detail=detail)
