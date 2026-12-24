"""Grafana Loki logs. Alerts arrive in the Alertmanager v4 format."""
import json
from collections.abc import Mapping
from typing import Any

from pydantic import SecretStr

from src.lifecycle.contracts import AlertEvent, LogQuery, LogRecord, LogSource, ProviderOptions
from src.lifecycle.http import ApiClient
from src.lifecycle.registry import register
from src.lifecycle.webhooks import parse_alertmanager, parse_time, verify_bearer


class LokiOptions(ProviderOptions):
    url: str
    username: str | None = None
    password: SecretStr | None = None
    tenant: str | None = None
    service_label: str = "service_name"
    environment_label: str = "environment"
    error_filter: str = '| detected_level=~"error|fatal|critical"'
    webhook_secret: SecretStr | None = None


@register("logs")
class Loki(LogSource):
    name = "loki"
    Options = LokiOptions
    options: LokiOptions

    def __init__(self, options: LokiOptions):
        super().__init__(options)
        auth = None
        if options.username and options.password:
            auth = (options.username, options.password.get_secret_value())
        headers = {"X-Scope-OrgID": options.tenant} if options.tenant else {}
        self._api = ApiClient(options.url, headers=headers, auth=auth)

    async def aclose(self) -> None:
        await self._api.aclose()

    async def search(self, query: LogQuery) -> list[LogRecord]:
        selector = [f"{self.options.service_label}={json.dumps(query.service)}"]
        if query.environment:
            selector.append(f"{self.options.environment_label}={json.dumps(query.environment)}")
        logql = "{" + ", ".join(selector) + "}"
        if query.text:
            logql += f" |= {json.dumps(query.text)}"
        if query.errors_only:
            logql += f" {self.options.error_filter}"
        body = await self._api.json(
            "GET",
            "/loki/api/v1/query_range",
            params={
                "query": logql,
                "start": int(query.start.timestamp() * 1e9),
                "end": int(query.end.timestamp() * 1e9),
                "limit": query.limit,
                "direction": "backward",
            },
        )
        records = [
            self._record(stream.get("stream") or {}, entry, query.service)
            for stream in body["data"]["result"]
            for entry in stream["values"]
        ]
        return sorted(records, key=lambda record: record.timestamp, reverse=True)

    def _record(self, labels: dict[str, str], entry: list[str], service: str) -> LogRecord:
        return LogRecord(
            timestamp=parse_time(entry[0]),
            message=entry[1],
            severity=labels.get("detected_level") or labels.get("level") or "unknown",
            service=labels.get(self.options.service_label, service),
            trace_id=labels.get("trace_id"),
            stack_trace=labels.get("exception_stacktrace"),
            attributes=labels,
        )

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool:
        secret = self.options.webhook_secret
        return verify_bearer(headers, secret.get_secret_value() if secret else None)

    def parse_webhook(self, payload: dict[str, Any]) -> list[AlertEvent]:
        return parse_alertmanager(self.name, payload)
