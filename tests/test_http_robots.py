from __future__ import annotations

import httpx
import pytest

from news_topic_monitor.http import (
    HttpRequestError,
    RobotsDeniedError,
    RobotsUnavailableError,
    SafeHttpClient,
)
from news_topic_monitor.settings import ContactRequiredError, Settings, validate_contact


def settings(tmp_path, *, retries: int = 0) -> Settings:
    return Settings(
        root=tmp_path,
        contact="monitor@example.org",
        request_interval_seconds=0,
        max_retries=retries,
    )


def test_robots_allows_and_blocks_before_request(tmp_path) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        return httpx.Response(200, text="ok")

    with SafeHttpClient(
        settings(tmp_path), transport=httpx.MockTransport(handler), sleeper=lambda _: None
    ) as client:
        assert client.get("https://example.test/public").text == "ok"
        with pytest.raises(RobotsDeniedError):
            client.get("https://example.test/private/article")
    assert requested == ["/robots.txt", "/public"]


def test_robots_failure_stops_safely_without_target_request(tmp_path) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return httpx.Response(503, text="unavailable")

    with (
        SafeHttpClient(
            settings(tmp_path), transport=httpx.MockTransport(handler), sleeper=lambda _: None
        ) as client,
        pytest.raises(RobotsUnavailableError),
    ):
        client.get("https://example.test/article")
    assert requested == ["/robots.txt"]


def test_specific_user_agent_rule_is_applied(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(
                200,
                text="User-agent: KCILNewsMonitor\nDisallow: /\nUser-agent: *\nAllow: /\n",
            )
        raise AssertionError("blocked URL must not be requested")

    with (
        SafeHttpClient(
            settings(tmp_path), transport=httpx.MockTransport(handler), sleeper=lambda _: None
        ) as client,
        pytest.raises(RobotsDeniedError),
    ):
        client.get("https://example.test/article")


def test_non_retryable_http_status_is_not_retried(tmp_path) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(404, text="missing")

    with (
        SafeHttpClient(
            settings(tmp_path, retries=2),
            transport=httpx.MockTransport(handler),
            sleeper=lambda _: None,
        ) as client,
        pytest.raises(HttpRequestError, match="HTTP 404"),
    ):
        client.get("https://example.test/missing")
    assert requested == ["/robots.txt", "/missing"]


def test_json_api_error_reason_is_exposed_without_response_body(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(
            403,
            json={"error": {"errors": [{"reason": "quotaExceeded"}]}},
        )

    with (
        SafeHttpClient(
            settings(tmp_path), transport=httpx.MockTransport(handler), sleeper=lambda _: None
        ) as client,
        pytest.raises(HttpRequestError, match="quotaExceeded") as caught,
    ):
        client.get("https://youtube.googleapis.test/youtube/v3/search")
    assert caught.value.status_code == 403
    assert caught.value.api_error_reason == "quotaExceeded"
    assert "error" not in str(caught.value)


@pytest.mark.parametrize(
    "contact",
    ["bad", "a@example.org\r\nX-Test: bad", "ftp://example.org", "https://example.org/a b"],
)
def test_invalid_contact_is_rejected(contact: str) -> None:
    with pytest.raises(ContactRequiredError):
        validate_contact(contact)


def test_retry_after_is_honored_for_429(tmp_path) -> None:
    article_attempts = 0
    sleeps: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal article_attempts
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        article_attempts += 1
        if article_attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, text="ok")

    with SafeHttpClient(
        settings(tmp_path, retries=1),
        transport=httpx.MockTransport(handler),
        sleeper=sleeps.append,
    ) as client:
        assert client.get("https://example.test/article").text == "ok"
    assert article_attempts == 2
    assert 7.0 in sleeps


def test_redirect_target_robots_is_rechecked(tmp_path) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(f"{request.url.host}{request.url.path}")
        if request.url.path == "/robots.txt" and request.url.host == "example.test":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if request.url.path == "/robots.txt" and request.url.host == "other.test":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private\n")
        if request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "https://other.test/private"})
        raise AssertionError("blocked redirect target must not be requested")

    with (
        SafeHttpClient(
            settings(tmp_path), transport=httpx.MockTransport(handler), sleeper=lambda _: None
        ) as client,
        pytest.raises(RobotsDeniedError),
    ):
        client.get("https://example.test/start")
    assert requested == [
        "example.test/robots.txt",
        "example.test/start",
        "other.test/robots.txt",
    ]


