"""Datadog logs through the v2 search API.

Datadog has no fixed webhook body, so set the webhook's payload to:
{"alert_id": "$ALERT_CYCLE_KEY", "title": "$ALERT_TITLE", "transition": "$ALERT_TRANSITION",
 "service": "$TAGS[service]", "ts": "$DATE_POSIX", "link": "$LINK", "msg": "$EVENT_MSG"}
and add a custom header: {"Authorization": "Bearer <webhook_secret>"}
"""
from collections.abc import Mapping
from typing import Any

from pydantic import SecretStr

from src.lifecycle.contracts import AlertEvent, LogQuery, LogRecord, LogSource, ProviderOptions
from src.lifecycle.http import ApiClient
from src.lifecycle.registry import register
from src.lifecycle.webhooks import parse_time, verify_bearer


class DatadogOptions(ProviderOptions):
    site: str = "datadoghq.com"
    api_key: SecretStr
    app_key: SecretStr
    webhook_secret: SecretStr | None = None


@register("logs")
class Datadog(LogSource):
    name = "datadog"
    Options = DatadogOptions
    options: DatadogOptions

    def __init__(self, options: DatadogOptions):
        super().__init__(options)
        self._api = ApiClient(
            f"https://api.{options.site}",
            headers={
                "DD-API-KEY": options.api_key.get_secret_value(),
                "DD-APPLICATION-KEY": options.app_key.get_secret_value(),
            },
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    async def search(self, query: LogQuery) -> list[LogRecord]:
        terms = [f"service:{query.service}"]
        if query.environment:
            terms.append(f"env:{query.environment}")
        if query.errors_only:
            terms.append("status:(error OR critical OR alert OR emergency)")
        if query.text:
            escaped = query.text.replace("\\", "\\\\").replace('"', '\\"')
            terms.append(f'"{escaped}"')
        body = await self._api.json(
            "POST",
            "/api/v2/logs/events/search",
            idempotent=True,
            json={
                "filter": {
                    "from": query.start.isoformat(),
                    "to": query.end.isoformat(),
                    "query": " ".join(terms),
                },
                "sort": "-timestamp",
                "page": {"limit": query.limit},
            },
        )
        return [_record(item["attributes"]) for item in body.get("data") or []]

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool:
        secret = self.options.webhook_secret
        return verify_bearer(headers, secret.get_secret_value() if secret else None)

    def parse_webhook(self, payload: dict[str, Any]) -> list[AlertEvent]:
        return [
            AlertEvent(
                source=self.name,
                external_id=str(payload["alert_id"]),
                title=payload["title"],
                service=payload["service"],
                firing="recovered" not in str(payload.get("transition", "")).lower(),
                description=payload.get("msg") or "",
                started_at=parse_time(payload.get("ts")),
                url=payload.get("link"),
            )
        ]


def _record(item: dict[str, Any]) -> LogRecord:
    custom = item.get("attributes") or {}
    error = custom.get("error") if isinstance(custom.get("error"), dict) else {}
    return LogRecord(
        timestamp=parse_time(item.get("timestamp")),
        message=str(item.get("message") or error.get("message") or ""),
        severity=str(item.get("status") or "unknown").lower(),
        service=item.get("service"),
        trace_id=custom.get("trace_id") or item.get("trace_id"),
        stack_trace=error.get("stack") or custom.get("error.stack"),
        attributes=custom,
    )
