"""Lifecycle API. Run with `uvicorn src.lifecycle.app:app`.

It is a separate service from the ingestion API because it holds the credentials that can push,
build and deploy.
"""
import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from src.config import settings
from src.lifecycle.config import LifecycleConfig, load_config
from src.lifecycle.contracts import AlertEvent, LogSource
from src.lifecycle.registry import KINDS, available, create
from src.lifecycle.service import LifecycleService, RunConflictError, open_checkpointer
from src.lifecycle.skills import load_catalog

_MAX_WEBHOOK_BYTES = 1_000_000


async def _check_providers(config: LifecycleConfig) -> None:
    """Fail at startup, not halfway through an incident, if a provider is misconfigured."""
    for name, project in config.projects.items():
        chosen = {"logs": project.logs, "code": project.code, "builders": project.builder,
                  "deploy": project.deploy}  # fmt: skip
        for kind, provider in chosen.items():
            try:
                await create(kind, provider).aclose()
            except Exception as exc:
                raise RuntimeError(f"Project {name!r}, {kind} provider: {exc}") from exc


@asynccontextmanager
async def lifespan(app: FastAPI):
    config = load_config()
    app.state.skills = load_catalog()
    await _check_providers(config)
    async with open_checkpointer(settings.lifecycle_database_url) as checkpointer:
        service = LifecycleService(config, checkpointer)
        await service.open()
        app.state.service = service
        try:
            yield
        finally:
            await service.close()


app = FastAPI(title="AIOps Lifecycle", version="1.0.0", lifespan=lifespan)
_bearer = HTTPBearer(auto_error=False)


def get_service(request: Request) -> LifecycleService:
    return request.app.state.service


Service = Annotated[LifecycleService, Depends(get_service)]


def require_token(
    service: Service, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)]
) -> None:
    token = service.config.api_token
    if token is None:
        raise HTTPException(503, "api_token is not configured")
    given = credentials.credentials if credentials else ""
    if not secrets.compare_digest(given.encode(), token.get_secret_value().encode()):
        raise HTTPException(401, "Invalid token", headers={"WWW-Authenticate": "Bearer"})


class StartRequest(BaseModel):
    project: str
    title: str = Field(min_length=1, max_length=500)
    description: str = Field(default="", max_length=10_000)
    started_at: datetime | None = Field(default=None, description="When it began failing")


class Decision(BaseModel):
    approved: bool
    subject: str = Field(description="The commit or image being decided on, from pending_approval")
    by: str = Field(min_length=1, max_length=200)


class Accepted(BaseModel):
    run_id: str
    created: bool = Field(description="False if an existing run already covers this alert")


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/v1/lifecycle/webhooks/{project}", status_code=202)
async def webhook(project: str, request: Request, service: Service) -> list[Accepted]:
    """Alerts from the project's log source, authenticated the way that source signs them."""
    settings_for = service.config.projects.get(project)
    if settings_for is None:
        raise HTTPException(404, "Unknown project")
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_WEBHOOK_BYTES:
            raise HTTPException(413, "Payload too large")
    source: LogSource = create("logs", settings_for.logs)
    try:
        if not source.verify_webhook(request.headers, body):
            raise HTTPException(401, "Invalid webhook signature or token")
        try:
            alerts = source.parse_webhook(json.loads(body))
        except (ValueError, KeyError, TypeError, AttributeError) as exc:
            raise HTTPException(422, f"Unexpected payload: {type(exc).__name__} {exc}") from exc
    finally:
        await source.aclose()
    accepted = []
    for alert in alerts:
        if alert.firing and alert.service in ("", settings_for.service):
            run_id, created = await service.start(project, alert)
            accepted.append(Accepted(run_id=run_id, created=created))
    return accepted


router = APIRouter(prefix="/api/v1/lifecycle", dependencies=[Depends(require_token)])


@router.get("/providers")
async def providers() -> dict[str, list[str]]:
    return {kind: available(kind) for kind in KINDS}


@router.get("/skills")
async def skills(request: Request) -> dict[str, dict[str, str]]:
    return request.app.state.skills


@router.post("/runs", status_code=202)
async def start_run(body: StartRequest, service: Service) -> Accepted:
    project = service.config.projects.get(body.project)
    if project is None:
        raise HTTPException(404, "Unknown project")
    started = {"started_at": body.started_at} if body.started_at else {}
    alert = AlertEvent(
        source="manual", external_id=f"manual-{uuid4().hex}", title=body.title,
        description=body.description, service=project.service, **started,
    )  # fmt: skip
    run_id, created = await service.start(body.project, alert)
    return Accepted(run_id=run_id, created=created)


@router.get("/runs")
async def list_runs(service: Service, status: str | None = None) -> list[dict[str, Any]]:
    return await service.list_runs(status=status)


@router.get("/runs/{run_id}")
async def get_run(run_id: str, service: Service) -> dict[str, Any]:
    run = await service.get_run(run_id)
    if run is None:
        raise HTTPException(404, "Unknown run")
    return run


@router.post("/runs/{run_id}/decision", status_code=202)
async def decide(run_id: str, body: Decision, service: Service) -> None:
    await _act(service, run_id, service.decide, **body.model_dump())


@router.post("/runs/{run_id}/retry", status_code=202)
async def retry(run_id: str, service: Service) -> None:
    await _act(service, run_id, service.retry)


@router.post("/runs/{run_id}/abandon", status_code=202)
async def abandon(run_id: str, service: Service) -> None:
    await _act(service, run_id, service.abandon)


async def _act(service: LifecycleService, run_id: str, action: Any, **values: Any) -> None:
    if await service.get_run(run_id) is None:
        raise HTTPException(404, "Unknown run")
    try:
        await action(run_id, **values)
    except RunConflictError as exc:
        raise HTTPException(409, str(exc)) from exc


app.include_router(router)
