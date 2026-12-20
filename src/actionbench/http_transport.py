import http.client
import json
import math
import os
import re
import ssl
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit

from actionbench import __version__
from actionbench.loading import ValidationError, reject_constant, unique_object
from actionbench.responses import MAX_RESPONSE_BYTES, TransportFailure

MAX_REQUEST_BYTES = 1_000_000
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
ENV_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
QUOTA_ERROR_CODES = frozenset(
    {"insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached"}
)


def _validate_env_name(name: str, field: str) -> str:
    if not isinstance(name, str) or not ENV_NAME_PATTERN.fullmatch(name):
        raise ValidationError(f"{field} must be a valid environment variable name")
    return name


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        seconds = float(stripped)
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(stripped)
        except (TypeError, ValueError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        seconds = (retry_at - datetime.now(UTC)).total_seconds()
    if not math.isfinite(seconds) or seconds <= 0 or seconds > 3600:
        return None
    return seconds


def _is_quota_error(body: bytes) -> bool:
    if not body:
        return False
    try:
        parsed: object = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        return False
    if not isinstance(parsed, dict):
        return False
    error = parsed.get("error")
    if not isinstance(error, dict):
        return False
    code = error.get("code")
    kind = error.get("type")
    return (isinstance(code, str) and code in QUOTA_ERROR_CODES) or (
        isinstance(kind, str) and kind in QUOTA_ERROR_CODES
    )


def _read_bounded(
    response: http.client.HTTPResponse,
    limit: int,
    deadline: float,
    connection: http.client.HTTPConnection,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TransportFailure("timeout")
        if connection.sock is not None:
            connection.sock.settimeout(remaining)
        chunk = response.read(min(65_536, limit + 1 - total))
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise TransportFailure("response_size_limit")
        chunks.append(chunk)
    return b"".join(chunks)


@dataclass(frozen=True)
class HttpTransportConfig:
    base_url: str = "https://api.openai.com/v1"
    api_key_env: str = "OPENAI_API_KEY"
    organization_env: str | None = "OPENAI_ORG_ID"
    project_env: str | None = "OPENAI_PROJECT_ID"
    max_request_bytes: int = MAX_REQUEST_BYTES
    max_response_bytes: int = MAX_RESPONSE_BYTES
    allow_insecure_http: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.base_url, str) or not self.base_url.strip():
            raise ValidationError("base_url must be a non-empty URL")
        parts = urlsplit(self.base_url)
        if parts.scheme not in {"https", "http"}:
            raise ValidationError("base_url scheme must be https or http")
        if not parts.hostname:
            raise ValidationError("base_url must include a hostname")
        if parts.username is not None or parts.password is not None:
            raise ValidationError("base_url must not contain embedded credentials")
        if parts.query or parts.fragment:
            raise ValidationError("base_url must not contain query parameters or fragments")
        if (
            parts.scheme == "http"
            and parts.hostname not in LOOPBACK_HOSTS
            and not self.allow_insecure_http
        ):
            raise ValidationError("HTTPS is required for non-loopback provider endpoints")
        try:
            _ = parts.port
        except ValueError as exc:
            raise ValidationError("base_url contains an invalid port") from exc
        _validate_env_name(self.api_key_env, "api_key_env")
        if self.organization_env is not None:
            _validate_env_name(self.organization_env, "organization_env")
        if self.project_env is not None:
            _validate_env_name(self.project_env, "project_env")
        for name in ("max_request_bytes", "max_response_bytes"):
            value = getattr(self, name)
            if type(value) is not int or not 1024 <= value <= 10_000_000:
                raise ValidationError(f"{name} must be an integer from 1024 to 10000000")

    @property
    def endpoint(self) -> str:
        parts = urlsplit(self.base_url)
        host = parts.hostname or ""
        if ":" in host:
            host = f"[{host}]"
        netloc = f"{host}:{parts.port}" if parts.port is not None else host
        path = f"{parts.path.rstrip('/')}/responses"
        return f"{parts.scheme}://{netloc}{path}"


class HttpResponsesTransport:
    def __init__(
        self,
        config: HttpTransportConfig,
        *,
        environ: Mapping[str, str] | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ):
        self.config = config
        env = os.environ if environ is None else environ
        api_key = env.get(config.api_key_env, "").strip()
        if not api_key:
            raise ValidationError(
                f"missing required provider credential in environment variable {config.api_key_env}"
            )
        if any(char in api_key for char in ("\r", "\n")):
            raise ValidationError("provider credential contains invalid header characters")
        self._api_key = api_key
        org = env.get(config.organization_env, "").strip() if config.organization_env else ""
        proj = env.get(config.project_env, "").strip() if config.project_env else ""
        if any(char in org for char in ("\r", "\n")) or any(char in proj for char in ("\r", "\n")):
            raise ValidationError("provider header env var contains invalid characters")
        self._organization = org or None
        self._project = proj or None
        parts = urlsplit(config.base_url)
        self._scheme = parts.scheme
        self._host = parts.hostname or ""
        self._port = parts.port
        self._path = f"{parts.path.rstrip('/')}/responses"
        self._ssl_context = ssl_context if ssl_context is not None else ssl.create_default_context()

    def __repr__(self) -> str:
        return (
            f"HttpResponsesTransport(endpoint={self.config.endpoint!r}, "
            f"api_key_env={self.config.api_key_env!r})"
        )

    def describe(self) -> dict[str, object]:
        return {
            "mode": "http_responses",
            "endpoint": self.config.endpoint,
            "api_key_env": self.config.api_key_env,
            "organization_configured": self._organization is not None,
            "project_configured": self._project is not None,
            "max_request_bytes": self.config.max_request_bytes,
            "max_response_bytes": self.config.max_response_bytes,
        }

    def create(self, request: dict[str, object], *, timeout: float) -> object:
        if type(timeout) not in {int, float} or not math.isfinite(timeout) or timeout <= 0:
            raise TransportFailure("timeout")
        try:
            payload = json.dumps(
                request, separators=(",", ":"), ensure_ascii=True, allow_nan=False
            ).encode("utf-8")
        except (TypeError, ValueError, RecursionError) as exc:
            raise TransportFailure("rejected") from exc
        if len(payload) > self.config.max_request_bytes:
            raise TransportFailure("request_size_limit")

        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": f"ActionBench/{__version__}",
        }
        if self._organization is not None:
            headers["OpenAI-Organization"] = self._organization
        if self._project is not None:
            headers["OpenAI-Project"] = self._project

        connection: http.client.HTTPConnection
        if self._scheme == "https":
            connection = http.client.HTTPSConnection(
                self._host,
                self._port,
                timeout=float(timeout),
                context=self._ssl_context,
            )
        else:
            connection = http.client.HTTPConnection(
                self._host,
                self._port,
                timeout=float(timeout),
            )

        deadline = time.monotonic() + float(timeout)
        try:
            connection.request("POST", self._path, body=payload, headers=headers)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TransportFailure("timeout")
            if connection.sock is not None:
                connection.sock.settimeout(remaining)
            response = connection.getresponse()
            status = response.status
            retry_after = _parse_retry_after(response.getheader("Retry-After"))
            body = _read_bounded(response, self.config.max_response_bytes, deadline, connection)
        except TransportFailure:
            raise
        except TimeoutError as exc:
            raise TransportFailure("timeout") from exc
        except (http.client.HTTPException, OSError, ssl.SSLError) as exc:
            raise TransportFailure("interrupted") from exc
        finally:
            connection.close()

        if status == 200:
            try:
                return json.loads(
                    body, object_pairs_hook=unique_object, parse_constant=reject_constant
                )
            except (ValueError, UnicodeError, RecursionError) as exc:
                raise TransportFailure("invalid_response") from exc
        if status in {401, 403}:
            raise TransportFailure("unauthorized")
        if status == 429:
            if _is_quota_error(body):
                raise TransportFailure("quota_exceeded")
            raise TransportFailure("rate_limit", retry_after=retry_after)
        if status == 503:
            raise TransportFailure("unavailable", retry_after=retry_after)
        if 400 <= status < 500:
            raise TransportFailure("rejected")
        raise TransportFailure("interrupted")
