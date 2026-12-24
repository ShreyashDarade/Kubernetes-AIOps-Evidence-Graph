"""Helm releases, through the helm command line (version 3 or 4)."""
import asyncio
import json
import os
from typing import Any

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

_STATES = {"deployed": RunState.SUCCEEDED, "failed": RunState.FAILED}


class HelmOptions(ProviderOptions):
    release: str
    chart: str = Field(description="Chart path, repo/name or oci:// reference")
    chart_version: str | None = None
    namespace: str = "default"
    image_repository_key: str = "image.repository"
    image_tag_key: str = "image.tag"
    kubeconfig: str | None = None
    context: str | None = None
    timeout_seconds: int = 300


@register("deploy")
class Helm(DeployTarget):
    name = "helm"
    Options = HelmOptions
    options: HelmOptions

    async def _helm(self, *args: str) -> str:
        command = ["helm", *args]
        if self.options.context:
            command += ["--kube-context", self.options.context]
        env = dict(os.environ)
        if self.options.kubeconfig:
            env["KUBECONFIG"] = self.options.kubeconfig
        try:
            process = await asyncio.create_subprocess_exec(
                *command, env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
        except FileNotFoundError as exc:
            raise ProviderError("The helm command is not installed") from exc
        output, errors = await process.communicate()
        if process.returncode:
            raise ProviderError(f"helm {args[0]} failed: {errors.decode(errors='replace')[-2000:]}")
        return output.decode()

    async def _release(self) -> dict[str, Any]:
        o = self.options
        return json.loads(await self._helm("status", o.release, "-n", o.namespace, "-o", "json"))

    async def snapshot(self) -> dict[str, Any]:
        release = await self._release()
        if release["info"]["status"].startswith("pending"):
            raise ProviderError(f"Release {self.options.release} is locked by another operation")
        return {"revision": release["version"]}

    async def deploy(self, request: DeployRequest) -> DeployStatus:
        o = self.options
        if not request.image:
            raise ProviderError("A Helm deployment needs an image")
        repository, separator, tag = request.image.rpartition(":")
        if not separator or "/" in tag or "@" in repository:
            raise ProviderError("Helm charts need an image written as repository:tag")
        major = (await self._helm("version", "--template", "{{.Version}}")).lstrip("v").split(".")[0]
        command = [
            "upgrade", o.release, o.chart, "-n", o.namespace, "--reset-then-reuse-values",
            "--set-string", f"{o.image_repository_key}={repository}",
            "--set-string", f"{o.image_tag_key}={tag}",
            "--rollback-on-failure" if int(major) >= 4 else "--atomic",
            "--wait", "--timeout", f"{o.timeout_seconds}s",
        ]  # fmt: skip
        if o.chart_version:
            command += ["--version", o.chart_version]
        before = (await self._release())["version"]
        try:
            await self._helm(*command)
        except ProviderError as exc:
            # Helm has already restored the previous revision.
            return DeployStatus(state=RunState.FAILED, reference=str(before), detail=str(exc))
        return await self.status(str((await self._release())["version"]))

    async def status(self, reference: str) -> DeployStatus:
        release = await self._release()
        state = _STATES.get(release["info"]["status"], RunState.RUNNING)
        if str(release["version"]) != reference:
            state = RunState.CANCELLED
        return DeployStatus(
            state=state, reference=reference, detail=release["info"].get("description")
        )

    async def rollback(self, snapshot: dict[str, Any]) -> DeployStatus:
        o = self.options
        if (await self._release())["version"] != snapshot["revision"]:
            await self._helm(
                "rollback", o.release, str(snapshot["revision"]), "-n", o.namespace,
                "--wait", "--timeout", f"{o.timeout_seconds}s",
            )  # fmt: skip
        return await self.status(str((await self._release())["version"]))
