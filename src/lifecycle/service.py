"""Starts, stores, resumes and approves lifecycle runs."""
import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import uuid4

import sqlalchemy as sa
import structlog
from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.types import Command
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from src.config import settings
from src.lifecycle.config import LifecycleConfig
from src.lifecycle.contracts import AlertEvent
from src.lifecycle.graph import Lifecycle
from src.lifecycle.redaction import Redactor

logger = structlog.get_logger()

_COOLDOWN = timedelta(hours=1)  # so a fix that failed is not retried on every repeat of the alert
_metadata = sa.MetaData()
_runs = sa.Table(
    "lifecycle_runs",
    _metadata,
    sa.Column("id", sa.String(64), primary_key=True),
    sa.Column("project", sa.String(200), nullable=False, index=True),
    # The project name while the run is active, then NULL. Unique, so a project has one active run.
    sa.Column("lease", sa.String(200), nullable=True, unique=True),
    sa.Column("alert_id", sa.String(500), nullable=False, index=True),
    sa.Column("title", sa.Text, nullable=False),
    sa.Column("status", sa.String(40), nullable=False),
    sa.Column("detail", sa.Text, nullable=False, default=""),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
)


class RunConflictError(RuntimeError):
    """The run is not in a state that allows this."""


@asynccontextmanager
async def open_checkpointer(url: str) -> AsyncIterator[BaseCheckpointSaver]:
    parsed = make_url(url)
    if parsed.get_backend_name() == "sqlite":
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        async with AsyncSqliteSaver.from_conn_string(parsed.database) as saver:
            yield saver
    else:
        # psycopg needs a selector event loop, which Windows does not use by default.
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
        from psycopg.rows import dict_row
        from psycopg_pool import AsyncConnectionPool

        dsn = parsed.set(drivername="postgresql").render_as_string(hide_password=False)
        options = {"autocommit": True, "prepare_threshold": 0, "row_factory": dict_row}
        async with AsyncConnectionPool(dsn, kwargs=options, max_size=10) as pool:
            saver = AsyncPostgresSaver(pool)
            await saver.setup()
            yield saver