def test_sensitive_request_header_skips_robots_and_cross_origin_redirect(tmp_path) -> None:
    observed: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        observed.append(
            (
                f"{request.url.host}{request.url.path}",
                request.headers.get("x-goog-api-key"),
            )
        )
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if request.url.host == "example.test" and request.url.path == "/start":
            return httpx.Response(302, headers={"Location": "https://other.test/result"})
        return httpx.Response(200, text="ok")

    with SafeHttpClient(
        settings(tmp_path), transport=httpx.MockTransport(handler), sleeper=lambda _: None
    ) as client:
        assert (
            client.get(
                "https://example.test/start",
                headers={"x-goog-api-key": "test-secret-key"},
            ).text
            == "ok"
        )
    assert observed == [
        ("example.test/robots.txt", None),
        ("example.test/start", "test-secret-key"),
        ("other.test/robots.txt", None),
        ("other.test/result", None),
    ]


@pytest.mark.parametrize("status", [404, 410])
def test_absent_robots_is_allow_all_only_for_an_opted_in_host(tmp_path, status) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(f"{request.url.host}{request.url.path}")
        if request.url.path == "/robots.txt":
            return httpx.Response(status, text="not found")
        return httpx.Response(200, text="ok")

    with SafeHttpClient(
        settings(tmp_path),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        robots_absent_allowed_hosts=frozenset({"opted.test"}),
    ) as client:
        assert client.get("https://opted.test/articles/1").text == "ok"
        decision = client.robots_decision("https://opted.test/articles/2")
        assert decision.allowed
        assert decision.status == "absent_allowed"
        with pytest.raises(RobotsUnavailableError):
            client.get("https://other.test/articles/1")
        assert client.robots_absent_origins == frozenset({"https://opted.test"})
    assert requested == [
        "opted.test/robots.txt",
        "opted.test/articles/1",
        "other.test/robots.txt",
    ]


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_opted_in_host_still_fails_closed_on_non_absent_robots_errors(tmp_path, status) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return httpx.Response(status, text="error")

    with (
        SafeHttpClient(
            settings(tmp_path),
            transport=httpx.MockTransport(handler),
            sleeper=lambda _: None,
            robots_absent_allowed_hosts=frozenset({"opted.test"}),
        ) as client,
        pytest.raises(RobotsUnavailableError),
    ):
        client.get("https://opted.test/articles/1")
    assert requested == ["/robots.txt"]
    assert client.robots_absent_origins == frozenset()


def test_opted_in_host_still_obeys_a_published_robots_file(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return httpx.Response(200, text="ok")

    with (
        SafeHttpClient(
            settings(tmp_path),
            transport=httpx.MockTransport(handler),
            sleeper=lambda _: None,
            robots_absent_allowed_hosts=frozenset({"opted.test"}),
        ) as client,
        pytest.raises(RobotsDeniedError),
    ):
        client.get("https://opted.test/articles/1")


def test_rate_limiter_waits_per_host_without_blocking_other_hosts() -> None:
    import threading

    from news_topic_monitor.http import DomainRateLimiter

    # Both hosts must be sleeping at the same moment for the barrier to open; a limiter that
    # sleeps while holding one global lock would time the barrier out.
    barrier = threading.Barrier(2, timeout=5)
    limiter = DomainRateLimiter(30.0, sleeper=lambda _seconds: barrier.wait())
    errors: list[BaseException] = []

    def hit(host: str) -> None:
        try:
            limiter.wait(host)
            limiter.wait(host)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=hit, args=(host,)) for host in ("a.test", "b.test")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []


