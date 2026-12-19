from __future__ import annotations

import logging
import re
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from threading import Lock, RLock
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from .robots_copies import RobotsCopyStore
from .settings import Settings

LOGGER = logging.getLogger(__name__)
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
# Only these final answers mean "this origin publishes no robots.txt". They are read as
# allow-all solely for hosts a source registry entry opted in (robots_absent_policy).
ROBOTS_ABSENT_STATUS = frozenset({404, 410})
# robots.txt 확인 실패 진단용으로만 남기는 응답 헤더(값은 짧은 안전 문자열로 줄인다).
ROBOTS_DIAGNOSTIC_VALUE_HEADERS = ("Server", "Content-Type", "Via", "X-Cache", "CF-Cache-Status")
# 값 없이 존재 여부만 남기는 CDN·WAF 식별 헤더.
ROBOTS_DIAGNOSTIC_PRESENCE_HEADERS = (
    "CF-Ray",
    "X-Sucuri-ID",
    "X-Amz-Cf-Id",
    "X-Akamai-Transformed",
)
_UNSAFE_DIAGNOSTIC_CHARS = re.compile(r"[^A-Za-z0-9 ._/=+-]")


class RobotsUnavailableError(RuntimeError):
    pass


class RobotsDeniedError(PermissionError):
    pass


class HttpRequestError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        api_error_reason: str | None = None,
    ) -> None:
        self.status_code = status_code
        self.api_error_reason = api_error_reason
        suffix = f" ({api_error_reason})" if api_error_reason else ""
        super().__init__(message + suffix)


@dataclass(frozen=True)
class RobotsDecision:
    allowed: bool
    status: str
    robots_url: str
    detail: str | None = None


@dataclass
class CachedRobots:
    parser: RobotFileParser | None
    fetched_at: datetime
    error: str | None
    robots_url: str
    absent: bool = False
    # 새로 받지 못해(unreachable) 최근 정상 사본으로 판단한 경우 그 사본을 받은 시각.
    copy_fetched_at: datetime | None = None


class DomainRateLimiter:
    """Per-host spacing and concurrency of one.

    Each host has its own lock, held while a request is in flight (see ``slot``), so
    sources collected in parallel never overlap on a host and one host's wait never
    delays another host.
    """

    def __init__(self, interval_seconds: float, clock=time.monotonic, sleeper=time.sleep) -> None:
        self.interval_seconds = interval_seconds
        self.clock = clock
        self.sleeper = sleeper
        self._last_request: dict[str, float] = {}
        self._host_locks: dict[str, RLock] = {}
        self._guard = Lock()

    def _host_lock(self, host: str) -> RLock:
        with self._guard:
            lock = self._host_locks.get(host)
            if lock is None:
                lock = self._host_locks[host] = RLock()
            return lock

    def wait(self, host: str) -> None:
        with self._host_lock(host):
            now = self.clock()
            previous = self._last_request.get(host)
            if previous is not None:
                delay = self.interval_seconds - (now - previous)
                if delay > 0:
                    self.sleeper(delay)
                    now = self.clock()
            self._last_request[host] = now

    @contextmanager
    def slot(self, host: str) -> Iterator[None]:
        """Wait out the host's spacing, then keep other threads off the host until done."""

        with self._host_lock(host):
            self.wait(host)
            yield


