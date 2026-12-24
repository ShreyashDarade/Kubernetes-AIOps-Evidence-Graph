"""Elasticsearch and OpenSearch logs, using ECS field names unless configured otherwise.

Neither product has a fixed webhook body, so configure the connector to send:
{"alert_id": "...", "title": "...", "service": "...", "status": "firing",
 "severity": "...", "description": "...", "started_at": "...", "url": "..."}
"""
from collections.abc import Mapping
from typing import Any

from pydantic import Field, SecretStr, model_validator

from src.lifecycle.contracts import AlertEvent, LogQuery, LogRecord, LogSource, ProviderOptions
from src.lifecycle.http import ApiClient
from src.lifecycle.registry import register
from src.lifecycle.webhooks import parse_time, verify_bearer


class ElasticsearchOptions(ProviderOptions):
    url: str
    index: str = "logs-*"
    api_key: SecretStr | None = Field(default=None, description="Elasticsearch encoded API key")
    username: str | None = Field(default=None, description="Basic auth, for example on OpenSearch")
    password: SecretStr | None = None
    error_levels: list[str] = Field(
        default_factory=lambda: ["error", "ERROR", "fatal", "FATAL", "critical", "CRITICAL"]
    )
    timestamp_field: str = "@timestamp"
    message_field: str = "message"
    level_field: str = "log.level"
    service_field: str = "service.name"
    environment_field: str = "service.environment"
    trace_field: str = "trace.id"
    stack_field: str = "error.stack_trace"
    webhook_secret: SecretStr | None = None

    @model_validator(mode="after")
    def _one_credential(self) -> "ElasticsearchOptions":
        if bool(self.api_key) == bool(self.username and self.password):
            raise ValueError("Set either api_key, or username and password")
        return self


@register("logs")
class Elasticsearch(LogSource):
    name = "elasticsearch"
    Options = ElasticsearchOptions
    options: ElasticsearchOptions

    def __init__(self, options: ElasticsearchOptions):
        super().__init__(options)
        if options.api_key:
            headers = {"Authorization": f"ApiKey {options.api_key.get_secret_value()}"}
            self._api = ApiClient(options.url, headers=headers)
        else:
            self._api = ApiClient(
                options.url, auth=(options.username, options.password.get_secret_value())
            )

    async def aclose(self) -> None:
        await self._api.aclose()

    async def search(self, query: LogQuery) -> list[LogRecord]:
        o = self.options
        window = {"gte": query.start.isoformat(), "lt": query.end.isoformat()}
        filters: list[dict[str, Any]] = [
            {"term": {o.service_field: query.service}},
            {"range": {o.timestamp_field: window}},
        ]
        if query.environment:
            filters.append({"term": {o.environment_field: query.environment}})
        if query.errors_only:
            filters.append({"terms": {o.level_field: o.error_levels}})
        if query.text:
            filters.append({"match_phrase": {o.message_field: query.text}})
        body = await self._api.json(
            "POST",
            f"/{o.index}/_search",
            idempotent=True,
            json={
                "size": query.limit,
                "sort": [{o.timestamp_field: "desc"}],
                "query": {"bool": {"filter": filters}},
            },
        )
        return [self._record(hit["_source"], query.service) for hit in body["hits"]["hits"]]

    def _record(self, source: dict[str, Any], service: str) -> LogRecord:
        o = self.options
        return LogRecord(
            timestamp=parse_time(_field(source, o.timestamp_field)),
            message=str(_field(source, o.message_field) or ""),
            severity=str(_field(source, o.level_field) or "unknown").lower(),
            service=_field(source, o.service_field) or service,
            trace_id=_field(source, o.trace_field),
            stack_trace=_field(source, o.stack_field),
        )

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
                firing=payload.get("status", "firing") == "firing",
                severity=payload.get("severity") or "warning",
                description=payload.get("description") or "",
                started_at=parse_time(payload.get("started_at")),
                url=payload.get("url"),
            )
        ]


def _field(source: dict[str, Any], path: str) -> Any:
    """Read `a.b.c` whether the document stores it as dotted keys, nested objects or a mix."""
    if path in source:
        return source[path]
    head, _, rest = path.partition(".")
    while rest:
        if isinstance(source.get(head), dict):
            return _field(source[head], rest)
        part, _, rest = rest.partition(".")
        head = f"{head}.{part}"
    return None
