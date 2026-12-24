"""AWS ECS services. Credentials come from the standard AWS chain."""
import asyncio
from typing import Any

import boto3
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

_READ_ONLY = {
    "compatibilities", "deleteRequestedAt", "deregisteredAt", "registeredAt", "registeredBy",
    "requiresAttributes", "revision", "status", "taskDefinitionArn",
}  # fmt: skip
_STATES = {
    "PENDING": RunState.PENDING,
    "IN_PROGRESS": RunState.RUNNING,
    "SUCCESSFUL": RunState.SUCCEEDED,
}
# These end healthy or stopped, but in every case the new version is not what is running.
_FAILED = {"STOPPED", "ROLLBACK_SUCCESSFUL", "ROLLBACK_FAILED"}


class ECSOptions(ProviderOptions):
    cluster: str
    service: str
    container: str
    region: str | None = Field(default=None, description="Defaults to the AWS profile's region")


@register("deploy")
class ECS(DeployTarget):
    name = "ecs"
    Options = ECSOptions
    options: ECSOptions

    def __init__(self, options: ECSOptions):
        super().__init__(options)
        self._ecs = boto3.client("ecs", region_name=options.region)
        self._target = {"cluster": options.cluster, "service": options.service}

    async def aclose(self) -> None:
        self._ecs.close()

    async def snapshot(self) -> dict[str, Any]:
        response = await asyncio.to_thread(
            self._ecs.describe_services,
            cluster=self.options.cluster,
            services=[self.options.service],
        )
        if not response["services"]:
            raise ProviderError(f"ECS service {self.options.service} was not found")
        return {"task_definition": response["services"][0]["taskDefinition"]}

    async def deploy(self, request: DeployRequest) -> DeployStatus:
        if not request.image:
            raise ProviderError("An ECS deployment needs an image")
        current = (await self.snapshot())["task_definition"]
        described = await asyncio.to_thread(
            self._ecs.describe_task_definition, taskDefinition=current, include=["TAGS"]
        )
        task = {k: v for k, v in described["taskDefinition"].items() if k not in _READ_ONLY}
        targets = [c for c in task["containerDefinitions"] if c["name"] == self.options.container]
        if not targets:
            raise ProviderError(f"The task definition has no container {self.options.container!r}")
        targets[0]["image"] = request.image
        if described.get("tags"):
            task["tags"] = described["tags"]
        registered = await asyncio.to_thread(self._ecs.register_task_definition, **task)
        return await self._release(registered["taskDefinition"]["taskDefinitionArn"])

    async def _release(self, task_definition: str) -> DeployStatus:
        await asyncio.to_thread(
            self._ecs.update_service,
            **self._target,
            taskDefinition=task_definition,
            deploymentConfiguration={"deploymentCircuitBreaker": {"enable": True, "rollback": True}},
        )
        return await self.status(task_definition)

    async def status(self, reference: str) -> DeployStatus:
        """`reference` is the task definition being released."""
        listed = await asyncio.to_thread(
            self._ecs.list_service_deployments, **self._target, maxResults=10
        )
        arns = [item["serviceDeploymentArn"] for item in listed["serviceDeployments"]]
        if arns:
            described = await asyncio.to_thread(
                self._ecs.describe_service_deployments, serviceDeploymentArns=arns
            )
            latest = max(described["serviceDeployments"], key=lambda item: item["createdAt"])
            revision = (latest.get("targetServiceRevision") or {}).get("arn")
            if revision and await self._task_definition(revision) == reference:
                raw = latest["status"]
                state = RunState.FAILED if raw in _FAILED else _STATES.get(raw, RunState.RUNNING)
                return DeployStatus(
                    state=state, reference=reference, detail=latest.get("statusReason") or raw
                )
        return DeployStatus(
            state=RunState.PENDING, reference=reference, detail="Waiting for ECS to start"
        )

    async def _task_definition(self, revision_arn: str) -> str | None:
        response = await asyncio.to_thread(
            self._ecs.describe_service_revisions, serviceRevisionArns=[revision_arn]
        )
        revisions = response["serviceRevisions"]
        return revisions[0]["taskDefinition"] if revisions else None

    async def rollback(self, snapshot: dict[str, Any]) -> DeployStatus:
        return await self._release(snapshot["task_definition"])