class SafeHttpClient:
    """HTTP client that checks robots.txt before every non-robots request.

    Robots retrieval failures are cached as failures for this run and all requests to
    that origin fail closed. The single exception is a 404/410 robots.txt on a host in
    ``robots_absent_allowed_hosts``: that origin publishes no robots.txt, so it is read
    as allow-all and reported through ``robots_absent_origins``. The per-domain concurrency
    limit is one even when sources are collected in parallel threads: DomainRateLimiter
    keeps a request in flight per host exclusive and enforces spacing between requests.

    With ``robots_copies``, every HTTP 200 robots.txt is also kept as that origin's latest
    copy, and a robots.txt that is unreachable (timeout, connection error, 5xx; RFC 9309
    §2.3.1.4) is judged from a copy no older than ``ROBOTS_COPY_MAX_AGE`` instead of
    failing closed. 403, 429, unparsable answers and a missing or expired copy still fail
    closed, and origins judged from a copy are reported through ``robots_copy_origins``.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        sleeper=time.sleep,
        robots_absent_allowed_hosts: frozenset[str] = frozenset(),
        robots_absent_extra_statuses: dict[str, frozenset[int]] | None = None,
        robots_copies: RobotsCopyStore | None = None,
    ) -> None:
        self.settings = settings
        self.robots_copies = robots_copies
        self.robots_absent_allowed_hosts = frozenset(
            host.lower() for host in robots_absent_allowed_hosts
        )
        self.robots_absent_extra_statuses = {
            host.lower(): frozenset(statuses)
            for host, statuses in (robots_absent_extra_statuses or {}).items()
        }
        timeout = httpx.Timeout(
            connect=settings.connect_timeout_seconds,
            read=settings.read_timeout_seconds,
            write=settings.read_timeout_seconds,
            pool=settings.connect_timeout_seconds,
        )
        self.client = httpx.Client(
            headers={
                "User-Agent": settings.user_agent,
                "Accept": (
                    "application/rss+xml, application/xml, text/xml, text/html;q=0.9, */*;q=0.2"
                ),
            },
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        )
        self.sleeper = sleeper
        self.limiter = DomainRateLimiter(settings.request_interval_seconds, sleeper=sleeper)
        self._robots: dict[str, CachedRobots] = {}
        self._robots_guard = Lock()
        self._robots_origin_locks: dict[str, Lock] = {}

    def __enter__(self) -> SafeHttpClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        self.client.close()

    @property
    def robots_absent_origins(self) -> frozenset[str]:
        """Origins read as allow-all this run because robots.txt was 404/410."""

        with self._robots_guard:
            snapshot = list(self._robots.items())
        return frozenset(origin for origin, cached in snapshot if cached.absent)

    @property
    def robots_copy_origins(self) -> dict[str, datetime]:
        """Origins judged this run from a recent copy, with the copy's fetch time."""

        with self._robots_guard:
            snapshot = list(self._robots.items())
        return {
            origin: cached.copy_fetched_at
            for origin, cached in snapshot
            if cached.copy_fetched_at is not None
        }

    def robots_decision(self, url: str) -> RobotsDecision:
        origin, robots_url = self._origin_and_robots(url)
        cached = self._robots.get(origin)
        if cached is None:
            # One fetch per origin even when several threads ask at once.
            with self._robots_guard:
                origin_lock = self._robots_origin_locks.setdefault(origin, Lock())
            with origin_lock:
                cached = self._robots.get(origin)
                if cached is None:
                    cached = self._fetch_robots(origin, robots_url)
                    with self._robots_guard:
                        self._robots[origin] = cached
        if cached.parser is None:
            return RobotsDecision(
                allowed=False,
                status="unavailable",
                robots_url=cached.robots_url,
                detail=cached.error,
            )
        if cached.absent:
            return RobotsDecision(
                allowed=True,
                status="absent_allowed",
                robots_url=cached.robots_url,
                detail=cached.error,
            )
        allowed = cached.parser.can_fetch(self.settings.user_agent, url)
        return RobotsDecision(
            allowed=allowed,
            status="allowed" if allowed else "blocked",
            robots_url=cached.robots_url,
        )

    def get(
        self,
        url: str,
        *,
        purpose: str = "metadata",
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        current = url
        request_origin, _ = self._origin_and_robots(url)
        for _ in range(6):
            decision = self.robots_decision(current)
            if decision.status == "unavailable":
                raise RobotsUnavailableError(
                    f"robots.txt unavailable for {urlsplit(current).netloc}: {decision.detail}"
                )
            if not decision.allowed:
                raise RobotsDeniedError(f"robots.txt blocks {purpose} URL: {current}")
            current_origin, _ = self._origin_and_robots(current)
            request_headers = headers if current_origin == request_origin else None
            response = self._request_with_retries(current, headers=request_headers)
            if not response.is_redirect:
                return response
            location = response.headers.get("Location")
            if not location:
                raise HttpRequestError(f"redirect has no Location header: {current}")
            current = str(response.url.join(location))
        raise HttpRequestError(f"too many redirects: {url}")

    def _fetch_robots(self, origin: str, robots_url: str) -> CachedRobots:
        try:
            current = robots_url
            response: httpx.Response | None = None
            for _ in range(6):
                response = self._request_with_retries(current)
                if not response.is_redirect:
                    break
                location = response.headers.get("Location")
                if not location:
                    raise HttpRequestError(f"robots redirect has no Location header: {current}")
                redirected = str(response.url.join(location))
                redirected_origin, _ = self._origin_and_robots(redirected)
                if redirected_origin != origin:
                    raise HttpRequestError("cross-origin robots.txt redirect rejected")
                current = redirected
            if response is None or response.is_redirect:
                raise HttpRequestError("too many robots.txt redirects")
            if response.status_code != 200:
                raise HttpRequestError(f"robots.txt returned HTTP {response.status_code}")
            parser = RobotFileParser()
            parser.set_url(robots_url)
            parser.parse(response.text.splitlines())
            if self.robots_copies is not None:
                try:
                    self.robots_copies.record(origin, str(response.url), response.text)
                except OSError as exc:  # a copy is a fallback aid; never block collection
                    LOGGER.warning("robots.txt copy for %s not saved: %s", origin, exc)
            return CachedRobots(
                parser=parser,
                fetched_at=datetime.now(UTC),
                error=None,
                robots_url=str(response.url),
            )
        except HttpRequestError as exc:
            host = urlsplit(origin).hostname
            if (
                exc.status_code in ROBOTS_ABSENT_STATUS and host in self.robots_absent_allowed_hosts
            ) or (
                exc.status_code is not None
                and exc.status_code in self.robots_absent_extra_statuses.get(host or "", ())
            ):
                LOGGER.info(
                    "robots.txt absent (HTTP %s) for opted-in origin %s; no rules apply",
                    exc.status_code,
                    origin,
                )
                parser = RobotFileParser()
                parser.set_url(robots_url)
                parser.parse([])
                return CachedRobots(
                    parser=parser,
                    fetched_at=datetime.now(UTC),
                    error=f"robots.txt returned HTTP {exc.status_code}",
                    robots_url=robots_url,
                    absent=True,
                )
            if _robots_unreachable(exc) and (copy := self._usable_copy(origin)):
                return copy
            LOGGER.warning("robots.txt unavailable for %s: %s", origin, exc)
            return CachedRobots(
                parser=None,
                fetched_at=datetime.now(UTC),
                error=str(exc),
                robots_url=robots_url,
            )
        except httpx.HTTPError as exc:
            if isinstance(exc, httpx.TransportError) and (copy := self._usable_copy(origin)):
                return copy
            LOGGER.warning("robots.txt unavailable for %s: %s", origin, exc)
            return CachedRobots(
                parser=None,
                fetched_at=datetime.now(UTC),
                error=str(exc),
                robots_url=robots_url,
            )

    def _usable_copy(self, origin: str) -> CachedRobots | None:
        if self.robots_copies is None:
            return None
        copy = self.robots_copies.usable(origin)
        if copy is None:
            return None
        LOGGER.warning(
            "robots.txt unreachable for %s; judging from the copy fetched at %s",
            origin,
            copy.fetched_at.isoformat(),
        )
        parser = RobotFileParser()
        parser.set_url(copy.robots_url)
        parser.parse(copy.text.splitlines())
        return CachedRobots(
            parser=parser,
            fetched_at=datetime.now(UTC),
            error="robots.txt unreachable; judged from a recent copy",
            robots_url=copy.robots_url,
            copy_fetched_at=copy.fetched_at,
        )

    def _request_with_retries(
        self, url: str, *, headers: Mapping[str, str] | None = None
    ) -> httpx.Response:
        host = urlsplit(url).netloc.lower()
        last_error: Exception | None = None
        for attempt in range(self.settings.max_retries + 1):
            try:
                with self.limiter.slot(host):
                    response = self.client.get(url, headers=headers)
            except httpx.TransportError as exc:
                last_error = exc
                if attempt >= self.settings.max_retries:
                    break
                self.sleeper(min(2**attempt, 8))
                continue
            if response.is_redirect:
                return response
            if response.status_code in RETRYABLE_STATUS:
                last_error = httpx.HTTPStatusError(
                    f"retryable HTTP {response.status_code}",
                    request=response.request,
                    response=response,
                )
                if attempt < self.settings.max_retries:
                    self.sleeper(self._retry_delay(response, attempt))
                    continue
            try:
                response.raise_for_status()
            except httpx.HTTPStatusError as exc:
                raise HttpRequestError(
                    f"GET failed: {url}: HTTP {response.status_code}"
                    f"{self._robots_failure_diagnostics(response)}",
                    status_code=response.status_code,
                    api_error_reason=self._json_api_error_reason(response),
                ) from exc
            return response
        diagnostics = ""
        if isinstance(last_error, httpx.HTTPStatusError):
            diagnostics = self._robots_failure_diagnostics(last_error.response)
        raise HttpRequestError(
            f"GET failed after retries: {url}: {last_error}{diagnostics}"
        ) from last_error

    @staticmethod
    def _robots_failure_diagnostics(response: httpx.Response) -> str:
        """Server-identifying headers of a failed robots.txt response, for diagnosis only.

        Only an allowlist of header names is read and each value is reduced to a short
        safe token string; the response body, cookies and other headers are never kept.
        Adopted after the 2026-11-03/04 theindigo.co.kr robots.txt HTTP 415 failures,
        whose cause the bare status code could not show.
        """

        if urlsplit(str(response.request.url)).path != "/robots.txt":
            return ""
        parts: list[str] = []
        for name in ROBOTS_DIAGNOSTIC_VALUE_HEADERS:
            value = response.headers.get(name)
            if value:
                safe = _UNSAFE_DIAGNOSTIC_CHARS.sub("_", value.strip())[:40]
                parts.append(f"{name.lower()}={safe}")
        for name in ROBOTS_DIAGNOSTIC_PRESENCE_HEADERS:
            if name in response.headers:
                parts.append(f"{name.lower()}=present")
        return f" [{'; '.join(parts)}]" if parts else " [no server headers]"

    @staticmethod
    def _json_api_error_reason(response: httpx.Response) -> str | None:
        """Extract a short machine error reason without logging response HTML."""

        if "json" not in response.headers.get("Content-Type", "").lower():
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        if not isinstance(payload, dict):
            return None
        error = payload.get("error")
        if not isinstance(error, dict):
            return None
        errors = error.get("errors")
        if isinstance(errors, list):
            for item in errors:
                if isinstance(item, dict) and isinstance(item.get("reason"), str):
                    return item["reason"][:80]
        status = error.get("status")
        return status[:80] if isinstance(status, str) else None

    @staticmethod
    def _retry_delay(response: httpx.Response, attempt: int) -> float:
        retry_after = response.headers.get("Retry-After", "").strip()
        if retry_after:
            try:
                return min(max(float(retry_after), 0.0), 120.0)
            except ValueError:
                try:
                    target = parsedate_to_datetime(retry_after).astimezone(UTC)
                    return min(max((target - datetime.now(UTC)).total_seconds(), 0.0), 120.0)
                except (TypeError, ValueError):
                    pass
        return min(2**attempt, 8)

    @staticmethod
    def _origin_and_robots(url: str) -> tuple[str, str]:
        parts = urlsplit(url)
        if parts.scheme not in {"http", "https"} or not parts.netloc:
            raise ValueError(f"invalid URL: {url}")
        origin = f"{parts.scheme.lower()}://{parts.netloc.lower()}"
        return origin, f"{origin}/robots.txt"


def _robots_unreachable(exc: HttpRequestError) -> bool:
    """RFC 9309 §2.3.1.4 "unreachable": a network error or a 5xx, never 403/429 or a redirect."""

    status = exc.status_code
    cause = exc.__cause__
    if isinstance(cause, httpx.HTTPStatusError):
        status = cause.response.status_code
    if status is not None:
        return 500 <= status <= 599
    return isinstance(cause, httpx.TransportError)
