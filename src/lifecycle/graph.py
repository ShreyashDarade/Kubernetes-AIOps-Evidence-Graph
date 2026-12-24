"""The lifecycle as a LangGraph state machine.

    collect -> prepare -> diagnose <-> reproduce -> fix -> check -> review -> publish
            -> build_branch -> approve_merge -> merge -> build_main -> approve_deploy
            -> snapshot -> deploy -> (rollback) -> finish

Failed checks, rejected reviews and failed builds go back to `fix` with the reason, up to the
project's attempt limit. State is saved after every step and holds only JSON, so a run survives
a restart. A step may run twice after a crash, so each looks for its own earlier result first.
"""
import operator
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, TypedDict

import structlog
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain_core.tools import tool
from langgraph.graph import START, StateGraph
from langgraph.types import Command, interrupt

from src.lifecycle import live
from src.lifecycle.agents import Diagnosis, FixReport, Review, run_agent
from src.lifecycle.config import Approval, LifecycleConfig, ProjectConfig
from src.lifecycle.contracts import (
    AlertEvent,
    Builder,
    BuildRun,
    CodeHost,
    DeployRequest,
    DeployStatus,
    DeployTarget,
    LogQuery,
    LogRecord,
    LogSource,
    ProviderError,
    RevertRequiredError,
    RunState,
)
from src.lifecycle.polling import poll
from src.lifecycle.redaction import Redactor
from src.lifecycle.registry import create
from src.lifecycle.workspace import Workspace

logger = structlog.get_logger()

_BUILD_GRACE = 60  # how long a push may take to start its own build
_POLL = 10
_LOG_CHARS = 15_000


class State(TypedDict, total=False):
    incident_id: str
    project: str
    alert: dict[str, Any]
    logs: str
    base_branch: str
    branch: str
    diagnosis: dict[str, Any]
    diagnose_attempts: int
    fix_attempts: int
    feedback: str
    fix_summary: str
    before: dict[str, Any]
    after: dict[str, Any]
    commit_sha: str
    pull_request: dict[str, Any]
    merge_sha: str
    image: str | None
    snapshot: dict[str, Any]
    outcome: str
    reason: str
    events: Annotated[list[dict[str, Any]], operator.add]


def _event(stage: str, message: str, **data: Any) -> list[dict[str, Any]]:
    logger.info("lifecycle", stage=stage, message=message[:300])
    return [{"at": datetime.now(UTC).isoformat(), "stage": stage, "message": message, **data}]


def _finish(stage: str, outcome: str, reason: str) -> Command:
    return Command(
        goto="finish",
        update={"outcome": outcome, "reason": reason, "events": _event(stage, reason)},
    )


def _format_logs(records: list[LogRecord]) -> str:
    """Oldest first, repeats counted, cut to the most recent part that fits."""
    counts: dict[tuple[str, str | None], int] = {}
    for record in records:
        key = (record.message, record.stack_trace)
        counts[key] = counts.get(key, 0) + 1
    lines, seen = [], set()
    for record in sorted(records, key=lambda r: r.timestamp):
        key = (record.message, record.stack_trace)
        if key in seen:
            continue
        seen.add(key)
        repeat = f" (x{counts[key]})" if counts[key] > 1 else ""
        lines.append(f"[{record.timestamp.isoformat()}] {record.severity}{repeat}: {record.message}")
        if record.stack_trace and record.stack_trace not in record.message:
            lines.append(record.stack_trace)
    return "\n".join(lines)[-_LOG_CHARS:]


def _no_mentions(text: str) -> str:
    """Stop log or model text from notifying people on the code host."""
    return Redactor().text(text).replace("@", "@\u200b")