class LifecycleService:
    def __init__(self, config: LifecycleConfig, checkpointer: BaseCheckpointSaver):
        self.config = config
        self._graph = Lifecycle(config).build().compile(checkpointer=checkpointer)
        self._engine = create_async_engine(settings.lifecycle_database_url)
        self._slots = asyncio.Semaphore(settings.lifecycle_max_concurrent_runs)
        self._tasks: dict[str, asyncio.Task[None]] = {}

    async def open(self) -> None:
        async with self._engine.begin() as connection:
            await connection.run_sync(_metadata.create_all)
        for run in await self.list_runs(status="running", limit=1000):
            logger.info("Resuming run after restart", run_id=run["id"])
            self._launch(run["id"], None)

    async def close(self) -> None:
        tasks = list(self._tasks.values())
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._engine.dispose()

    async def _update(self, run_id: str, **values: Any) -> None:
        async with self._engine.begin() as connection:
            await connection.execute(
                _runs.update().where(_runs.c.id == run_id).values(updated_at=datetime.now(UTC), **values)
            )

    async def _claim(self, run_id: str, expected: tuple[str, ...]) -> None:
        """Move to running only from an expected status, so two requests cannot both proceed."""
        async with self._engine.begin() as connection:
            result = await connection.execute(
                _runs.update()
                .where(_runs.c.id == run_id, _runs.c.status.in_(expected))
                .values(status="running", detail="", updated_at=datetime.now(UTC))
            )
        if result.rowcount != 1:
            raise RunConflictError(f"The run is not {' or '.join(expected)}")

    async def start(self, project: str, alert: AlertEvent) -> tuple[str, bool]:
        """Returns the run ID, and False if an existing run already covers this alert."""
        now, run_id = datetime.now(UTC), uuid4().hex[:12]
        recent = (
            sa.select(_runs.c.id)
            .where(_runs.c.project == project, _runs.c.alert_id == alert.external_id)
            .where(_runs.c.lease.is_(None), _runs.c.updated_at > now - _COOLDOWN)
            .limit(1)
        )
        active = sa.select(_runs.c.id).where(_runs.c.lease == project)
        async with self._engine.connect() as connection:
            existing = await connection.scalar(active) or await connection.scalar(recent)
        if existing:
            return existing, False
        row = {
            "id": run_id, "project": project, "lease": project, "alert_id": alert.external_id,
            "title": Redactor().text(alert.title), "status": "running", "detail": "",
            "created_at": now, "updated_at": now,
        }  # fmt: skip
        try:
            async with self._engine.begin() as connection:
                await connection.execute(_runs.insert().values(row))
        except IntegrityError:  # another request took the lease in between
            async with self._engine.connect() as connection:
                return await connection.scalar(active) or run_id, False
        first = {
            "incident_id": run_id, "project": project, "alert": alert.model_dump(mode="json"),
            "events": [],
        }  # fmt: skip
        # Save the input before answering, so an accepted alert survives a crash.
        await self._graph.aupdate_state(self._thread(run_id), first, as_node="__start__")
        self._launch(run_id, None)
        return run_id, True

    def _thread(self, run_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": run_id}, "recursion_limit": 100}

    def _launch(self, run_id: str, value: Command | None) -> None:
        task = asyncio.create_task(self._execute(run_id, value))
        self._tasks[run_id] = task
        task.add_done_callback(lambda _: self._tasks.pop(run_id, None))

    async def _execute(self, run_id: str, value: Command | None) -> None:
        try:
            async with self._slots:
                await self._graph.ainvoke(value, self._thread(run_id), durability="sync")
            state = await self._graph.aget_state(self._thread(run_id))
            if state.interrupts:
                pending = state.interrupts[0].value
                await self._update(
                    run_id, status="waiting", detail=f"{pending['action']} {pending['subject']}"
                )
            else:
                await self._update(
                    run_id, status=state.values["outcome"], detail=state.values["reason"], lease=None
                )
        except asyncio.CancelledError:
            raise  # shutting down; the run stays "running" and resumes on the next start
        except Exception as exc:
            logger.exception("Lifecycle run stopped", run_id=run_id)
            detail = Redactor().text(f"{type(exc).__name__}: {exc}")
            await self._update(run_id, status="error", detail=detail[:4000])

    async def list_runs(self, *, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        query = sa.select(_runs).order_by(_runs.c.created_at.desc()).limit(limit)
        if status:
            query = query.where(_runs.c.status == status)
        async with self._engine.connect() as connection:
            return [dict(row) for row in (await connection.execute(query)).mappings()]

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        async with self._engine.connect() as connection:
            query = sa.select(_runs).where(_runs.c.id == run_id)
            row = (await connection.execute(query)).mappings().first()
        if row is None:
            return None
        state = await self._graph.aget_state(self._thread(run_id))
        keys = ("diagnosis", "before", "after", "fix_summary", "commit_sha", "pull_request",
                "merge_sha", "image", "snapshot", "events")  # fmt: skip
        return {
            **row,
            "next": list(state.next),
            "pending_approval": state.interrupts[0].value if state.interrupts else None,
            **{key: state.values.get(key) for key in keys},
        }

    async def decide(self, run_id: str, *, approved: bool, subject: str, by: str) -> None:
        state = await self._graph.aget_state(self._thread(run_id))
        if not state.interrupts:
            raise RunConflictError("The run is not waiting for a decision")
        if state.interrupts[0].value["subject"] != subject:
            raise RunConflictError(f"The run is waiting on {state.interrupts[0].value['subject']}")
        await self._claim(run_id, ("waiting",))
        self._launch(run_id, Command(resume={"approved": approved, "subject": subject, "by": by}))

    async def retry(self, run_id: str) -> None:
        """Continue a run that stopped on an error, from the step that failed."""
        await self._claim(run_id, ("error",))
        self._launch(run_id, None)

    async def abandon(self, run_id: str) -> None:
        """Give up on a stopped run, so the project can start another one."""
        await self._claim(run_id, ("error", "waiting"))
        await self._update(run_id, status="abandoned", lease=None)
