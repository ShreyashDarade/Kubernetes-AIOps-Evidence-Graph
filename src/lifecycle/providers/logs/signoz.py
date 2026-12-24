"""SigNoz logs through the v5 query API (v3 and v4 are removed on 2027-02-03)."""
from collections.abc import Mapping
from typing import Any

from pydantic import Field, SecretStr

from src.lifecycle.contracts import AlertEvent, LogQuery, LogRecord, LogSource, ProviderOptions
from src.lifecycle.http import ApiClient
from src.lifecycle.registry import register
from src.lifecycle.webhooks import parse_alertmanager, parse_time, verify_bearer

_PAGE = 100


class SigNozOptions(ProviderOptions):
    url: str
    api_key: SecretStr
    webhook_secret: SecretStr | None = None
    error_levels: list[str] = Field(default_factory=lambda: ["ERROR", "FATAL", "error", "fatal"])
    environment_attribute: str = "deployment.environment"


@register("logs")
class SigNoz(LogSource):
    name = "signoz"
    Options = SigNozOptions
    options: SigNozOptions

    def __init__(self, options: SigNozOptions):
        super().__init__(options)
        self._api = ApiClient(options.url, headers={"SIGNOZ-API-KEY": options.api_key.get_secret_value()})

    async def aclose(self) -> None:
        await self._api.aclose()

    async def search(self, query: LogQuery) -> list[LogRecord]:
        terms = [f"service.name = {_quote(query.service)}"]
        if query.environment:
            terms.append(f"{self.options.environment_attribute} = {_quote(query.environment)}")
        if query.errors_only:
            terms.append(f"severity_text IN ({', '.join(_quote(v) for v in self.options.error_levels)})")
        if query.text:
            terms.append(f"body CONTAINS {_quote(query.text)}")

        records: list[LogRecord] = []
        while len(records) < query.limit:
            size = min(_PAGE, query.limit - len(records))
            rows = await self._page(query, " AND ".join(terms), offset=len(records), limit=size)
            records += [_record(row, query.service) for row in rows]
            if len(rows) < size:
                break
        return records

    async def _page(self, query: LogQuery, expression: str, *, offset: int, limit: int) -> list[dict]:
        spec = {
            "name": "A",
            "signal": "logs",
            "filter": {"expression": expression},
            "order": [
                {"key": {"name": "timestamp"}, "direction": "desc"},
                {"key": {"name": "id"}, "direction": "desc"},
            ],
            "offset": offset,
            "limit": limit,
        }
        body = await self._api.json(
            "POST",
            "/api/v5/query_range",
            idempotent=True,
            json={
                "start": int(query.start.timestamp() * 1000),
                "end": int(query.end.timestamp() * 1000),
                "requestType": "raw",
                "compositeQuery": {"queries": [{"type": "builder_query", "spec": spec}]},
                "variables": {},
            },
        )
        results = body["data"]["data"].get("results") or []
        return (results[0].get("rows") or []) if results else []

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool:
        secret = self.options.webhook_secret
        return verify_bearer(headers, secret.get_secret_value() if secret else None)

    def parse_webhook(self, payload: dict[str, Any]) -> list[AlertEvent]:
        return parse_alertmanager(self.name, payload)


def _quote(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _record(row: dict[str, Any], service: str) -> LogRecord:
    data = row.get("data") or {}
    attributes = data.get("attributes_string") or {}
    return LogRecord(
        timestamp=parse_time(row.get("timestamp") or data.get("timestamp")),
        message=str(data.get("body") or ""),
        severity=str(data.get("severity_text") or "unknown").lower(),
        service=(data.get("resources_string") or {}).get("service.name", service),
        trace_id=data.get("trace_id") or None,
        stack_trace=attributes.get("exception.stacktrace"),
        attributes=attributes,
    )