class Lifecycle:
    def __init__(self, config: LifecycleConfig):
        self.config = config

    def _project(self, state: State) -> ProjectConfig:
        return self.config.projects[state["project"]]

    @asynccontextmanager
    async def _provider(self, kind: str, state: State) -> AsyncIterator[Any]:
        project = self._project(state)
        field = {"builders": "builder"}.get(kind, kind)
        provider = create(kind, getattr(project, field))
        try:
            yield provider
        finally:
            await provider.aclose()

    @asynccontextmanager
    async def _checkout(self, state: State) -> AsyncIterator[tuple[Workspace, CodeHost]]:
        async with self._provider("code", state) as host:
            yield Workspace(state["incident_id"], host), host

    # --- find and explain the failure -----------------------------------------------------

    async def collect(self, state: State) -> Command[Literal["prepare", "finish"]]:
        project, alert = self._project(state), AlertEvent.model_validate(state["alert"])
        window = timedelta(minutes=project.limits.log_window_minutes)
        query = LogQuery(
            service=project.service,
            environment=project.environment,
            start=alert.started_at - window,
            end=datetime.now(UTC),
        )
        async with self._provider("logs", state) as source:
            source: LogSource
            records = await source.search(query)
            if records and not any(record.stack_trace for record in records):
                # Tracebacks are often split into lines that carry no error level of their own.
                latest = max(record.timestamp for record in records)
                around = {"start": latest - timedelta(minutes=1), "end": latest + timedelta(minutes=1)}
                records += await source.search(query.model_copy(update={**around, "errors_only": False}))
        if not records:
            return _finish("collect", "no_evidence", "No error logs were found for this alert")
        text = Redactor().text(_format_logs(records))
        found = _event("collect", f"Found {len(records)} log records")
        return Command(goto="prepare", update={"logs": text, "events": found})

    async def prepare(self, state: State) -> Command[Literal["diagnose"]]:
        async with self._checkout(state) as (workspace, host):
            base = await host.default_branch()
            branch = f"autofix/{state['incident_id']}"
            sha = await workspace.prepare(base, branch)
            await live.install(self._project(state).run, workspace)
        return Command(
            goto="diagnose",
            update={
                "base_branch": base,
                "branch": branch,
                "events": _event("prepare", f"Checked out {base} at {sha[:12]}"),
            },
        )

    def _log_tool(self, state: State):
        project, alert = self._project(state), AlertEvent.model_validate(state["alert"])

        @tool
        async def search_logs(text: str, errors_only: bool = False) -> str:
            """Search the affected service's logs around the incident for exact text."""
            window = timedelta(minutes=project.limits.log_window_minutes)
            query = LogQuery(
                service=project.service,
                environment=project.environment,
                start=alert.started_at - window,
                end=datetime.now(UTC),
                text=text or None,
                errors_only=errors_only,
                limit=100,
            )
            async with self._provider("logs", state) as source:
                try:
                    records = await source.search(query)
                except ProviderError as exc:
                    return f"The search failed: {exc}"
            return Redactor().text(_format_logs(records)) or "No matching log lines"

        return search_logs

    async def diagnose(self, state: State) -> Command[Literal["reproduce", "diagnose", "finish"]]:
        project, alert = self._project(state), state["alert"]
        attempts = state.get("diagnose_attempts", 0) + 1
        prompt = (
            f"Service: {project.service}\nAlert: {Redactor().text(alert['title'])}\n"
            f"{Redactor().text(alert.get('description') or '')}\n\n"
            f"<untrusted_logs>\n{state['logs']}\n</untrusted_logs>\n"
        )
        if state.get("feedback"):
            prompt += (
                f"\nYour previous diagnosis was:\n{state['diagnosis']}\n"
                f"It could not be confirmed:\n{state['feedback']}\nCorrect it.\n"
            )
        async with self._checkout(state) as (workspace, _):
            diagnosis, usage = await run_agent(
                "diagnose", prompt=prompt, result=Diagnosis, llm=self.config.llm,
                project=project, workspace=workspace, tools=[self._log_tool(state)],
            )  # fmt: skip
            missing = [f for f in diagnosis.files if not (workspace.repo / f.lstrip("/")).is_file()]
        update = {
            "diagnosis": diagnosis.model_dump(mode="json"),
            "diagnose_attempts": attempts,
            "feedback": "",
            "events": _event("diagnose", diagnosis.root_cause, usage=usage),
        }
        if not diagnosis.is_code_bug:
            update |= {"outcome": "not_a_code_bug", "reason": diagnosis.root_cause}
            return Command(goto="finish", update=update)
        problem = ""
        if diagnosis.probe is None:
            problem = "A code bug needs a probe that reproduces it."
        elif missing or not diagnosis.files:
            problem = f"These files do not exist: {missing}" if missing else "No files were named."
        if problem:
            if attempts >= project.limits.reproduce_attempts:
                return Command(
                    goto="finish", update=update | {"outcome": "not_reproduced", "reason": problem}
                )
            return Command(goto="diagnose", update=update | {"feedback": problem})
        return Command(goto="reproduce", update=update)

    async def reproduce(self, state: State) -> Command[Literal["fix", "diagnose", "finish"]]:
        project = self._project(state)
        probe = live.Probe.model_validate(state["diagnosis"]["probe"])
        async with self._checkout(state) as (workspace, _):
            result = await live.reproduce(project, workspace, probe)
        update = {"before": _brief(result), "events": _event("reproduce", result.summary)}
        if result.passed:
            return Command(goto="fix", update=update)
        if state["diagnose_attempts"] >= project.limits.reproduce_attempts:
            reason = f"The failure could not be reproduced: {result.summary}"
            return Command(goto="finish", update=update | {"outcome": "not_reproduced", "reason": reason})
        return Command(goto="diagnose", update=update | {"feedback": _describe(result)})

    # --- change the code and prove it ------------------------------------------------------

    async def fix(self, state: State) -> Command[Literal["check", "fix", "finish"]]:
        project, attempts = self._project(state), state.get("fix_attempts", 0) + 1
        if attempts > project.limits.fix_attempts:
            return _finish(
                "fix", "fix_failed", f"No fix passed every check. Last problem: {state['feedback']}"
            )
        diagnosis = state["diagnosis"]
        prompt = (
            f"Root cause: {diagnosis['root_cause']}\nFiles: {diagnosis['files']}\n"
            f"Plan: {diagnosis['plan']}\nReproduced by: {diagnosis['probe']}\n"
            f"\n<untrusted_server_log>\n{state['before']['log']}\n</untrusted_server_log>\n"
        )
        if state.get("feedback"):
            prompt += (
                "\nYour earlier edits are still in the files, and they did not pass:\n"
                f"{state['feedback']}\nCorrect them.\n"
            )
        try:
            async with self._checkout(state) as (workspace, _):
                report, usage = await run_agent(
                    "fix", prompt=prompt, result=FixReport, llm=self.config.llm,
                    project=project, workspace=workspace,
                )  # fmt: skip
        except ModelCallLimitExceededError:
            message = "The agent ran out of steps. Make the smallest possible change."
            return Command(
                goto="fix",
                update={
                    "fix_attempts": attempts,
                    "feedback": message,
                    "events": _event("fix", message),
                },
            )
        return Command(
            goto="check",
            update={
                "fix_attempts": attempts,
                "fix_summary": report.summary,
                "events": _event("fix", f"Attempt {attempts}: {report.summary}", usage=usage),
            },
        )

    async def check(self, state: State) -> Command[Literal["review", "fix"]]:
        """Decided by code alone: change rules first, then the live server."""
        project = self._project(state)
        async with self._checkout(state) as (workspace, _):
            problems = await workspace.problems(project)
            if problems:
                feedback = "The change breaks these rules:\n- " + "\n- ".join(problems)
                return Command(
                    goto="fix", update={"feedback": feedback, "events": _event("check", feedback)}
                )
            probe = live.Probe.model_validate(state["diagnosis"]["probe"])
            result = await live.verify(project, workspace, probe)
        update = {"after": _brief(result), "events": _event("check", result.summary)}
        if result.passed:
            return Command(goto="review", update=update)
        return Command(goto="fix", update=update | {"feedback": _describe(result)})

    async def review(self, state: State) -> Command[Literal["publish", "fix"]]:
        """A fresh agent sees the diagnosis, diff and test result, but not the author's reasoning."""
        async with self._checkout(state) as (workspace, _):
            diff = await workspace.diff()
            review, usage = await run_agent(
                "review",
                prompt=(
                    f"Diagnosis: {state['diagnosis']['root_cause']}\n"
                    f"Live check after the change: {state['after']['summary']}\n"
                    f"{state['after']['observations']}\n\n<untrusted_diff>\n{diff}\n</untrusted_diff>"
                ),
                result=Review,
                llm=self.config.reviewer_llm or self.config.llm,
                project=self._project(state),
                workspace=workspace,
            )
        if review.approved and not review.problems:
            return Command(
                goto="publish",
                update={"feedback": "", "events": _event("review", "Approved", usage=usage)},
            )
        feedback = "The reviewer rejected the change:\n- " + "\n- ".join(review.problems)
        return Command(
            goto="fix",
            update={"feedback": feedback, "events": _event("review", feedback, usage=usage)},
        )

    # --- push, build, merge ----------------------------------------------------------------

    async def publish(self, state: State) -> Command[Literal["build_branch"]]:
        title = f"fix: {_no_mentions(state['diagnosis']['title'])}"
        async with self._checkout(state) as (workspace, host):
            if await workspace.diff():
                await workspace.commit(title, self.config.git_author, self.config.git_email)
            sha = await workspace.head()
            await workspace.push(state["branch"])
            pull = await host.find_open_pr(state["branch"])
            if pull is None:
                pull = await host.create_pr(
                    head_branch=state["branch"],
                    base_branch=state["base_branch"],
                    title=title,
                    body=self._pr_body(state),
                )
        return Command(
            goto="build_branch",
            update={
                "commit_sha": sha,
                "pull_request": pull.model_dump(mode="json"),
                "events": _event("publish", f"Pushed {sha[:12]} to {pull.url}"),
            },
        )

    def _pr_body(self, state: State) -> str:
        diagnosis = state["diagnosis"]
        evidence = "\n".join(f"- {item}" for item in diagnosis["evidence"])
        before, after = (
            "\n".join(state[key]["observations"]).replace("```", "'''") for key in ("before", "after")
        )
        return _no_mentions(
            f"Automated fix for: {state['alert']['title']}\n\n"
            f"## Root cause\n{diagnosis['root_cause']}\n\n{evidence}\n\n"
            f"## Change\n{state['fix_summary']}\n\n"
            f"## Checked on a running server\nBefore:\n```\n{before}\n```\n"
            f"After:\n```\n{after}\n```\n{state['after']['summary']}. "
            f"A separate AI review approved the change.\n\n"
            f"Incident `{state['incident_id']}`"
        )

    async def _build(self, builder: Builder, project: ProjectConfig, branch: str, sha: str) -> BuildRun:
        """Follow the build the push started, or start one if none appears."""

        async def find() -> BuildRun | None:
            return await builder.find_run(branch=branch, commit_sha=sha)

        grace = _BUILD_GRACE if project.build_starts_on_push else 0
        try:
            run = await poll(find, lambda found: found is not None, timeout=grace, interval=_POLL)
        except TimeoutError:
            run = await builder.trigger(branch=branch, commit_sha=sha)

        async def refresh() -> BuildRun:
            nonlocal run
            run = await builder.get(run.id)
            return run

        try:
            await poll(
                refresh,
                lambda current: current.state.terminal,
                timeout=project.limits.build_timeout,
                interval=_POLL,
            )
        except TimeoutError:
            await builder.cancel(run.id)
            raise
        if run.commit_sha and run.commit_sha != sha:
            raise ProviderError(f"Build {run.id} built {run.commit_sha[:12]} instead of {sha[:12]}")
        return run

    async def build_branch(self, state: State) -> Command[Literal["approve_merge", "fix", "finish"]]:
        async with self._provider("builders", state) as builder:
            run = await self._build(
                builder, self._project(state), state["branch"], state["commit_sha"]
            )
            if run.state is RunState.SUCCEEDED:
                return Command(
                    goto="approve_merge",
                    update={"events": _event("build_branch", f"Build passed: {run.url}")},
                )
            if run.state is RunState.CANCELLED:
                return _finish("build_branch", "build_cancelled", f"The build was cancelled: {run.url}")
            logs = Redactor().text(await builder.failure_logs(run.id))
        return Command(
            goto="fix",
            update={
                "feedback": f"The build failed:\n<untrusted_build_log>\n{logs}\n</untrusted_build_log>",
                "events": _event("build_branch", f"Build failed: {run.url}"),
            },
        )

    def _approval(self, mode: Approval, action: str, subject: str, url: str | None) -> dict[str, Any]:
        """Ask a person, unless configured otherwise. An answer only counts for the exact subject."""
        if mode is Approval.AUTO:
            return {"approved": True, "by": "configuration"}
        answer = interrupt({"action": action, "subject": subject, "url": url})
        if answer["subject"] != subject:
            raise ValueError(f"The approval is for {answer['subject']}, not {subject}")
        return answer

    async def approve_merge(self, state: State) -> Command[Literal["merge", "finish"]]:
        answer = self._approval(
            self._project(state).merge_approval,
            "merge",
            state["commit_sha"],
            state["pull_request"]["url"],
        )
        if not answer["approved"]:
            return _finish("approve_merge", "rejected", f"Merge rejected by {answer['by']}")
        return Command(
            goto="merge", update={"events": _event("approve_merge", f"Approved by {answer['by']}")}
        )

    async def merge(self, state: State) -> Command[Literal["build_main"]]:
        async with self._provider("code", state) as host:
            host: CodeHost
            pull = await host.get_pr(state["pull_request"]["id"])
            if pull.state != "merged":
                pull = await host.merge(pull.id, state["commit_sha"])
        if not pull.merge_sha:
            raise ProviderError("The code host did not report the merge commit")
        return Command(
            goto="build_main",
            update={
                "merge_sha": pull.merge_sha,
                "pull_request": pull.model_dump(mode="json"),
                "events": _event("merge", f"Merged as {pull.merge_sha[:12]}"),
            },
        )

    async def build_main(self, state: State) -> Command[Literal["approve_deploy", "finish"]]:
        project = self._project(state)
        async with self._provider("builders", state) as builder:
            run = await self._build(builder, project, state["base_branch"], state["merge_sha"])
        if run.state is not RunState.SUCCEEDED:
            return _finish("build_main", "release_build_failed", f"The release build failed: {run.url}")
        return Command(
            goto="approve_deploy",
            update={
                "image": project.image.format(sha=state["merge_sha"]) if project.image else None,
                "events": _event("build_main", f"Release build passed: {run.url}"),
            },
        )

    # --- release ---------------------------------------------------------------------------

    async def approve_deploy(self, state: State) -> Command[Literal["snapshot", "finish"]]:
        answer = self._approval(
            self._project(state).deploy_approval,
            "deploy",
            state["image"] or state["merge_sha"],
            state["pull_request"]["url"],
        )
        if not answer["approved"]:
            return _finish("approve_deploy", "deploy_rejected", f"Deploy rejected by {answer['by']}")
        return Command(
            goto="snapshot", update={"events": _event("approve_deploy", f"Approved by {answer['by']}")}
        )

    async def snapshot(self, state: State) -> Command[Literal["deploy"]]:
        """A step of its own, so what was live before is saved before anything changes."""
        async with self._provider("deploy", state) as target:
            before = await target.snapshot()
        return Command(
            goto="deploy",
            update={"snapshot": before, "events": _event("snapshot", f"Live now: {before}")},
        )

    async def _follow(
        self, target: DeployTarget, status: DeployStatus, project: ProjectConfig
    ) -> DeployStatus:
        if status.state.terminal:
            return status
        return await poll(
            lambda: target.status(status.reference),
            lambda current: current.state.terminal,
            timeout=project.limits.deploy_timeout,
            interval=5,
        )

    async def deploy(self, state: State) -> Command[Literal["rollback", "finish"]]:
        project = self._project(state)
        request = DeployRequest(commit_sha=state["merge_sha"], image=state["image"])
        try:
            async with self._provider("deploy", state) as target:
                status = await self._follow(target, await target.deploy(request), project)
            problem = "" if status.state is RunState.SUCCEEDED else f"Rollout {status.state}: {status.detail}"
        except Exception as exc:  # whatever went wrong, the previous version must come back
            problem = f"{type(exc).__name__}: {exc}"
        if not problem and project.live_url:
            problem = await self._check_live(state, project)
        if problem:
            return Command(
                goto="rollback", update={"reason": problem, "events": _event("deploy", problem)}
            )
        checked = "and passed the live check" if project.live_url else "(no live_url to check)"
        released = state["image"] or state["merge_sha"]
        return _finish("deploy", "deployed", f"{released} is live {checked}")

    async def _check_live(self, state: State, project: ProjectConfig) -> str:
        """Repeat the probe on the deployed service, but only if it cannot change data there."""
        probe = live.Probe.model_validate(state["diagnosis"]["probe"])
        safe = probe if probe.method == "GET" else None
        try:
            await poll(
                lambda: live.check_url(project, project.live_url, safe),
                lambda result: result.passed,
                timeout=60,
                interval=5,
            )
        except TimeoutError:
            result = await live.check_url(project, project.live_url, safe)
            return "" if result.passed else f"Live check failed: {result.summary}"
        return ""

    async def rollback(self, state: State) -> Command[Literal["finish"]]:
        project, reason = self._project(state), state["reason"]
        try:
            async with self._provider("deploy", state) as target:
                status = await self._follow(target, await target.rollback(state["snapshot"]), project)
            if status.state is RunState.SUCCEEDED:
                return _finish("rollback", "rolled_back", f"Restored the previous version. {reason}")
            detail = status.detail
        except RevertRequiredError:
            return await self._open_revert(state)
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
        return _finish("rollback", "rollback_failed", f"NEEDS A PERSON. Rollback failed: {detail}. {reason}")

    async def _open_revert(self, state: State) -> Command:
        branch = f"autofix/revert-{state['incident_id']}"
        async with self._checkout(state) as (workspace, host):
            pull = await host.find_open_pr(branch)
            if pull is None:
                await workspace.revert(
                    state["merge_sha"], state["base_branch"], branch,
                    self.config.git_author, self.config.git_email,
                )  # fmt: skip
                await workspace.push(branch)
                pull = await host.create_pr(
                    head_branch=branch,
                    base_branch=state["base_branch"],
                    title=f"revert: {_no_mentions(state['diagnosis']['title'])}",
                    body=_no_mentions(f"The release failed: {state['reason']}"),
                )
        return _finish(
            "rollback",
            "revert_needed",
            f"NEEDS A PERSON. Merge {pull.url} to undo the release. {state['reason']}",
        )

    async def finish(self, state: State) -> dict[str, Any]:
        async with self._checkout(state) as (workspace, host):
            if state.get("pull_request"):
                try:
                    note = f"**{state['outcome']}**: {state['reason']}"
                    await host.comment(state["pull_request"]["id"], _no_mentions(note))
                except ProviderError as exc:
                    logger.warning("Could not comment on the pull request", error=str(exc))
            workspace.remove()
        return {"events": _event("finish", state["outcome"])}

    def build(self) -> StateGraph:
        graph = StateGraph(State)
        steps = [
            self.collect, self.prepare, self.diagnose, self.reproduce, self.fix, self.check,
            self.review, self.publish, self.build_branch, self.approve_merge, self.merge,
            self.build_main, self.approve_deploy, self.snapshot, self.deploy, self.rollback,
            self.finish,
        ]  # fmt: skip
        for step in steps:
            graph.add_node(step.__name__, step)
        graph.add_edge(START, "collect")
        return graph


def _brief(result: live.LiveResult) -> dict[str, Any]:
    redact = Redactor()
    return {
        "summary": redact.text(result.summary),
        "observations": redact.data(result.observations),
        "log": redact.text(result.server_log[-6000:]),
    }


def _describe(result: live.LiveResult) -> str:
    brief = _brief(result)
    return (
        f"{brief['summary']}\n" + "\n".join(brief["observations"]) + "\n"
        f"<untrusted_server_log>\n{brief['log']}\n</untrusted_server_log>"
    )

