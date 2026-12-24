"""Webhook authentication and the Alertmanager v4 payload that several sources share."""
import hashlib
import hmac
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from src.lifecycle.contracts import AlertEvent

_SERVICE_LABELS = ("service", "service_name", "service.name", "app", "job")
_ENVIRONMENT_LABELS = ("environment", "env", "deployment.environment")


def header(headers: Mapping[str, str], name: str) -> str:
    return next((value for key, value in headers.items() if key.lower() == name.lower()), "")


def verify_bearer(headers: Mapping[str, str], secret: str | None) -> bool:
    if not secret:
        return False
    return hmac.compare_digest(header(headers, "authorization").encode(), f"Bearer {secret}".encode())


def verify_hmac_sha256(body: bytes, signature: str, secret: str | None) -> bool:
    if not secret:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), signature.removeprefix("sha256=").encode())


def parse_time(value: Any) -> datetime:
    """Parse ISO-8601 or epoch (seconds, ms or ns). Falls back to now for alerts without a time."""
    if value in (None, ""):
        return datetime.now(UTC)
    if isinstance(value, int | float) or str(value).isdigit():
        number = float(value)
        while number > 1e11:
            number /= 1000
        return datetime.fromtimestamp(number, UTC)
    parsed = datetime.fromisoformat(str(value))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _first(labels: Mapping[str, Any], names: tuple[str, ...]) -> str | None:
    return next((str(labels[name]) for name in names if labels.get(name)), None)


def parse_alertmanager(source: str, payload: Mapping[str, Any]) -> list[AlertEvent]:
    events = []
    for alert in payload.get("alerts") or []:
        labels = {**(payload.get("commonLabels") or {}), **(alert.get("labels") or {})}
        notes = {**(payload.get("commonAnnotations") or {}), **(alert.get("annotations") or {})}
        name = labels.get("alertname") or "alert"
        service = _first(labels, _SERVICE_LABELS) or ""
        events.append(
            AlertEvent(
                source=source,
                external_id=alert.get("fingerprint") or f"{name}:{service}",
                title=notes.get("summary") or name,
                service=service,
                firing=alert.get("status") == "firing",
                environment=_first(labels, _ENVIRONMENT_LABELS),
                severity=labels.get("severity") or "warning",
                description=notes.get("description") or notes.get("info") or "",
                started_at=parse_time(alert.get("startsAt")),
                url=alert.get("generatorURL") or None,
            )
        )
    return events