def test_rate_limiter_slot_keeps_one_request_in_flight_per_host() -> None:
    import threading
    import time

    from news_topic_monitor.http import DomainRateLimiter

    limiter = DomainRateLimiter(0.0)
    in_flight = 0
    peak = 0
    guard = threading.Lock()

    def request() -> None:
        nonlocal in_flight, peak
        with limiter.slot("same.test"):
            with guard:
                in_flight += 1
                peak = max(peak, in_flight)
            time.sleep(0.02)
            with guard:
                in_flight -= 1

    threads = [threading.Thread(target=request) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert peak == 1


def test_robots_failure_records_server_headers_without_body(tmp_path) -> None:
    # 2026-11-03·04 더인디고 robots.txt HTTP 415: 상태 코드만으로는 원인을 알 수 없었다.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            415,
            text="<html>secret body</html>",
            headers={
                "Server": "nginx\r\nInjected: x",
                "Content-Type": "text/html; charset=UTF-8",
                "CF-Ray": "8abc-ICN",
                "Set-Cookie": "session=secret",
            },
        )

    with (
        SafeHttpClient(
            settings(tmp_path), transport=httpx.MockTransport(handler), sleeper=lambda _: None
        ) as client,
        pytest.raises(RobotsUnavailableError) as raised,
    ):
        client.get("https://example.test/article")
    message = str(raised.value)
    assert "HTTP 415" in message
    assert "server=nginx" in message and "content-type=text/html" in message
    assert "cf-ray=present" in message and "8abc" not in message
    assert "secret" not in message and "\r" not in message and "\n" not in message


def test_non_robots_failure_has_no_header_diagnostics(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(415, headers={"Server": "nginx"})

    with (
        SafeHttpClient(
            settings(tmp_path), transport=httpx.MockTransport(handler), sleeper=lambda _: None
        ) as client,
        pytest.raises(HttpRequestError) as raised,
    ):
        client.get("https://example.test/article")
    assert "server=" not in str(raised.value)


# 2026-11-21 승인(A안): robots.txt를 받지 못했을 때 6시간 이내 정상 사본으로 판단한다.
def _copy_store(tmp_path, *, hours_ago: float, text: str = "User-agent: *\nDisallow: /private\n"):
    from datetime import UTC, datetime, timedelta

    from news_topic_monitor.robots_copies import RobotsCopyStore

    store = RobotsCopyStore(tmp_path / "data" / "state" / "robots_copies.json")
    store.record(
        "https://example.test",
        "https://example.test/robots.txt",
        text,
        fetched_at=datetime.now(UTC) - timedelta(hours=hours_ago),
    )
    return store


def _timeout_robots(requested: list[str]):
    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        if request.url.path == "/robots.txt":
            raise httpx.ConnectTimeout("timed out", request=request)
        return httpx.Response(200, text="ok")

    return handler


def test_unreachable_robots_is_judged_from_a_recent_copy(tmp_path) -> None:
    requested: list[str] = []
    store = _copy_store(tmp_path, hours_ago=3)
    with SafeHttpClient(
        settings(tmp_path),
        transport=httpx.MockTransport(_timeout_robots(requested)),
        sleeper=lambda _: None,
        robots_copies=store,
    ) as client:
        assert client.get("https://example.test/public").text == "ok"
        with pytest.raises(RobotsDeniedError):
            client.get("https://example.test/private/article")
        assert set(client.robots_copy_origins) == {"https://example.test"}
    assert requested == ["/robots.txt", "/public"]


def test_server_error_robots_also_uses_a_recent_copy(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, text="ok")

    with SafeHttpClient(
        settings(tmp_path),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        robots_copies=_copy_store(tmp_path, hours_ago=1),
    ) as client:
        assert client.get("https://example.test/public").text == "ok"


def test_expired_copy_still_fails_closed(tmp_path) -> None:
    requested: list[str] = []
    with (
        SafeHttpClient(
            settings(tmp_path),
            transport=httpx.MockTransport(_timeout_robots(requested)),
            sleeper=lambda _: None,
            robots_copies=_copy_store(tmp_path, hours_ago=6.5),
        ) as client,
        pytest.raises(RobotsUnavailableError),
    ):
        client.get("https://example.test/public")
    assert requested == ["/robots.txt"]


@pytest.mark.parametrize("status", [403, 429])
def test_refusals_never_fall_back_to_a_copy(tmp_path, status) -> None:
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(request.url.path)
        return httpx.Response(status, text="no")

    with (
        SafeHttpClient(
            settings(tmp_path),
            transport=httpx.MockTransport(handler),
            sleeper=lambda _: None,
            robots_copies=_copy_store(tmp_path, hours_ago=1),
        ) as client,
        pytest.raises(RobotsUnavailableError),
    ):
        client.get("https://example.test/public")
    assert requested == ["/robots.txt"]


def test_fresh_robots_is_kept_as_a_copy_without_rewriting_every_run(tmp_path) -> None:
    from news_topic_monitor.robots_copies import RobotsCopyStore

    path = tmp_path / "data" / "state" / "robots_copies.json"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, text="ok")

    for _ in range(2):
        with SafeHttpClient(
            settings(tmp_path),
            transport=httpx.MockTransport(handler),
            sleeper=lambda _: None,
            robots_copies=RobotsCopyStore(path),
        ) as client:
            client.get("https://example.test/public")
        if _ == 0:
            first = path.read_text(encoding="utf-8")
    assert path.read_text(encoding="utf-8") == first
    saved = RobotsCopyStore(path).get("https://example.test")
    assert saved is not None and saved.text == "User-agent: *\nAllow: /\n"
    assert "ok" not in first


