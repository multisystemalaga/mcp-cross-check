"""Small OpenAI-compatible chat completions client for a single review."""

from __future__ import annotations

import http.client
import ipaddress
import json
import math
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


_MAX_RESPONSE_BYTES = 2 * 1024 * 1024
Transport = Callable[[Request, float], bytes]


class ReviewerError(Exception):
    """A message safe to report to the MCP caller."""


def _is_loopback(host: str) -> bool:
    if host.lower().rstrip(".") == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class ReviewerConfig:
    api_key: str = field(default="", repr=False)
    base_url: str = "https://api.openai.com/v1"
    model: str = "gpt-4.1"
    timeout: float = 45.0

    @classmethod
    def from_env(cls) -> ReviewerConfig:
        try:
            timeout = float(os.environ.get("CROSS_CHECK_TIMEOUT", cls.timeout))
        except ValueError:
            raise ValueError("CROSS_CHECK_TIMEOUT must be a positive finite number.") from None
        return cls(
            api_key=os.environ.get("CROSS_CHECK_API_KEY", ""),
            base_url=os.environ.get("CROSS_CHECK_BASE_URL", cls.base_url),
            model=os.environ.get("CROSS_CHECK_MODEL", cls.model),
            timeout=timeout,
        )

    def validate(self) -> None:
        if not self.api_key:
            raise ValueError("Set CROSS_CHECK_API_KEY to call a reviewer.")
        if not all("!" <= char <= "~" for char in self.api_key):
            raise ValueError("CROSS_CHECK_API_KEY must contain printable ASCII without spaces.")
        if not self.model.strip():
            raise ValueError("CROSS_CHECK_MODEL must be a nonempty model identifier.")
        if not math.isfinite(self.timeout) or self.timeout <= 0:
            raise ValueError("CROSS_CHECK_TIMEOUT must be a positive finite number.")

        invalid_url = (
            "CROSS_CHECK_BASE_URL must be an HTTP(S) API base URL "
            "without credentials, query, or fragment."
        )
        if (
            not self.base_url.isascii()
            or not self.base_url.isprintable()
            or any(char in self.base_url for char in (" ", "\\", "?", "#"))
        ):
            raise ValueError(invalid_url)
        try:
            url = urlsplit(self.base_url)
            host = url.hostname
            port = url.port
        except ValueError:
            raise ValueError(invalid_url) from None
        if not host or url.username is not None or port == 0 or url.scheme not in ("http", "https"):
            raise ValueError(invalid_url)
        if url.scheme == "http" and not _is_loopback(host):
            raise ValueError("CROSS_CHECK_BASE_URL requires HTTPS except on loopback addresses.")


class _NoRedirect(HTTPRedirectHandler):
    # A redirect could send the bearer token or review material to another host.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _send(request: Request, timeout: float) -> bytes:
    with build_opener(_NoRedirect()).open(request, timeout=timeout) as response:
        return response.read(_MAX_RESPONSE_BYTES + 1)


class CrossCheckClient:
    def __init__(
        self, config: ReviewerConfig | None = None, transport: Transport | None = None
    ):
        self._config = config
        self._transport = transport if transport is not None else _send

    def review(self, system: str, payload: dict) -> str:
        try:
            config = self._config if self._config is not None else ReviewerConfig.from_env()
            config.validate()
        except ValueError as exc:
            raise ReviewerError(str(exc)) from None

        body = {
            "model": config.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(payload)},
            ],
        }
        request = Request(
            config.base_url.rstrip("/") + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers={
                "Authorization": "Bearer " + config.api_key,
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            raw = self._transport(request, config.timeout)
        except HTTPError as exc:
            exc.close()
            raise ReviewerError(f"Reviewer endpoint returned HTTP {exc.code}.") from None
        except (URLError, OSError, http.client.HTTPException, OverflowError):
            raise ReviewerError(
                "Reviewer request failed. Check the endpoint, connection, and timeout."
            ) from None

        if len(raw) > _MAX_RESPONSE_BYTES:
            raise ReviewerError("Reviewer response exceeded the 2 MiB limit.")
        try:
            choice = json.loads(raw)["choices"][0]
            content = choice["message"]["content"]
            if not isinstance(content, str) or not content.strip():
                raise ValueError
        except (ValueError, KeyError, TypeError, IndexError, RecursionError):
            raise ReviewerError(
                "Reviewer returned an invalid chat completion or empty message."
            ) from None
        if choice.get("finish_reason") not in (None, "stop"):
            raise ReviewerError("Reviewer did not return a complete review.")
        return content.strip()
