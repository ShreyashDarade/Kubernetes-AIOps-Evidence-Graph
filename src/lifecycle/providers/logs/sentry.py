"""Sentry issues. The only source here with structured stack frames."""
import asyncio
import json
from collections.abc import Mapping
from typing import Any

from pydantic import SecretStr

from src.lifecycle.contracts import AlertEvent, LogQuery, LogRecord, LogSource, ProviderOptions
from src.lifecycle.http import ApiClient
from src.lifecycle.registry import register
from src.lifecycle.webhooks import header, parse_time, verify_hmac_sha256

_MAX_ISSUES = 20  # each issue costs one more request for its latest event


class SentryOptions(ProviderOptions):
    url: str = "https://sentry.io"
    organization: str
    project: str
    token: SecretStr
    client_secret: SecretStr | None = None


@register("logs")
class Sentry(LogSource):
    name = "sentry"
    Options = SentryOptions
    options: SentryOptions

    def __init__(self, options: SentryOptions):
        super().__init__(options)
        self._api = ApiClient(
            options.url, headers={"Authorization": f"Bearer {options.token.get_secret_value()}"}
        )

    async def aclose(self) -> None:
        await self._api.aclose()

    async def search(self, query: LogQuery) -> list[LogRecord]:
        """A Sentry project stands for a service, so `query.service` is not sent."""
        terms = ["is:unresolved"]
        if query.errors_only:
            terms.append("level:[error,fatal]")
        if query.text:
            terms.append(json.dumps(query.text))
        params: dict[str, Any] = {
            "project": self.options.project,
            "query": " ".join(terms),
            "start": query.start.isoformat(),
            "end": query.end.isoformat(),
            "limit": min(query.limit, _MAX_ISSUES),
            "sort": "date",
        }
        if query.environment:
            params["environment"] = query.environment
        base = f"/api/0/organizations/{self.options.organization}/issues"
        issues = await self._api.json("GET", f"{base}/", params=params)
        events = await asyncio.gather(
            *(self._api.json("GET", f"{base}/{issue['id']}/events/latest/") for issue in issues)
        )
        return [_record(i, e, query.service) for i, e in zip(issues, events, strict=True)]

    def verify_webhook(self, headers: Mapping[str, str], body: bytes) -> bool:
        secret = self.options.client_secret
        return verify_hmac_sha256(
            body,
            header(headers, "sentry-hook-signature"),
            secret.get_secret_value() if secret else None,
        )

    def parse_webhook(self, payload: dict[str, Any]) -> list[AlertEvent]:
        event = (payload.get("data") or {}).get("event")
        if not event:
            return []  # installation, comment and similar hooks are not failures
        return [
            AlertEvent(
                source=self.name,
                external_id=str(event["issue_id"]),
                title=event.get("title") or "Sentry issue",
                service=self.options.project,
                environment=dict(event.get("tags") or []).get("environment"),
                severity=event.get("level") or "error",
                description=event.get("message") or "",
                started_at=parse_time(event.get("datetime")),
                url=event.get("web_url"),
            )
        ]


def _record(issue: dict[str, Any], event: dict[str, Any], service: str) -> LogRecord:
    return LogRecord(
        timestamp=parse_time(event.get("dateCreated") or issue["lastSeen"]),
        message=event.get("title") or issue["title"],
        severity=issue.get("level") or "error",
        service=service,
        trace_id=((event.get("contexts") or {}).get("trace") or {}).get("trace_id"),
        stack_trace=_stack(event),
        attributes={"issue": issue["shortId"], "count": issue.get("count"), "url": issue.get("permalink")},
    )


def _stack(event: dict[str, Any]) -> str | None:
    lines: list[str] = []
    for entry in event.get("entries") or []:
        if entry.get("type") != "exception":
            continue
        for error in entry["data"].get("values") or []:
            for frame in (error.get("stacktrace") or {}).get("frames") or []:
                origin = "app" if frame.get("inApp") else "library"
                lines.append(
                    f'  File "{frame.get("filename")}", line {frame.get("lineNo")}, '
                    f"in {frame.get('function')} [{origin}]"
                )
            lines.append(f"{error.get('type')}: {error.get('value')}")
    return "\n".join(lines) or None