def test_final_state_client_never_judges_from_a_copy(tmp_path) -> None:
    from news_topic_monitor.cli import _RecordOnlyRobotsCopies

    requested: list[str] = []
    with (
        SafeHttpClient(
            settings(tmp_path),
            transport=httpx.MockTransport(_timeout_robots(requested)),
            sleeper=lambda _: None,
            robots_copies=_RecordOnlyRobotsCopies(_copy_store(tmp_path, hours_ago=1)),
        ) as client,
        pytest.raises(RobotsUnavailableError),
    ):
        client.get("https://example.test/public")


def test_extra_status_opt_in_reads_415_robots_as_absent_for_that_host_only(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(415, text="unsupported")
        return httpx.Response(200, text="ok")

    with SafeHttpClient(
        settings(tmp_path),
        transport=httpx.MockTransport(handler),
        sleeper=lambda _: None,
        robots_absent_extra_statuses={"opted.test": frozenset({415})},
    ) as client:
        assert client.get("https://opted.test/articles/1").text == "ok"
        assert client.robots_decision("https://opted.test/articles/2").status == "absent_allowed"
        assert client.robots_absent_origins == frozenset({"https://opted.test"})
        with pytest.raises(RobotsUnavailableError):
            client.get("https://other.test/articles/1")


@pytest.mark.parametrize("status", [403, 404, 429, 500])
def test_extra_status_opt_in_does_not_widen_to_other_statuses(tmp_path, status) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="error")

    with (
        SafeHttpClient(
            settings(tmp_path),
            transport=httpx.MockTransport(handler),
            sleeper=lambda _: None,
            robots_absent_extra_statuses={"opted.test": frozenset({415})},
        ) as client,
        pytest.raises(RobotsUnavailableError),
    ):
        client.get("https://opted.test/articles/1")


def test_extra_status_opt_in_still_obeys_a_published_robots_file(tmp_path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return httpx.Response(200, text="ok")

    with (
        SafeHttpClient(
            settings(tmp_path),
            transport=httpx.MockTransport(handler),
            sleeper=lambda _: None,
            robots_absent_extra_statuses={"opted.test": frozenset({415})},
        ) as client,
        pytest.raises(RobotsDeniedError),
    ):
        client.get("https://opted.test/articles/1")
