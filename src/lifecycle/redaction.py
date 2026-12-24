"""Remove secrets and hidden text from logs and diffs before a model or a PR sees them.

This lowers exposure; it is not a security boundary. The boundary is that agents which read
untrusted text hold no push, build or deploy credentials.
"""
import re
import unicodedata
from typing import Any

_RULES: list[tuple[str, re.Pattern[str]]] = [
    (
        "private_key",
        re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S),
    ),
    ("jwt", re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}")),
    ("aws_key", re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{30,}|github_pat_\w{40,})")),
    ("gitlab_token", re.compile(r"\bgl[a-z]{2,6}-[\w-]{20,}")),
    ("slack_token", re.compile(r"\bxox[a-z]-[\w-]{10,}")),
    ("api_key", re.compile(r"\bsk-[\w-]{20,}")),
    ("google_key", re.compile(r"\bAIza[\w-]{35}")),
    ("url_password", re.compile(r"(?<=://)[^\s/:@]*:[^\s/@]+(?=@)")),
    ("auth_header", re.compile(r"(?i)(?<=authorization)[\"']?\s*[:=]\s*[\"']?(?:bearer|basic|token)\s+[^\s\"',]+")),
    ("cookie", re.compile(r"(?i)\b(?:set-)?cookie[\"']?\s*:\s*[^\r\n]+")),
    ("email", re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")),
]
# Quoted or bare literals assigned to a secret-looking name. The name is kept for context.
_ASSIGNMENT = re.compile(
    r"(?i)(?P<name>[\w-]*(?:password|passwd|secret|api[_-]?key|access[_-]?key|token)[\"']?\s*[:=]\s*)"
    r"(?:\"(?P<dq>[^\"\r\n]{6,})\"|'(?P<sq>[^'\r\n]{6,})'|(?P<bare>[^\s\"',;(){}\[\]<>]{8,})(?![\w(.\[]))"
)
_SECRET_KINDS = {kind for kind, _ in _RULES} - {"email", "cookie"}


class Redactor:
    """Uses one token per distinct value, so repeated secrets can still be correlated."""

    def __init__(self) -> None:
        self._tokens: dict[str, str] = {}
        self._counts: dict[str, int] = {}

    def _token(self, kind: str, value: str) -> str:
        if value not in self._tokens:
            self._counts[kind] = self._counts.get(kind, 0) + 1
            self._tokens[value] = f"<REDACTED:{kind}:{self._counts[kind]}>"
        return self._tokens[value]

    def text(self, value: str) -> str:
        for kind, pattern in _RULES:
            value = pattern.sub(lambda m, k=kind: self._token(k, m.group(0)), value)

        def assignment(match: re.Match[str]) -> str:
            secret = match["dq"] or match["sq"] or match["bare"]
            if secret.startswith("<REDACTED:"):
                return match.group(0)
            return match["name"] + self._token("credential", secret)

        return strip_hidden(_ASSIGNMENT.sub(assignment, value))

    def data(self, value: Any) -> Any:
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {key: self.data(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.data(item) for item in value]
        return value


def strip_hidden(value: str) -> str:
    """Drop invisible and direction-changing characters used to hide instructions."""
    return "".join(c for c in value if c in "\n\r\t" or unicodedata.category(c) not in ("Cf", "Cc"))


def find_secrets(value: str) -> list[str]:
    """Kinds of well-known credentials in `value`. Used to block a diff before it is pushed."""
    return sorted(kind for kind, pattern in _RULES if kind in _SECRET_KINDS and pattern.search(value))
