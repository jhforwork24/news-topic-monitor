from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter, sleep

import httpx

from .adapters import ALL_ADAPTERS
from .adapters.base import SourceAdapter
from .adapters.hani import HaniAdapter
from .assurance import (
    PublishGateDecision,
    ReportingItem,
    build_evidence_manifest,
    evaluate_census,
    evaluate_publish_gate,
    write_assurance_outputs,
)
from .briefing import BriefingDocument, build_briefing, build_editorial_briefing, write_briefing
from .briefing_validation import BriefingValidationError, validate_briefing
from .chat_bridge import (
    ChatEditorialQueueManifest,
    bounded_queue_candidate,
    editorial_queue_id,
    validate_chat_editorial_bridge,
)
from .classifier import RuleClassifier
from .constants import project_root
from .coverage import build_report as build_coverage_report
from .coverage import merge_into_health as merge_coverage_health
from .coverage import run_check as run_coverage_check
from .editorial import (
    EditorialApiError,
    EditorialConfigurationError,
    EditorialEvidenceStore,
    EditorialRun,
    EditorialValidationError,
    OpenAIEditorialClient,
    OpenAIEditorialSettings,
    editorial_queue_priority,
    select_chat_editorial_candidates,
    write_editorial_failure,
    write_editorial_health,
)
from .final_state import revalidate_final_state
from .gap_detection import (
    NaverApiError,
    NaverConfigurationError,
    NaverSearchClient,
    NaverSearchSettings,
    known_title_keys,
    run_gap_detection,
    run_reverse_search,
)
from .http import SafeHttpClient
from .models import (
    ArticleDiscovery,
    ArticleRecord,
    Classification,
    EditorialCandidate,
    EditorialPlan,
    RunHealth,
    SourceHealth,
)
from .notion_publish import (
    QUEUE_BODY_LIMIT_PER_SOURCE_CEILING,
    QUEUE_MAX_CANDIDATES_CEILING,
    EditorialQueueAlreadyBuiltError,
    EditorialQueueSettings,
    EditorialQueueValidationError,
    NotionApiError,
    NotionConfigurationError,
    NotionPublisher,
    NotionPublishSettings,
    write_editorial_queue_health,
    write_notion_health,
)
from .pipeline import Collector
from .policy import (
    BriefingPolicy,
    PolicyConfigurationError,
    load_briefing_policy,
    load_source_registry,
    validate_policy_contract,
)
from .prescreen import PRESCREEN_MODE_OFF, prescreen_mode, shadow_record, write_shadow_record
from .previous_briefing import load_previous_briefing
from .publication_calendar import load_skipped_publication_dates
from .reporting import generate_report
from .robots_copies import RobotsCopyStore
from .selection_review import build_selection_review
from .settings import ContactRequiredError, Settings
from .sources import SOURCE_LABELS
from .storage import JsonlStorage
from .utils import KST, kst_display, parse_datetime, short_error

LOGGER = logging.getLogger(__name__)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="robots.txt-compliant news topic monitor")
    parser.add_argument(
        "--root",
        type=Path,
        default=None,
        help="project root (default: current repository root)",
    )
    parser.add_argument("--log-level", default="INFO")
    subparsers = parser.add_subparsers(dest="command", required=True)

    collect = subparsers.add_parser("collect", help="collect a recent time window")
    collect.add_argument("--since-hours", type=float, default=6.0)
    collect.add_argument("--start", help="inclusive ISO-8601 start")
    collect.add_argument("--end", help="exclusive ISO-8601 end")
    collect.add_argument(
        "--sources", nargs="*", choices=[adapter.source for adapter in ALL_ADAPTERS]
    )

    backfill = subparsers.add_parser("backfill", help="recheck the recent 48 hours")
    backfill.add_argument("--hours", type=float, default=48.0)
    backfill.add_argument("--end", help="exclusive ISO-8601 end")
    backfill.add_argument(
        "--sources", nargs="*", choices=[adapter.source for adapter in ALL_ADAPTERS]
    )

    coverage = subparsers.add_parser(
        "coverage-check",
        help="compare stored articles with each source's own article lists (no model, no bodies)",
    )
    coverage.add_argument(
        "--scope",
        choices=["chosun", "all"],
        default="chosun",
        help="chosun: 조선일보만(매일), all: 전 매체(주 1회)",
    )
    coverage.add_argument(
        "--hours",
        type=float,
        default=None,
        help="check window (default 48 for chosun, 168 for all)",
    )
    coverage.add_argument("--no-write", action="store_true", help="print only; keep health as is")

    report = subparsers.add_parser("report", help="generate a KST daily report")
    report.add_argument("--date", help="KST report end date YYYY-MM-DD; default today")
    report.add_argument("--start", help="inclusive ISO-8601 override")
    report.add_argument("--end", help="exclusive ISO-8601 override")

    briefing = subparsers.add_parser(
        "briefing", help="generate the briefing (section IV is conditional)"
    )
    _add_report_window_arguments(briefing)

    publish = subparsers.add_parser(
        "publish-notion", help="publish a same-date-idempotent briefing to Notion"
    )
    _add_report_window_arguments(publish)
    publish.add_argument(
        "--dry-run", action="store_true", help="render the briefing without calling Notion"
    )

    editorial = subparsers.add_parser(
        "editorial-publish",
        help="collect broad evidence, ask GPT to edit, validate, and publish to Notion",
    )
    _add_report_window_arguments(editorial)
    editorial.add_argument(
        "--collect-hours",
        type=float,
        default=48.0,
        help="overlapping evidence collection window before the report boundary",
    )
    editorial.add_argument(
        "--sources", nargs="*", choices=[adapter.source for adapter in ALL_ADAPTERS]
    )
    editorial.add_argument(
        "--dry-run", action="store_true", help="run GPT editing without calling Notion"
    )

    queue = subparsers.add_parser(
        "editorial-queue",
        help="collect verified evidence and export a temporary queue for Claude",
    )
    _add_report_window_arguments(queue)
    queue.add_argument(
        "--collect-hours",
        type=float,
        default=48.0,
        help="overlapping evidence collection window before the report boundary",
    )
    queue.add_argument("--sources", nargs="*", choices=[adapter.source for adapter in ALL_ADAPTERS])
    queue.add_argument(
        "--dry-run", action="store_true", help="validate the queue without calling Notion"
    )
    queue.add_argument(
        "--force",
        action="store_true",
        help="rebuild today's queue even if one exists (mints a new queue_id)",
    )

    finalize = subparsers.add_parser(
        "editorial-finalize",
        help="validate connected Claude draft/audit, recrawl, gate, and publish",
    )
    _add_report_window_arguments(finalize)
    finalize.add_argument(
        "--dry-run", action="store_true", help="run final validation without calling Notion"
    )
    finalize.add_argument(
        "--allow-stale-revalidation",
        action="store_true",
        help=(
            f"manual exception: bypass the {FINAL_STATE_STALE_REVALIDATION_HOURS}-hour "
            "report-boundary revalidation deadline instead of failing closed"
        ),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    root = (args.root or project_root()).resolve()
    if args.command == "report":
        return _report(args, root)
    if args.command in {"briefing", "publish-notion"}:
        return _briefing(args, root)
    try:
        settings = Settings.from_env(root)
    except ContactRequiredError as exc:
        LOGGER.error("%s; no network request was made", exc)
        return 2
    if args.command == "coverage-check":
        return _coverage_check(args, settings)
    if args.command == "editorial-publish":
        return _editorial_publish(args, settings)
    if args.command == "editorial-queue":
        return _editorial_queue(args, settings)
    if args.command == "editorial-finalize":
        return _editorial_finalize(args, settings)
    return _collect(args, settings)


# 일반 수집(collect·backfill)이 이미 저장된 기사를 다시 볼 때 last_seen_at을 갱신하는 최소
# 간격. 매 수집마다 목록에 남은 모든 기사의 last_seen_at만 바뀌어 data 커밋이 파일 전체
# 재작성으로 커졌다. 대기열·finalize는 증거(last_checked_at)를 만들므로 매번 갱신한다.
LAST_SEEN_REFRESH_HOURS = 24
# 예약 수집이 건너뛴 슬롯만큼 수집 창을 거슬러 이어 붙일 수 있는 최대 시간. 2026-10-17~26 실측에서
# 실행 간격이 최대 8.6시간까지 벌어졌다(창은 6시간). 출처가 오래 실패했더라도 한 번에 이 시간을
# 넘겨 거슬러 올라가지 않는다.
COLLECT_CONTINUITY_MAX_HOURS = 48.0


def _collection_storage(root: Path) -> JsonlStorage:
    return JsonlStorage(root, last_seen_refresh_interval=timedelta(hours=LAST_SEEN_REFRESH_HOURS))


def _collect(args: argparse.Namespace, settings: Settings) -> int:
    end = parse_datetime(args.end) if args.end else datetime.now(UTC)
    assert end is not None
    if args.command == "collect" and args.start:
        start = parse_datetime(args.start)
    else:
        hours = args.since_hours if args.command == "collect" else args.hours
        start = end - timedelta(hours=hours)
    assert start is not None
    if start >= end:
        raise SystemExit("start must be earlier than end")
    storage = _collection_storage(settings.root)
    adapters = _build_adapters(settings, storage, set(args.sources or []))
    classifier = RuleClassifier(settings.root / "config" / "topics.yml")
    with _http_client(settings) as http:
        health = Collector(
            http=http,
            storage=storage,
            classifier=classifier,
            adapters=adapters,
            max_discovery_children=settings.max_discovery_children,
            max_workers=settings.collect_workers,
            continuity_max_hours=(
                COLLECT_CONTINUITY_MAX_HOURS
                if args.command == "collect" and not args.start
                else None
            ),
        ).run(start, end)
    print(json.dumps(health.model_dump(mode="json"), ensure_ascii=False, indent=2))
    return 1 if health.all_sources_failed else 0


COVERAGE_DEFAULT_HOURS = {"chosun": 48.0, "all": 168.0}


def _coverage_check(args: argparse.Namespace, settings: Settings) -> int:
    scope = args.scope
    hours = args.hours or COVERAGE_DEFAULT_HOURS[scope]
    storage = JsonlStorage(settings.root)
    adapters = _build_adapters(settings, storage, {"chosun"} if scope == "chosun" else set())
    now = datetime.now(UTC)
    with _http_client(settings) as http:
        results = run_coverage_check(
            adapters=adapters,
            http=http,
            storage=storage,
            hours=hours,
            child_limit=settings.max_discovery_children,
            now=now,
        )
    report = build_coverage_report(results, scope=scope, hours=hours, now=now)
    if not args.no_write:
        path = settings.root / "health" / "coverage" / "latest.json"
        existing = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        JsonlStorage.atomic_write_json(path, merge_coverage_health(existing, report))
    for name, item in report["sources"].items():
        rate = "-" if item["rate"] is None else f"{item['rate']:.1%}"
        print(
            f"{name:12s} {item['status']:10s} rate={rate:>7s} "
            f"listed={item['listed']:5d} missing={item['missing_total']:4d}"
        )
    return 1 if report["failing_sources"] or report["errored_sources"] else 0


def _report(args: argparse.Namespace, root: Path) -> int:
    date_value, start, end = _report_window(args)
    path = generate_report(
        JsonlStorage(root), start=start, end=end, report_date=date_value.isoformat()
    )
    print(path)
    return 0


def _briefing(args: argparse.Namespace, root: Path) -> int:
    date_value, start, end = _report_window(args)
    storage = JsonlStorage(root)
    document = build_briefing(
        storage,
        topics_path=root / "config" / "topics.yml",
        start=start,
        end=end,
        report_date=date_value.isoformat(),
    )
    try:
        validate_briefing(document)
    except BriefingValidationError as exc:
        LOGGER.error("%s", exc)
        if args.command == "publish-notion":
            write_notion_health(
                root,
                report_date=date_value.isoformat(),
                status="validation_failed",
                error=str(exc),
            )
        return 3
    path = write_briefing(
        document,
        output_path=root / "reports" / "briefings" / f"{date_value.isoformat()}.md",
        # The repository may be public. The private reference URL is injected only
        # into Notion blocks by NotionPublisher, never into committed Markdown.
        crpd_url=None,
    )
    print(path)
    if args.command == "briefing" or args.dry_run:
        return 0
    return _publish_to_notion(document, root)


def _editorial_publish(args: argparse.Namespace, settings: Settings) -> int:
    date_value, start, end = _report_window(args)
    report_date = date_value.isoformat()
    collection_start = min(end - timedelta(hours=args.collect_hours), start)
    if collection_start >= end:
        raise SystemExit("collect-hours must be greater than zero")

    storage = JsonlStorage(settings.root)
    adapters = _build_adapters(settings, storage, set(args.sources or []))
    command_started = perf_counter()
    phase_durations: dict[str, float] = {}
    try:
        editorial_settings = OpenAIEditorialSettings.from_env()
        source_registry = load_source_registry(settings.root / "config" / "source-registry.yaml")
        briefing_policy = load_briefing_policy(settings.root / "config" / "briefing-policy.yaml")
        validate_policy_contract(source_registry, briefing_policy)
        try:
            naver_settings = NaverSearchSettings.from_env()
            naver_configuration_error = None
        except NaverConfigurationError as exc:
            naver_settings = None
            naver_configuration_error = str(exc)
        preflight_started = perf_counter()
        preflight_health: dict[str, object] = {
            "report_date": report_date,
            "naver_api_hub": {"status": "pending", "error": None},
            "openai": {"status": "pending", "error": None},
        }
        if naver_settings is None:
            preflight_health["naver_api_hub"] = {
                "status": "degraded",
                "error": naver_configuration_error,
            }
        else:
            try:
                with NaverSearchClient(naver_settings) as naver:
                    naver.search("장애인", display=1)
                preflight_health["naver_api_hub"] = {
                    "status": "complete",
                    "error": None,
                }
            except NaverApiError as exc:
                preflight_health["naver_api_hub"] = {
                    "status": "degraded",
                    "error": str(exc),
                }
        try:
            with OpenAIEditorialClient(editorial_settings) as preflight_editor:
                preflight_editor.preflight()
            preflight_health["openai"] = {"status": "complete", "error": None}
        except (EditorialApiError, EditorialValidationError) as exc:
            preflight_health["openai"] = {"status": "failed", "error": str(exc)}
            phase_durations["api_preflight"] = perf_counter() - preflight_started
            _write_api_preflight_health(settings.root, preflight_health)
            raise
        phase_durations["api_preflight"] = perf_counter() - preflight_started
        _write_api_preflight_health(settings.root, preflight_health)
        runner_temp = os.getenv("RUNNER_TEMP", "").strip() or None
        with TemporaryDirectory(
            prefix="news-topic-editorial-", dir=runner_temp
        ) as temporary_directory:
            database_path = Path(temporary_directory) / "candidates.sqlite3"
            with EditorialEvidenceStore(database_path) as evidence_store:
                classifier = RuleClassifier(settings.root / "config" / "topics.yml")
                LOGGER.info("editorial phase=initial_collection status=started")
                phase_started = perf_counter()
                with _http_client(settings) as http:
                    health = Collector(
                        http=http,
                        storage=storage,
                        classifier=classifier,
                        adapters=adapters,
                        max_discovery_children=settings.max_discovery_children,
                        max_workers=settings.collect_workers,
                        evidence_store=evidence_store,
                        capture_all_bodies=True,
                        # The 48-hour overlap is for late discovery. Fetching every
                        # body is limited to the 24-hour report window; rule-matched
                        # older candidates are still refreshed by Collector.
                        capture_body_start=start,
                        capture_body_limit_per_source=(
                            editorial_settings.body_fetch_limit_per_source
                        ),
                    ).run(collection_start, end)
                phase_durations["initial_collection"] = perf_counter() - phase_started
                LOGGER.info(
                    "editorial phase=initial_collection status=completed duration_seconds=%.3f",
                    phase_durations["initial_collection"],
                )
                if health.all_sources_failed:
                    raise EditorialValidationError("모든 출처 수집에 실패하여 편집을 중단함")

                candidates = evidence_store.candidates(start=start, end=end)
                LOGGER.info(
                    "editorial phase=gpt_edit_audit status=started candidate_count=%d",
                    len(candidates),
                )
                phase_started = perf_counter()
                with OpenAIEditorialClient(editorial_settings) as editor:
                    run = editor.edit(candidates)
                draft_completed_at = datetime.now(UTC)
                phase_durations["gpt_edit_audit"] = perf_counter() - phase_started
                LOGGER.info(
                    "editorial phase=gpt_edit_audit status=completed duration_seconds=%.3f",
                    phase_durations["gpt_edit_audit"],
                )

                candidate_by_id = {candidate.candidate_id: candidate for candidate in candidates}
                selected_sources = {
                    candidate_by_id[candidate_id].source
                    for issue in run.plan.issues
                    for candidate_id in issue.candidate_ids
                    if candidate_id in candidate_by_id
                }
                if not selected_sources:
                    raise EditorialValidationError(
                        "최종상태 공식 재수집에 사용할 선정 기사 출처가 없음"
                    )
                revalidation_requested_at = datetime.now(UTC)
                if revalidation_requested_at > end + timedelta(
                    hours=FINAL_STATE_STALE_REVALIDATION_HOURS
                ):
                    raise EditorialValidationError(
                        f"보고 경계가 {FINAL_STATE_STALE_REVALIDATION_HOURS}시간 이상 지나 "
                        "발행 직전 최종상태를 완전하게 재검증할 수 없음"
                    )
                revalidation_start = (
                    end
                    if revalidation_requested_at > end
                    else max(start, revalidation_requested_at - timedelta(hours=1))
                )
                LOGGER.info(
                    "editorial phase=final_state_recrawl status=started sources=%s",
                    ",".join(sorted(selected_sources)),
                )
                phase_started = perf_counter()
                revalidation_adapters = _build_adapters(settings, storage, selected_sources)
                with _http_client(settings, allow_robots_copy=False) as http:
                    revalidation_health = Collector(
                        http=http,
                        storage=storage,
                        classifier=classifier,
                        adapters=revalidation_adapters,
                        max_discovery_children=settings.max_discovery_children,
                        max_workers=settings.collect_workers,
                        evidence_store=evidence_store,
                        capture_all_bodies=True,
                        capture_body_start=revalidation_start,
                        capture_body_limit_per_source=max(
                            editorial_settings.body_fetch_limit_per_source,
                            _revalidation_body_limit(
                                window_end=end, requested_at=revalidation_requested_at
                            ),
                        ),
                        write_health=False,
                        rolling_window_end=True,
                    ).run(revalidation_start, revalidation_requested_at)
                phase_durations["final_state_recrawl"] = perf_counter() - phase_started
                LOGGER.info(
                    "editorial phase=final_state_recrawl status=completed duration_seconds=%.3f",
                    phase_durations["final_state_recrawl"],
                )

                revalidation_end = revalidation_health.run_finished_at
                all_candidates = evidence_store.candidates(start=start, end=revalidation_end)
                known_canonical_urls = {candidate.canonical_url for candidate in all_candidates}
                known_titles = known_title_keys(all_candidates)
                LOGGER.info("editorial phase=gap_reverse_search status=started")
                phase_started = perf_counter()

                if naver_settings is None:
                    gap_detection = run_gap_detection(
                        client=None,
                        configuration_error=naver_configuration_error,
                        policy=briefing_policy,
                        registry=source_registry,
                        known_canonical_urls=known_canonical_urls,
                        known_titles=known_titles,
                        start=start,
                        end=end,
                    )
                    reverse_search = run_reverse_search(
                        client=None,
                        configuration_error=naver_configuration_error,
                        plan=run.plan,
                        policy=briefing_policy,
                        registry=source_registry,
                        start=start,
                        end=end,
                    )
                else:
                    with NaverSearchClient(naver_settings) as naver:
                        gap_detection = run_gap_detection(
                            client=naver,
                            configuration_error=None,
                            policy=briefing_policy,
                            registry=source_registry,
                            known_canonical_urls=known_canonical_urls,
                            known_titles=known_titles,
                            start=start,
                            end=end,
                        )
                        reverse_search = run_reverse_search(
                            client=naver,
                            configuration_error=None,
                            plan=run.plan,
                            policy=briefing_policy,
                            registry=source_registry,
                            start=start,
                            end=end,
                        )
                phase_durations["gap_reverse_search"] = perf_counter() - phase_started
                LOGGER.info(
                    "editorial phase=gap_reverse_search status=completed duration_seconds=%.3f",
                    phase_durations["gap_reverse_search"],
                )

                phase_started = perf_counter()
                census = evaluate_census(
                    health,
                    window_start=start,
                    registry=source_registry,
                    policy=briefing_policy,
                )
                final_state = revalidate_final_state(
                    plan=run.plan,
                    audit=run.audit,
                    all_candidates=all_candidates,
                    health=revalidation_health,
                    policy=briefing_policy,
                    draft_completed_at=draft_completed_at,
                    checked_at=revalidation_health.run_finished_at,
                )
                gate = evaluate_publish_gate(
                    report_date=report_date,
                    policy=briefing_policy,
                    census=census,
                    gap_detection=gap_detection,
                    reverse_search=reverse_search,
                    final_state=final_state,
                    audit=run.audit,
                    plan=run.plan,
                    candidates=candidates,
                    health=health,
                    revalidation_health=revalidation_health,
                )
                phase_durations["assurance"] = perf_counter() - phase_started

            # The database remains confined to this temporary directory and is
            # removed automatically before the command returns.
            current_articles = [
                article
                for article in storage.iter_articles()
                if start <= (article.published_at or article.first_seen_at) < revalidation_end
            ]
            manifest = build_evidence_manifest(
                report_date=report_date,
                articles=current_articles,
                plan=run.plan,
                census=census,
                gap_detection=gap_detection,
                reverse_search=reverse_search,
                final_state=final_state,
            )
            write_assurance_outputs(settings.root, manifest=manifest, gate=gate)
            if not gate.allowed:
                phase_durations["total"] = perf_counter() - command_started
                _record_gate_failure(settings.root, gate)
                error = "publish gate blocked publication: " + "; ".join(gate.fatal_errors)
                write_editorial_health(
                    settings.root,
                    run,
                    report_date=report_date,
                    status="blocked_by_publish_gate",
                    error=error,
                    phase_durations_seconds=phase_durations,
                )
                LOGGER.error("%s", error)
                return 3

            phase_started = perf_counter()
            document = build_editorial_briefing(
                storage,
                plan=run.plan,
                start=start,
                end=end,
                report_date=report_date,
                topics_path=settings.root / "config" / "topics.yml",
            )
            document.source_failures.extend(
                (
                    f"원인={item.cause} · 대체경로={item.fallback} · "
                    f"결과={item.result} · 다음조치={item.next_action}"
                )
                for item in gate.reporting_items
            )
            validate_briefing(document)
            path = write_briefing(
                document,
                output_path=(settings.root / "reports" / "briefings" / f"{report_date}.md"),
                crpd_url=None,
            )
            phase_durations["render_briefing"] = perf_counter() - phase_started
            phase_durations["total"] = perf_counter() - command_started
            write_editorial_health(
                settings.root,
                run,
                report_date=report_date,
                phase_durations_seconds=phase_durations,
            )
            print(path)
            if args.dry_run:
                return 0
            return _publish_to_notion(document, settings.root)
    except (EditorialConfigurationError, PolicyConfigurationError) as exc:
        LOGGER.error("%s", exc)
        phase_durations["total"] = perf_counter() - command_started
        write_editorial_failure(
            settings.root,
            report_date=report_date,
            status="configuration_error",
            error=str(exc),
            phase_durations_seconds=phase_durations,
        )
        return 2
    except (EditorialApiError, EditorialValidationError, BriefingValidationError) as exc:
        LOGGER.error("%s", exc)
        phase_durations["total"] = perf_counter() - command_started
        write_editorial_failure(
            settings.root,
            report_date=report_date,
            status="failed",
            error=str(exc),
            phase_durations_seconds=phase_durations,
        )
        return 3


# 후보·본문 확인 상한은 24시간 창을 기준으로 잡혀 있다. 창이 길어진 날(화요일 72시간)에
# 이 상한을 그대로 두면 월요일 보도가 앞선 토·일 보도에 밀려 후보 단계에서 잘려나간다.
# 창 길이에 비례해 상한만 올린다. 섹션별 이슈 상한(SECTION_MAX_ISSUES)은 건드리지 않으므로
# 브리핑 분량은 그대로이고, 늘어난 후보 중 무엇을 싣느냐만 편집·감사 단계가 판단한다.
def _scale_queue_settings(
    queue_settings: EditorialQueueSettings, *, start: datetime, end: datetime
) -> EditorialQueueSettings:
    window_days = (end - start) / timedelta(days=1)
    if window_days <= 1:
        return queue_settings
    return replace(
        queue_settings,
        max_candidates=min(
            round(queue_settings.max_candidates * window_days),
            QUEUE_MAX_CANDIDATES_CEILING,
        ),
        body_fetch_limit_per_source=min(
            round(queue_settings.body_fetch_limit_per_source * window_days),
            QUEUE_BODY_LIMIT_PER_SOURCE_CEILING,
        ),
    )


def _editorial_queue(args: argparse.Namespace, settings: Settings) -> int:
    date_value, start, end = _report_window(args)
    report_date = date_value.isoformat()
    # --collect-hours는 보고 경계 앞쪽으로 겹쳐 수집해 늦게 발견된 기사를 잡는 장치다.
    # 창이 그 값보다 길어진 날에는 창의 시작까지 내려가야 한다. 그러지 않으면 창 안의
    # 앞부분(화요일이면 토요일 보도)을 아예 수집하지 않고도 "기사 없음"으로 보이게 된다.
    collection_start = min(end - timedelta(hours=args.collect_hours), start)
    if collection_start >= end:
        raise SystemExit("collect-hours must be greater than zero")

    storage = JsonlStorage(settings.root)
    adapters = _build_adapters(settings, storage, set(args.sources or []))
    try:
        source_registry = load_source_registry(settings.root / "config" / "source-registry.yaml")
        briefing_policy = load_briefing_policy(settings.root / "config" / "briefing-policy.yaml")
        validate_policy_contract(source_registry, briefing_policy)
        queue_settings = _scale_queue_settings(
            EditorialQueueSettings.from_env(), start=start, end=end
        )
        runner_temp = os.getenv("RUNNER_TEMP", "").strip() or None
        with TemporaryDirectory(
            prefix="news-topic-chat-editorial-", dir=runner_temp
        ) as temporary_directory:
            database_path = Path(temporary_directory) / "candidates.sqlite3"
            with EditorialEvidenceStore(database_path) as evidence_store:
                classifier = RuleClassifier(settings.root / "config" / "topics.yml")
                labor_classifier = RuleClassifier(
                    settings.root / "config" / "topics.yml", topic="labor_care_poverty"
                )
                seed_discoveries = _known_relevant_seed_discoveries(storage, start=start, end=end)
                with _http_client(settings) as http:
                    health = Collector(
                        http=http,
                        storage=storage,
                        classifier=classifier,
                        adapters=adapters,
                        max_discovery_children=settings.max_discovery_children,
                        max_workers=settings.collect_workers,
                        evidence_store=evidence_store,
                        capture_all_bodies=True,
                        capture_body_start=start,
                        capture_body_limit_per_source=(queue_settings.body_fetch_limit_per_source),
                        seed_discoveries=seed_discoveries,
                    ).run(collection_start, end)

                def collect_sources(names: set[str]) -> RunHealth:
                    # 새 HTTP 클라이언트는 robots.txt 판정 캐시도 새로 시작하므로, 앞선 시간초과
                    # 판정이 재시도에 그대로 남지 않는다.
                    with _http_client(settings) as retry_http:
                        return Collector(
                            http=retry_http,
                            storage=storage,
                            classifier=classifier,
                            adapters=_build_adapters(settings, storage, names),
                            max_discovery_children=settings.max_discovery_children,
                            max_workers=settings.collect_workers,
                            evidence_store=evidence_store,
                            capture_all_bodies=True,
                            capture_body_start=start,
                            capture_body_limit_per_source=(
                                queue_settings.body_fetch_limit_per_source
                            ),
                            seed_discoveries=seed_discoveries,
                            write_health=False,
                        ).run(collection_start, end)

                health, retry_notes = _retry_timed_out_sources(
                    health,
                    collect=collect_sources,
                    rounds=_queue_timeout_retry_rounds(),
                    delay_seconds=_queue_timeout_retry_delay_seconds(),
                    robots_retry_sources=frozenset(
                        briefing_policy.publish_gate.disability_press_census_required
                    ),
                )
                if retry_notes:
                    storage.write_health(health.model_dump(mode="json"))
                if health.all_sources_failed:
                    raise EditorialQueueValidationError(
                        "모든 출처 수집에 실패하여 편집 대기열 생성을 중단함"
                    )
                candidates = evidence_store.candidates(start=start, end=end)
                verified = select_chat_editorial_candidates(
                    candidates,
                    queue_settings.max_candidates,
                    priority=editorial_queue_priority(labor_classifier),
                )
                if not verified:
                    raise EditorialQueueValidationError(
                        "정확한 발행시각과 확인 가능한 본문이 있는 편집 후보가 없음"
                    )
                try:
                    naver_settings = NaverSearchSettings.from_env()
                    naver_configuration_error = None
                except NaverConfigurationError as exc:
                    naver_settings = None
                    naver_configuration_error = str(exc)
                known_canonical_urls = {
                    article.canonical_url for article in storage.iter_articles()
                } | {candidate.canonical_url for candidate in candidates}
                known_titles = known_title_keys([*storage.iter_articles(), *candidates])
                if naver_settings is None:
                    gap_detection = run_gap_detection(
                        client=None,
                        configuration_error=naver_configuration_error,
                        policy=briefing_policy,
                        registry=source_registry,
                        known_canonical_urls=known_canonical_urls,
                        known_titles=known_titles,
                        start=start,
                        end=end,
                    )
                else:
                    with NaverSearchClient(naver_settings) as naver:
                        gap_detection = run_gap_detection(
                            client=naver,
                            configuration_error=None,
                            policy=briefing_policy,
                            registry=source_registry,
                            known_canonical_urls=known_canonical_urls,
                            known_titles=known_titles,
                            start=start,
                            end=end,
                        )
                _write_api_preflight_health(
                    settings.root,
                    {
                        "report_date": report_date,
                        "openai": {
                            "status": "not_required",
                            "error": None,
                            "route": "connected_claude_automation",
                        },
                        "naver_api_hub": {
                            "status": gap_detection.status.value,
                            "error": "; ".join(gap_detection.errors) or None,
                            "queries_attempted": gap_detection.queries_attempted,
                            "queries_completed": gap_detection.queries_completed,
                            "potential_gap_count": len(gap_detection.potential_gaps),
                        },
                    },
                )
                if args.dry_run:
                    shadow_preview = _prescreen_shadow(
                        settings.root,
                        candidates,
                        report_date=report_date,
                        queue_settings=queue_settings,
                        labor_classifier=labor_classifier,
                        expected_queue_id=None,
                    )
                    write_editorial_queue_health(
                        settings.root,
                        report_date=report_date,
                        status="dry_run",
                        candidate_count=len(verified),
                        part_count=(len(verified) + queue_settings.chunk_size - 1)
                        // queue_settings.chunk_size,
                        gap_detection_status=gap_detection.status.value,
                        gap_potential_count=len(gap_detection.potential_gaps),
                    )
                    print(
                        json.dumps(
                            {
                                "status": "dry_run",
                                "report_date": report_date,
                                "candidate_count": len(verified),
                                "prescreen_shadow": _prescreen_summary(shadow_preview),
                            },
                            ensure_ascii=False,
                            indent=2,
                        )
                    )
                    return 0

                notion_settings = NotionPublishSettings.from_queue_env()
                with NotionPublisher(notion_settings) as publisher:
                    result = publisher.publish_editorial_queue(
                        candidates,
                        report_date=report_date,
                        start=start,
                        end=end,
                        initial_health_finished_at=health.run_finished_at,
                        gap_detection=gap_detection,
                        queue_settings=queue_settings,
                        labor_classifier=labor_classifier,
                        source_failures=[*_run_source_failures(health), *retry_notes],
                        previous_briefing=load_previous_briefing(settings.root, report_date),
                        force=bool(getattr(args, "force", False)),
                    )
                _write_initial_health_snapshot(
                    settings.root,
                    report_date=report_date,
                    queue_id=result.queue_id,
                    health=health,
                )
                if result.queue_id:
                    shadow = _prescreen_shadow(
                        settings.root,
                        candidates,
                        report_date=report_date,
                        queue_settings=queue_settings,
                        labor_classifier=labor_classifier,
                        expected_queue_id=result.queue_id,
                    )
                    if shadow is not None:
                        write_shadow_record(settings.root, shadow)
                        LOGGER.info("queue prescreen shadow: %s", _prescreen_summary(shadow))

        write_editorial_queue_health(
            settings.root,
            report_date=report_date,
            status=result.status,
            candidate_count=result.candidate_count,
            part_count=result.part_count,
            queue_id=result.queue_id,
            gap_detection_status=result.gap_detection_status,
            gap_potential_count=result.gap_potential_count,
        )
        # The manifest URL is intentionally printed only to the private Actions log.
        print(json.dumps(result.log_payload(), ensure_ascii=False, indent=2))
        return 0
    except EditorialQueueAlreadyBuiltError as exc:
        # The connected Claude routine already built today's queue. A later
        # fallback run arriving on top of it has nothing to do and must not be
        # reported as a failure.
        LOGGER.info("editorial queue already built for %s: %s", report_date, exc)
        write_editorial_queue_health(
            settings.root,
            report_date=report_date,
            status="already_built",
        )
        return 0
    except (NotionConfigurationError, PolicyConfigurationError) as exc:
        LOGGER.error("%s", exc)
        write_editorial_queue_health(
            settings.root,
            report_date=report_date,
            status="configuration_error",
            error=str(exc),
        )
        _record_bridge_failure(settings.root, report_date, str(exc), "대기열 생성")
        return 2
    except (NotionApiError, EditorialQueueValidationError) as exc:
        LOGGER.error("%s", exc)
        write_editorial_queue_health(
            settings.root,
            report_date=report_date,
            status="failed",
            error=str(exc),
        )
        _record_bridge_failure(settings.root, report_date, str(exc), "대기열 생성")
        return 3


def _briefing_already_published(report_date: str) -> bool:
    """True when the day's final briefing already exists in Notion.

    The late scheduled safety net runs after the connected routine has normally
    published. Publishing is idempotent per date, so there is nothing to do; going
    on would only trip the stale-revalidation guard, post a failure report and
    overwrite the health records of the published day. Any lookup problem falls back
    to the normal flow rather than skipping a publication.
    """
    try:
        with NotionPublisher(NotionPublishSettings.from_env()) as publisher:
            existing = publisher.find_published_briefing(report_date)
    except NotionConfigurationError:
        return False
    except Exception as exc:
        LOGGER.warning("could not check for an existing briefing: %s", exc)
        return False
    if existing is None:
        return False
    # Deliberately writes no health: the published day's gate and Notion records stay as
    # the real run left them.
    LOGGER.info("editorial finalize: briefing for %s already published; nothing to do", report_date)
    return True


def _scheduled_run_on_skipped_publication_day(date_value: date, *, dry_run: bool) -> bool:
    """True when the scheduled safety net lands on a day publication was skipped.

    Nothing is published on a skipped day, so the late scheduled run would only trip the
    stale-revalidation guard and post a failure report. Only the schedule trigger exits
    here: a manual dispatch for a skipped date is an explicit instruction and proceeds.
    """
    if dry_run or os.environ.get("GITHUB_EVENT_NAME") != "schedule":
        return False
    if date_value not in _skipped_publication_dates():
        return False
    LOGGER.info("editorial finalize: %s is a skipped publication day; nothing to do", date_value)
    return True


def _editorial_finalize(args: argparse.Namespace, settings: Settings) -> int:
    date_value, start, end = _report_window(args)
    report_date = date_value.isoformat()
    if _scheduled_run_on_skipped_publication_day(date_value, dry_run=args.dry_run):
        return 0
    if not args.dry_run and _briefing_already_published(report_date):
        return 0
    command_started = perf_counter()
    phase_durations: dict[str, float] = {}
    storage = JsonlStorage(settings.root)
    try:
        source_registry = load_source_registry(settings.root / "config" / "source-registry.yaml")
        briefing_policy = load_briefing_policy(settings.root / "config" / "briefing-policy.yaml")
        validate_policy_contract(source_registry, briefing_policy)
        try:
            naver_settings = NaverSearchSettings.from_env()
            naver_configuration_error = None
        except NaverConfigurationError as exc:
            naver_settings = None
            naver_configuration_error = str(exc)

        phase_started = perf_counter()
        preflight_health: dict[str, object] = {
            "report_date": report_date,
            "naver_api_hub": {"status": "pending", "error": None},
            "openai": {
                "status": "not_required",
                "error": None,
                "route": "connected_claude_automation",
            },
        }
        if naver_settings is None:
            preflight_health["naver_api_hub"] = {
                "status": "degraded",
                "error": naver_configuration_error,
            }
        else:
            try:
                with NaverSearchClient(naver_settings) as naver:
                    naver.search("장애인", display=1)
                preflight_health["naver_api_hub"] = {"status": "complete", "error": None}
            except NaverApiError as exc:
                preflight_health["naver_api_hub"] = {
                    "status": "degraded",
                    "error": str(exc),
                }
        phase_durations["api_preflight"] = perf_counter() - phase_started
        _write_api_preflight_health(settings.root, preflight_health)

        phase_started = perf_counter()
        queue_notion_settings = NotionPublishSettings.from_queue_env()
        with NotionPublisher(queue_notion_settings) as queue_publisher:
            bundle = queue_publisher.load_chat_editorial_bridge(report_date)
        validate_chat_editorial_bridge(bundle)
        initial_health = _load_bound_initial_health(settings.root, bundle.queue.manifest)
        phase_durations["bridge_import_validation"] = perf_counter() - phase_started

        run = EditorialRun(
            model="connected_claude_editor",
            auditor_model="connected_claude_independent_auditor",
            candidates=bundle.queue.candidates,
            assessments=[],
            plan=bundle.draft.plan,
            audit=bundle.audit.audit,
        )
        candidate_by_id = {
            candidate.candidate_id: candidate for candidate in bundle.queue.candidates
        }
        selected_sources = {
            candidate_by_id[candidate_id].source
            for issue in run.plan.issues
            for candidate_id in issue.candidate_ids
            if candidate_id in candidate_by_id
        }
        if not selected_sources:
            raise EditorialValidationError("최종상태 공식 재수집에 사용할 선정 기사 출처가 없음")

        revalidation_requested_at = datetime.now(UTC)
        stale_revalidation_override = False
        if revalidation_requested_at > end + timedelta(hours=FINAL_STATE_STALE_REVALIDATION_HOURS):
            if not args.allow_stale_revalidation:
                raise EditorialValidationError(
                    f"보고 경계가 {FINAL_STATE_STALE_REVALIDATION_HOURS}시간 이상 지나 "
                    "발행 직전 최종상태를 완전하게 재검증할 수 없음"
                )
            stale_revalidation_override = True
            LOGGER.warning(
                "editorial finalize: 보고 경계 %s시간 초과 후 수동 예외"
                "(--allow-stale-revalidation)로 재검증 진행 "
                "(report_date=%s, revalidation_requested_at=%s)",
                FINAL_STATE_STALE_REVALIDATION_HOURS,
                report_date,
                revalidation_requested_at.isoformat(),
            )
        revalidation_start = (
            end
            if revalidation_requested_at > end
            else max(start, revalidation_requested_at - timedelta(hours=1))
        )
        runner_temp = os.getenv("RUNNER_TEMP", "").strip() or None
        with TemporaryDirectory(
            prefix="news-topic-chat-finalize-", dir=runner_temp
        ) as temporary_directory:
            database_path = Path(temporary_directory) / "revalidation.sqlite3"
            with EditorialEvidenceStore(database_path) as evidence_store:
                classifier = RuleClassifier(settings.root / "config" / "topics.yml")
                revalidation_adapters = _build_adapters(settings, storage, selected_sources)
                LOGGER.info(
                    "editorial phase=final_state_recrawl status=started sources=%s",
                    ",".join(sorted(selected_sources)),
                )
                phase_started = perf_counter()
                with _http_client(settings, allow_robots_copy=False) as http:
                    revalidation_health = Collector(
                        http=http,
                        storage=storage,
                        classifier=classifier,
                        adapters=revalidation_adapters,
                        max_discovery_children=settings.max_discovery_children,
                        max_workers=settings.collect_workers,
                        evidence_store=evidence_store,
                        capture_all_bodies=True,
                        capture_body_start=revalidation_start,
                        capture_body_limit_per_source=_revalidation_body_limit(
                            window_end=end, requested_at=revalidation_requested_at
                        ),
                        write_health=False,
                        rolling_window_end=True,
                    ).run(revalidation_start, revalidation_requested_at)
                phase_durations["final_state_recrawl"] = perf_counter() - phase_started
                revalidation_end = revalidation_health.run_finished_at
                recrawled_candidates = evidence_store.candidates(start=start, end=revalidation_end)

            merged_candidates = {
                candidate.candidate_id: candidate for candidate in bundle.queue.candidates
            }
            merged_candidates.update(
                {candidate.candidate_id: candidate for candidate in recrawled_candidates}
            )
            all_candidates = list(merged_candidates.values())
            known_canonical_urls = {candidate.canonical_url for candidate in all_candidates} | {
                article.canonical_url for article in storage.iter_articles()
            }
            known_titles = known_title_keys([*all_candidates, *storage.iter_articles()])

            phase_started = perf_counter()
            if naver_settings is None:
                gap_detection = run_gap_detection(
                    client=None,
                    configuration_error=naver_configuration_error,
                    policy=briefing_policy,
                    registry=source_registry,
                    known_canonical_urls=known_canonical_urls,
                    known_titles=known_titles,
                    start=start,
                    end=end,
                )
                reverse_search = run_reverse_search(
                    client=None,
                    configuration_error=naver_configuration_error,
                    plan=run.plan,
                    policy=briefing_policy,
                    registry=source_registry,
                    start=start,
                    end=end,
                )
            else:
                with NaverSearchClient(naver_settings) as naver:
                    gap_detection = run_gap_detection(
                        client=naver,
                        configuration_error=None,
                        policy=briefing_policy,
                        registry=source_registry,
                        known_canonical_urls=known_canonical_urls,
                        known_titles=known_titles,
                        start=start,
                        end=end,
                    )
                    reverse_search = run_reverse_search(
                        client=naver,
                        configuration_error=None,
                        plan=run.plan,
                        policy=briefing_policy,
                        registry=source_registry,
                        start=start,
                        end=end,
                    )
            phase_durations["gap_reverse_search"] = perf_counter() - phase_started

            phase_started = perf_counter()
            census_health = _revalidate_failed_census_sources(
                settings,
                storage,
                classifier,
                initial_health,
                policy=briefing_policy,
            )
            phase_durations["census_retry"] = perf_counter() - phase_started

            phase_started = perf_counter()
            late_recovered_items = _finalize_late_recovered_items(
                settings,
                storage,
                classifier,
                initial_health,
                bundle.queue.candidates,
                start=start,
                end=end,
            )
            phase_durations["late_recovered_sources"] = perf_counter() - phase_started

            phase_started = perf_counter()
            census = evaluate_census(
                census_health,
                window_start=start,
                registry=source_registry,
                policy=briefing_policy,
            )
            final_state = revalidate_final_state(
                plan=run.plan,
                audit=run.audit,
                all_candidates=all_candidates,
                health=revalidation_health,
                policy=briefing_policy,
                draft_completed_at=bundle.audit.submitted_at,
                checked_at=revalidation_health.run_finished_at,
            )
            gate = evaluate_publish_gate(
                report_date=report_date,
                policy=briefing_policy,
                census=census,
                gap_detection=gap_detection,
                reverse_search=reverse_search,
                final_state=final_state,
                audit=run.audit,
                plan=run.plan,
                candidates=bundle.queue.candidates,
                health=census_health,
                revalidation_health=revalidation_health,
                extra_warning_items=late_recovered_items,
            )
            phase_durations["assurance"] = perf_counter() - phase_started

        current_articles = [
            article
            for article in storage.iter_articles()
            if start <= (article.published_at or article.first_seen_at) < revalidation_end
        ]
        manifest = build_evidence_manifest(
            report_date=report_date,
            articles=current_articles,
            plan=run.plan,
            census=census,
            gap_detection=gap_detection,
            reverse_search=reverse_search,
            final_state=final_state,
        )
        write_assurance_outputs(settings.root, manifest=manifest, gate=gate)
        if not gate.allowed:
            phase_durations["total"] = perf_counter() - command_started
            _record_gate_failure(settings.root, gate)
            error = "publish gate blocked publication: " + "; ".join(gate.fatal_errors)
            write_editorial_health(
                settings.root,
                run,
                report_date=report_date,
                status="blocked_by_publish_gate",
                error=error,
                phase_durations_seconds=phase_durations,
            )
            LOGGER.error("%s", error)
            return 3

        phase_started = perf_counter()
        document = build_editorial_briefing(
            storage,
            plan=run.plan,
            start=start,
            end=end,
            report_date=report_date,
            topics_path=settings.root / "config" / "topics.yml",
        )
        document.collection_notices.extend(_collection_notices(initial_health))
        document.source_failures.extend(
            (
                f"원인={item.cause} · 대체경로={item.fallback} · "
                f"결과={item.result} · 다음조치={item.next_action}"
            )
            for item in gate.reporting_items
        )
        if stale_revalidation_override:
            document.source_failures.append(
                "원인=발행 직전 최종상태 재검증이 보고 경계로부터 "
                f"{FINAL_STATE_STALE_REVALIDATION_HOURS}시간을 초과해 시작됨 · "
                "대체경로=세션 승인에 따른 수동 예외(--allow-stale-revalidation)로 재검증을 "
                "계속 진행 · "
                f"결과=재검증 완료 후 발행 진행(재검증 요청 시각 "
                f"{revalidation_requested_at.isoformat()}) · "
                "다음조치=착수 지연이 반복되지 않도록 원인 점검 필요"
            )
        validate_briefing(document)
        path = write_briefing(
            document,
            output_path=settings.root / "reports" / "briefings" / f"{report_date}.md",
            crpd_url=None,
        )
        phase_durations["render_briefing"] = perf_counter() - phase_started
        phase_durations["total"] = perf_counter() - command_started
        write_editorial_health(
            settings.root,
            run,
            report_date=report_date,
            phase_durations_seconds=phase_durations,
        )
        print(path)
        if args.dry_run:
            return 0
        publish_status = _publish_to_notion(document, settings.root)
        if publish_status == 0:
            _record_selection_review(
                settings.root,
                report_date=report_date,
                articles=current_articles,
                plan=run.plan,
                candidates=bundle.queue.candidates,
            )
        return publish_status
    except (
        EditorialConfigurationError,
        PolicyConfigurationError,
        NotionConfigurationError,
    ) as exc:
        LOGGER.error("%s", exc)
        phase_durations["total"] = perf_counter() - command_started
        write_editorial_failure(
            settings.root,
            report_date=report_date,
            status="configuration_error",
            error=str(exc),
            phase_durations_seconds=phase_durations,
        )
        _record_bridge_failure(settings.root, report_date, str(exc), "최종 검증")
        return 2
    except (
        EditorialValidationError,
        EditorialQueueValidationError,
        NotionApiError,
        BriefingValidationError,
    ) as exc:
        LOGGER.error("%s", exc)
        phase_durations["total"] = perf_counter() - command_started
        write_editorial_failure(
            settings.root,
            report_date=report_date,
            status="failed",
            error=str(exc),
            phase_durations_seconds=phase_durations,
        )
        _record_bridge_failure(settings.root, report_date, str(exc), "최종 검증")
        return 3


def _prescreen_shadow(
    root: Path,
    candidates: list[EditorialCandidate],
    *,
    report_date: str,
    queue_settings: EditorialQueueSettings,
    labor_classifier: RuleClassifier,
    expected_queue_id: str | None,
) -> dict[str, object] | None:
    """Record what a model-free prescreen *would* remove, without touching the queue.

    The queue is rebuilt here with the same deterministic selection and bounding
    as ``publish_editorial_queue`` so the record is bound to the exact
    ``queue_id``. Any failure is logged and recorded but never stops the queue:
    shadow mode must not become a new way for the day's pipeline to fail.
    """

    mode, mode_note = prescreen_mode()
    if mode == PRESCREEN_MODE_OFF:
        return None
    try:
        selected = select_chat_editorial_candidates(
            candidates,
            queue_settings.max_candidates,
            priority=editorial_queue_priority(labor_classifier),
        )
        bounded = [
            bounded_queue_candidate(candidate, queue_settings.evidence_chars)
            for candidate in selected
        ]
        queue_id = editorial_queue_id(bounded)
        if expected_queue_id is not None and queue_id != expected_queue_id:
            LOGGER.warning("queue prescreen shadow skipped: rebuilt queue_id differs")
            return {
                "schema_version": 1,
                "mode": "shadow",
                "applied": False,
                "report_date": report_date,
                "queue_id": expected_queue_id,
                "error": "queue_id_mismatch",
                "would_exclude_count": None,
                "would_exclude": [],
            }
        return shadow_record(
            bounded,
            report_date=report_date,
            queue_id=queue_id,
            labor_classifier=labor_classifier,
            topics_path=root / "config" / "topics.yml",
            mode_note=mode_note,
        )
    except Exception as exc:  # shadow mode must never fail the queue
        LOGGER.warning("queue prescreen shadow failed: %s", short_error(str(exc)))
        return {
            "schema_version": 1,
            "mode": "shadow",
            "applied": False,
            "report_date": report_date,
            "queue_id": expected_queue_id,
            "error": short_error(f"{type(exc).__name__}: {exc}"),
            "would_exclude_count": None,
            "would_exclude": [],
        }


def _prescreen_summary(record: dict[str, object] | None) -> dict[str, object] | None:
    if record is None:
        return None
    return {
        "candidate_count": record.get("candidate_count"),
        "would_exclude_count": record.get("would_exclude_count"),
        "error": record.get("error"),
    }


def _initial_health_snapshot_path(root: Path, report_date: str) -> Path:
    return root / "health" / "editorial_queue" / "initial_health" / f"{report_date}.json"


def _write_initial_health_snapshot(
    root: Path, *, report_date: str, queue_id: str, health: RunHealth
) -> None:
    """Freeze the health used to build today's queue under its own report-date path.

    ``health/latest.json`` is overwritten by every later ``collect``/``backfill``
    run (including delayed or manually re-dispatched ones), so the queue's
    ``initial_health_finished_at`` binding cannot be verified against it once
    time passes. This snapshot is written once per queue and is never touched
    by unrelated collection runs, so the finalizer can still verify the exact
    health the queue was built from even if the shared ``latest.json`` moved on.
    """

    JsonlStorage.atomic_write_json(
        _initial_health_snapshot_path(root, report_date),
        {
            "report_date": report_date,
            "queue_id": queue_id,
            "health": health.model_dump(mode="json"),
        },
    )


def _load_bound_initial_health(root: Path, manifest: ChatEditorialQueueManifest) -> RunHealth:
    path = _initial_health_snapshot_path(root, manifest.report_date)
    if not path.exists():
        raise EditorialQueueValidationError("초기 전수 수집 health 스냅샷이 없음")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise EditorialQueueValidationError("초기 전수 수집 health 스냅샷이 유효하지 않음") from exc
    if payload.get("queue_id") != manifest.queue_id:
        raise EditorialQueueValidationError(
            "초기 전수 수집 health 스냅샷이 다른 queue_id에 바인딩됨"
        )
    try:
        health = RunHealth.model_validate(payload.get("health"))
    except ValueError as exc:
        raise EditorialQueueValidationError("초기 전수 수집 health 스냅샷이 유효하지 않음") from exc
    if health.run_finished_at != manifest.initial_health_finished_at:
        raise EditorialQueueValidationError(
            "초기 전수 수집 health 스냅샷이 편집 대기열 생성에 사용된 수집 실행과 일치하지 않음"
        )
    if health.window_start > manifest.report_start or health.window_end < manifest.report_end:
        raise EditorialQueueValidationError(
            "초기 전수 수집 health가 편집 대기열의 보고 구간을 포함하지 않음"
        )
    return health


def _build_adapters(
    settings: Settings,
    storage: JsonlStorage,
    selected: set[str],
) -> list[SourceAdapter]:
    adapters: list[SourceAdapter] = []
    for adapter_type in ALL_ADAPTERS:
        if selected and adapter_type.source not in selected:
            continue
        if adapter_type is HaniAdapter:
            adapters.append(HaniAdapter(settings.hani_max_pages))
        else:
            adapters.append(adapter_type())
    return adapters


def _http_client(settings: Settings, *, allow_robots_copy: bool = True) -> SafeHttpClient:
    """Build the crawler client with the registry's approved robots.txt-absent opt-ins.

    Every HTTP 200 robots.txt is kept in ``data/state/robots_copies.json``. With
    ``allow_robots_copy`` an unreachable robots.txt is judged from a copy no older than six
    hours (2026-11-21 approval). The pre-publication final-state recrawl passes False so
    publication always rests on a robots.txt fetched afresh.
    """

    registry = load_source_registry(settings.root / "config" / "source-registry.yaml")
    copies = RobotsCopyStore(settings.root / "data" / "state" / "robots_copies.json")
    return SafeHttpClient(
        settings,
        robots_absent_allowed_hosts=registry.robots_absent_allowed_hosts(),
        robots_absent_extra_statuses=registry.robots_absent_extra_statuses_by_host(),
        robots_copies=copies if allow_robots_copy else _RecordOnlyRobotsCopies(copies),
    )


class _RecordOnlyRobotsCopies(RobotsCopyStore):
    """Keeps refreshing copies from fresh fetches but never judges from one."""

    def __init__(self, store: RobotsCopyStore) -> None:
        super().__init__(store.path)

    def usable(self, origin: str, *, now: datetime | None = None) -> None:
        return None


def _collect_single_source(
    settings: Settings,
    storage: JsonlStorage,
    classifier: RuleClassifier,
    source: str,
    start: datetime,
    end: datetime,
) -> RunHealth:
    adapters = _build_adapters(settings, storage, {source})
    with _http_client(settings) as http:
        return Collector(
            http=http,
            storage=storage,
            classifier=classifier,
            adapters=adapters,
            max_discovery_children=settings.max_discovery_children,
            max_workers=settings.collect_workers,
            write_health=False,
        ).run(start, end)


def _revalidate_failed_census_sources(
    settings: Settings,
    storage: JsonlStorage,
    classifier: RuleClassifier,
    health: RunHealth,
    *,
    policy: BriefingPolicy,
    max_attempts: int = 2,
    retry_delay_seconds: float = 5.0,
    sleeper: Callable[[float], None] = sleep,
    collect: Callable[[str], RunHealth] | None = None,
) -> RunHealth:
    """Bounded live retry for disability-press census sources that failed at
    queue-creation time.

    ``evaluate_census`` fails closed on the frozen ``initial_health`` snapshot
    bound to the queue, so a single transient error at queue-build time (a
    WAF hiccup, a flaky robots.txt fetch) otherwise blocks that day's
    publication for good -- rebuilding the whole queue is the only recorded
    recovery path, even when the source is reachable again by the time
    finalize actually runs. This retries only the census-required sources
    that failed, live, up to ``max_attempts`` times each, and only ever
    replaces those sources' entries in the health object used for this run's
    census/gate evaluation. The frozen snapshot on disk is never modified,
    and every other source's recorded evidence is passed through unchanged.
    """
    failing = [
        source
        for source in policy.publish_gate.disability_press_census_required
        if (detail := health.sources.get(source)) is None or not detail.success
    ]
    if not failing:
        return health

    collect_source = collect or (
        lambda source: _collect_single_source(
            settings, storage, classifier, source, health.window_start, health.window_end
        )
    )
    sources = dict(health.sources)
    for source in failing:
        for attempt in range(1, max_attempts + 1):
            LOGGER.info(
                "editorial finalize: retrying failed census source=%s attempt=%d/%d",
                source,
                attempt,
                max_attempts,
            )
            retry_health = collect_source(source)
            detail = retry_health.sources.get(source)
            if detail is not None and detail.success:
                LOGGER.info(
                    "editorial finalize: census source=%s recovered on retry %d/%d",
                    source,
                    attempt,
                    max_attempts,
                )
                sources[source] = detail
                break
            if attempt < max_attempts:
                sleeper(retry_delay_seconds)
        else:
            LOGGER.warning(
                "editorial finalize: census source=%s still failing after %d live retries",
                source,
                max_attempts,
            )
    return health.model_copy(update={"sources": sources})


def _known_relevant_seed_discoveries(
    storage: JsonlStorage, *, start: datetime, end: datetime
) -> dict[str, list[ArticleDiscovery]]:
    """Seed the editorial queue's recrawl with already-collected candidate-worthy
    articles, so one a source's listing page no longer surfaces (because it has
    scrolled past the page the recrawl fetches) is still refreshed and offered
    to the editor instead of silently disappearing from the candidate pool.
    """

    seeds: dict[str, list[ArticleDiscovery]] = {}
    for article in storage.iter_articles():
        published = article.published_at or article.first_seen_at
        if not start <= published < end:
            continue
        if article.classification not in (Classification.RELEVANT, Classification.REVIEW):
            continue
        seeds.setdefault(article.source, []).append(
            ArticleDiscovery(
                source=article.source,
                article_id=article.article_id,
                canonical_url=article.canonical_url,
                title=article.title,
                byline=article.byline,
                section=article.section,
                published_at=article.published_at,
                updated_at=article.updated_at,
                summary=article.summary,
                refresh_only=True,
                discovery_route=list(article.discovery_route),
            )
        )
    return seeds


# 편집 대기열을 만들 때 출처가 응답 시간초과(robots.txt 확인 포함)로 실패하면 그 출처의
# 당일 기사가 후보에서 통째로 빠진다. 2026-10-01 프레시안 robots.txt 시간초과로 장애 관련
# 기사 1건이 편집·감사를 거치지 않고 발행됐다(수집 기록상 9월 1일 이후 약 10%가 같은 실패).
# 시간초과만 몇 분 간격으로 다시 시도한다 — robots.txt 판정을 우회하는 것이 아니라 같은 확인을
# 새 클라이언트로 다시 하는 것이며, 403·429·5xx·파싱 불가 등 다른 실패는 재시도하지 않고
# 기존대로 안전하게 중단(fail-closed)한다.
# 예외: 장애언론 census 3곳(briefing-policy.yaml `disability_press_census_required`)은 robots.txt
# 확인 실패(403·415·429·5xx·파싱 불가 등)도 같은 간격·횟수로 다시 확인한다(2026-11-06 사용자 승인).
# 2026-11-03·04 더인디고 robots.txt HTTP 415로 관련 기사 14건이 편집에서 빠졌다. 재시도는
# robots.txt를 새로 받아 허용될 때만 수집하며, 끝내 확인하지 못하면 종전대로 중단하고 보고한다.
# 2026-11-11 동아일보 robots.txt 시간초과는 약 15분 이어져 3분 간격 2회(약 6분) 재시도를 넘겼다
# (앞뒤 정기 수집은 정상). 5분 간격 4회(약 20분)로 늘려 같은 길이의 일시 장애를 덮는다.
DEFAULT_QUEUE_TIMEOUT_RETRY_ROUNDS = 4
DEFAULT_QUEUE_TIMEOUT_RETRY_DELAY_SECONDS = 300.0


def _queue_timeout_retry_rounds() -> int:
    try:
        return max(
            0, int(os.getenv("QUEUE_TIMEOUT_RETRY_ROUNDS", DEFAULT_QUEUE_TIMEOUT_RETRY_ROUNDS))
        )
    except ValueError:
        return DEFAULT_QUEUE_TIMEOUT_RETRY_ROUNDS


def _queue_timeout_retry_delay_seconds() -> float:
    try:
        return max(
            0.0,
            float(
                os.getenv(
                    "QUEUE_TIMEOUT_RETRY_DELAY_SECONDS", DEFAULT_QUEUE_TIMEOUT_RETRY_DELAY_SECONDS
                )
            ),
        )
    except ValueError:
        return DEFAULT_QUEUE_TIMEOUT_RETRY_DELAY_SECONDS


def _is_timed_out_failure(detail: SourceHealth) -> bool:
    return not detail.success and any("timed out" in error for error in detail.errors)


def _timed_out_failed_sources(health: RunHealth) -> list[str]:
    return sorted(
        source for source, detail in health.sources.items() if _is_timed_out_failure(detail)
    )


def _is_robots_unavailable_failure(detail: SourceHealth) -> bool:
    # robots.txt를 확인하지 못한 실패(403·415·429·5xx·파싱 불가 등)다. 대기열에서는 장애언론
    # census 3곳만 몇 분 간격으로 다시 확인하고 나머지는 안전하게 중단하며, 발행 직전에는
    # robots.txt를 새로 확인해 허용될 때만 다시 수집한다(2026-11-03 더인디고 robots.txt
    # HTTP 415로 관련 기사 8건이 편집에서 빠짐).
    return not detail.success and any("robots.txt unavailable" in error for error in detail.errors)


def _rechecked_failed_sources(health: RunHealth) -> list[str]:
    """Sources missing from the queue that finalize re-collects and reports on."""

    return sorted(
        source
        for source, detail in health.sources.items()
        if _is_timed_out_failure(detail) or _is_robots_unavailable_failure(detail)
    )


def _queue_failure_reason(detail: SourceHealth) -> str:
    if _is_timed_out_failure(detail):
        return "응답 시간초과"
    if _is_robots_unavailable_failure(detail):
        return "robots.txt 확인 실패"
    return "수집 오류"


def _collection_notices(health: RunHealth) -> list[str]:
    """Public notice for the briefing body: which outlets never reached the editor.

    A source that failed while the queue was built had none of its window articles
    reviewed, so readers must not read its absence as "this outlet did not report".
    """

    notices: list[str] = []
    for source, detail in sorted(health.sources.items()):
        if detail.success:
            continue
        label = SOURCE_LABELS.get(source, source)
        notices.append(
            f"{label} 기사는 대기열을 만들 때 {_queue_failure_reason(detail)}로 수집되지 않아 이번 "
            "브리핑의 편집·감사 대상에서 빠졌다. 해당 매체가 보도하지 않았다는 뜻은 아니다."
        )
    return notices


def _retry_timed_out_sources(
    health: RunHealth,
    *,
    collect: Callable[[set[str]], RunHealth],
    rounds: int,
    delay_seconds: float,
    sleeper: Callable[[float], None] = sleep,
    robots_retry_sources: frozenset[str] = frozenset(),
) -> tuple[RunHealth, list[str]]:
    """Re-collect only the sources that failed transiently, a few minutes apart.

    Timeouts are retried for every source. A robots.txt check failure is retried only
    for ``robots_retry_sources`` (the disability-press census); each retry fetches
    robots.txt afresh and collects only on a fresh allow, so nothing bypasses it.

    Returns the health with each retried source's latest entry swapped in, plus
    manifest notes: a recovered source is still reported (never silent), and a
    source that keeps failing is flagged as "missing from candidates", not as
    "no articles".
    """

    def retry_reason(source: str, detail: SourceHealth) -> str | None:
        if _is_timed_out_failure(detail):
            return "응답 시간초과"
        if source in robots_retry_sources and _is_robots_unavailable_failure(detail):
            return "robots.txt 확인 실패"
        return None

    pending = {
        source: reason
        for source, detail in sorted(health.sources.items())
        if (reason := retry_reason(source, detail)) is not None
    }
    if not pending or rounds <= 0:
        return health, []
    sources = dict(health.sources)
    finished_at = health.run_finished_at
    notes: list[str] = []
    for round_number in range(1, rounds + 1):
        if not pending:
            break
        LOGGER.info(
            "editorial queue: retrying transiently failed sources=%s round=%d/%d",
            ",".join(pending),
            round_number,
            rounds,
        )
        sleeper(delay_seconds)
        retry_health = collect(set(pending))
        finished_at = max(finished_at, retry_health.run_finished_at)
        still_pending: dict[str, str] = {}
        for source, first_reason in pending.items():
            detail = retry_health.sources.get(source)
            if detail is None:
                still_pending[source] = first_reason
                continue
            sources[source] = detail
            if detail.success:
                notes.append(
                    f"{source}: {first_reason}로 1차 수집이 실패했으나 재시도 {round_number}회차에 "
                    "복구되어 후보에 포함됨"
                )
            elif (reason := retry_reason(source, detail)) is not None:
                still_pending[source] = reason
        pending = still_pending
    for source, reason in pending.items():
        notes.append(
            f"{source}: {reason}가 재시도 {rounds}회 뒤에도 이어져 이 출처의 당일 기사가 "
            "후보에서 빠짐 — 기사 부재가 아님"
        )
    merged = health.model_copy(
        update={
            "sources": sources,
            "run_finished_at": finished_at,
            "all_sources_failed": all(not detail.success for detail in sources.values()),
        }
    )
    return merged, notes


def _late_recovered_source_items(
    health: RunHealth,
    *,
    articles: list[ArticleRecord],
    queue_urls: set[str],
    start: datetime,
    end: datetime,
    is_relevant: Callable[[ArticleRecord], bool],
) -> list[ReportingItem]:
    """Report articles from sources that failed at queue time but later recovered.

    Those sources were absent from the editorial queue, so nothing they published
    in the window was reviewed. Called after a live re-collection of the same
    sources; it never blocks publication, it only keeps the gap visible.
    """

    items: list[ReportingItem] = []
    for source in _rechecked_failed_sources(health):
        missed = sorted(
            (
                article
                for article in articles
                if article.source == source
                and article.canonical_url not in queue_urls
                and article.published_at is not None
                and start <= article.published_at < end
                and is_relevant(article)
            ),
            key=lambda article: article.published_at or start,
        )
        if not missed:
            continue
        titles = " / ".join(article.title[:50] for article in missed[:3])
        more = f" 외 {len(missed) - 3}건" if len(missed) > 3 else ""
        items.append(
            ReportingItem(
                cause=(
                    f"{source}: 대기열 생성 때 {_queue_failure_reason(health.sources[source])}로 "
                    f"빠진 출처의 관련 기사 {len(missed)}건이 편집·감사를 거치지 않음 "
                    f"({titles}{more})"
                ),
                fallback="발행은 진행하되 해당 기사를 보고사항에 남김",
                result="warning",
                next_action="기사 원문을 확인해 필요하면 사후 보완하고 브리핑 정정 이력에 기록",
            )
        )
    return items


def _finalize_late_recovered_items(
    settings: Settings,
    storage: JsonlStorage,
    classifier: RuleClassifier,
    initial_health: RunHealth,
    queue_candidates: list[EditorialCandidate],
    *,
    start: datetime,
    end: datetime,
    collect: Callable[[str], RunHealth] | None = None,
) -> list[ReportingItem]:
    """Surface what a source missed when it failed at queue-build time.

    Covers timeouts and robots.txt check failures. The re-collection fetches
    robots.txt afresh and stops again if it is still unavailable or disallows
    the path, so nothing is collected without a fresh allow. Best effort: one
    live re-collection of each such source, then a report
    of window articles that never reached the editor. A failure here never
    blocks publication; it only means nothing extra is reported.
    """

    failing = _rechecked_failed_sources(initial_health)
    if not failing:
        return []
    collect_source = collect or (
        lambda source: _collect_single_source(
            settings,
            storage,
            classifier,
            source,
            initial_health.window_start,
            initial_health.window_end,
        )
    )
    for source in failing:
        try:
            collect_source(source)
        except Exception as exc:  # best effort: never block the publish gate
            LOGGER.warning("editorial finalize: re-collecting %s failed: %s", source, exc)
    labor_classifier = RuleClassifier(
        settings.root / "config" / "topics.yml", topic="labor_care_poverty"
    )

    def is_relevant(article: ArticleRecord) -> bool:
        if article.classification == Classification.RELEVANT:
            return True
        result = labor_classifier.classify(
            title=article.title, summary=article.summary, section=article.section
        )
        return result.classification == Classification.RELEVANT

    return _late_recovered_source_items(
        initial_health,
        articles=list(storage.iter_articles()),
        queue_urls={candidate.canonical_url for candidate in queue_candidates},
        start=start,
        end=end,
        is_relevant=is_relevant,
    )


def _run_source_failures(health: RunHealth) -> list[str]:
    failures: list[str] = []
    for source, detail in health.sources.items():
        for origin in detail.robots_absent_origins:
            # Not a failure, but never silent: the approved per-source policy read a
            # 404/410 robots.txt as "no robots.txt, no rules" for this origin.
            failures.append(f"{source}: robots.txt 없음(404/410) — 승인된 정책으로 {origin} 수집")
        for origin, fetched_at in detail.robots_copy_origins.items():
            # Also never silent: robots.txt was unreachable and a recent copy decided.
            failures.append(
                f"{source}: robots.txt 응답 없음 — {origin}을 "
                f"{kst_display(fetched_at)} 정상 사본(6시간 이내)으로 판단해 수집"
            )
        if detail.success:
            continue
        message = detail.errors[0] if detail.errors else detail.discovery_status.value
        failures.append(f"{source}: {short_error(message) or '확인 실패'}")
    return failures


def _write_api_preflight_health(root: Path, payload: dict[str, object]) -> None:
    JsonlStorage.atomic_write_json(
        root / "health" / "api_preflight" / "latest.json",
        {**payload, "checked_at": datetime.now(UTC)},
    )


def _publish_to_notion(document: BriefingDocument, root: Path) -> int:
    report_date = document.report_date
    try:
        settings = NotionPublishSettings.from_env()
        with NotionPublisher(settings) as publisher:
            try:
                result = publisher.publish(document)
                publisher.record_report(document, result)
            except Exception as exc:
                try:
                    report_url = publisher.record_failure(report_date, str(exc))
                except Exception as report_exc:
                    LOGGER.error("could not record Notion failure report: %s", report_exc)
                    report_url = None
                write_notion_health(
                    root,
                    report_date=report_date,
                    status="failed",
                    page_url=report_url,
                    error=str(exc),
                )
                raise
        write_notion_health(
            root,
            report_date=report_date,
            status=result.status,
            page_url=result.page_url,
            fingerprint=result.fingerprint,
            version=result.version,
        )
        print(json.dumps(result.__dict__, ensure_ascii=False, indent=2))
        return 0
    except NotionConfigurationError as exc:
        LOGGER.error("%s", exc)
        write_notion_health(
            root,
            report_date=report_date,
            status="configuration_error",
            error=str(exc),
        )
        return 2


def _record_gate_failure(root: Path, gate: PublishGateDecision) -> None:
    """Best-effort report to the private reports data source; never publish a briefing."""

    try:
        settings = NotionPublishSettings.from_reports_env()
    except NotionConfigurationError:
        return
    details = ["publish gate가 최종 발행을 차단함"]
    details.extend(f"치명적 오류: {error}" for error in gate.fatal_errors)
    details.extend(
        (
            f"원인={item.cause}; 대체경로={item.fallback}; 결과={item.result}; "
            f"다음조치={item.next_action}"
        )
        for item in gate.reporting_items
    )
    try:
        with NotionPublisher(settings) as publisher:
            publisher.record_failure(gate.report_date, "\n".join(details))
    except (NotionApiError, httpx.HTTPError):
        LOGGER.exception("could not write publish-gate failure to Notion reports")


def _record_selection_review(
    root: Path,
    *,
    report_date: str,
    articles: list[ArticleRecord],
    plan: EditorialPlan,
    candidates: list[EditorialCandidate],
) -> None:
    """Best-effort: publish the day's full-pool selection-review report to 보고사항.

    This is a supplementary record for editorial oversight, not part of the
    publish gate, so a failure here must never block or fail the day's
    already-successful briefing publication.
    """

    try:
        settings = NotionPublishSettings.from_reports_env()
    except NotionConfigurationError:
        return
    try:
        review = build_selection_review(
            articles=articles,
            plan=plan,
            candidates=candidates,
            topics_path=root / "config" / "topics.yml",
            report_date=report_date,
        )
        with NotionPublisher(settings) as publisher:
            publisher.record_selection_report(review)
    except (NotionApiError, httpx.HTTPError):
        LOGGER.exception("could not write selection-review report to Notion")


def _record_bridge_failure(root: Path, report_date: str, error: str, phase: str) -> None:
    """Best-effort structured failure report for queue/import errors."""

    del root  # The private reporting destination is configured only through secrets/env.
    try:
        settings = NotionPublishSettings.from_reports_env()
    except NotionConfigurationError:
        return
    detail = short_error(error) or "미분류 오류"
    message = "\n".join(
        [
            f"원인={phase} 실패: {detail}",
            "대체경로=동일 날짜의 결정론적 수집·health·대기열 상태를 보존하고 자동 발행을 중단함",
            "결과=최종 Notion 브리핑을 생성하거나 수정하지 않음",
            "다음조치=오류를 해결한 뒤 같은 queue_id 기준으로 편집과 독립 감사를 순서대로 재실행함",
        ]
    )
    try:
        with NotionPublisher(settings) as publisher:
            publisher.record_failure(report_date, message)
    except (NotionApiError, httpx.HTTPError):
        LOGGER.exception("could not write connected-bridge failure to Notion reports")


def _add_report_window_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--date", help="KST report end date YYYY-MM-DD; default today")
    parser.add_argument("--start", help="inclusive ISO-8601 override")
    parser.add_argument("--end", help="exclusive ISO-8601 override")


REPORT_WINDOW_END_HOUR = 5

# 편집 대기열 생성(editorial-queue.yml)의 예약 실행 자체가 GitHub Actions 스케줄 지연으로
# report_end 기준 2시간 이상 늦게 시작하는 사례가 반복 관측됐고, 그 뒤 이어지는 초안·독립 감사
# 사이클도 짧으면 20분, 길면 2시간 이상 걸린다. report_end를 07:00에서 05:00 KST로 2시간
# 당긴 뒤에는 이 지연들의 합이 옛 6시간 상한을 정기적으로 넘겨 발행이 막혔다(2026-09-17·09-18
# 연속 발생). 상한을 8시간으로 늘려 그 여유를 되돌린다.
FINAL_STATE_STALE_REVALIDATION_HOURS = 8

# 발행 직전 최종상태 재검증은 선정 기사 출처를 다시 훑어 진행형 이슈(농성·파업 등)의
# 종료·타결 후속보도를 찾는다. 이때 매체별 본문 확인 건수가 고정값이면, 발행이 늦어질수록
# 그 사이 쌓인 기사에 밀려 정작 필요한 후속보도가 확인 범위 밖으로 나간다. 그런데 결과는
# "후속보도를 찾지 못함(COMPLETE)"으로 기록되므로, "없다"와 "못 봤다"가 구분되지 않는다.
# 경과 시간에 비례해 확인 건수를 늘려 지연과 무관하게 재검증 커버리지를 유지한다.
REVALIDATION_BODY_LIMIT_BASE = 24
REVALIDATION_BODY_LIMIT_PER_HOUR = 12
REVALIDATION_BODY_LIMIT_MAX = 200


def _revalidation_body_limit(*, window_end: datetime, requested_at: datetime) -> int:
    elapsed_hours = max(0.0, (requested_at - window_end).total_seconds() / 3600)
    scaled = REVALIDATION_BODY_LIMIT_BASE + int(elapsed_hours * REVALIDATION_BODY_LIMIT_PER_HOUR)
    return min(scaled, REVALIDATION_BODY_LIMIT_MAX)


# 조사 범위 경계를 07:00에서 05:00 KST로 2시간 당기면서 생기는 1회성 전환일이다.
# 2026-09-15자 발행은 이미 종전 경계(당일 07:00 KST)로 마감됐으므로, 2026-09-16자
# 발행만 2026-09-15 07:00 KST ~ 2026-09-16 05:00 KST(22시간)로 그 공백을 잇는다.
# 그 다음 날짜부터는 평소대로 24시간 창(전날 05:00 ~ 당일 05:00 KST)을 쓴다.
# 이 전환일이 지나면 REPORT_WINDOW_TRANSITION_START도 함께 지워도 된다.
REPORT_WINDOW_TRANSITION_DATE = date(2026, 9, 16)
REPORT_WINDOW_TRANSITION_START_HOUR = 7

# 예약 발행은 KST 화~토 아침에 돈다(예약이 UTC 월~금이라 +9시간이면 화~토가 된다).
# 토요일 발행이 금요일 보도를, 화요일 발행이 월요일 보도를 다루므로 토 05:00 ~ 월 05:00
# KST(토·일 보도)이 어느 창에도 들어가지 않는 48시간 공백이 있었다. 창의 시작을 직전
# 발행일의 경계로 잡아 이 공백을 없앤다. 화요일만 72시간이 되고 나머지 요일은 24시간
# 그대로다. 발행 요일이 바뀌거나 하루를 건너뛰어도 같은 규칙으로 공백이 메워진다.
PUBLICATION_WEEKDAYS = frozenset({1, 2, 3, 4, 5})  # 화~토 (월=0)
PUBLICATION_LOOKBACK_LIMIT_DAYS = 7
# 화~토 요일이어도 실제로 예약 발행이 일어나지 않은 날짜(공휴일 등으로 사용자가 건너뛰기로
# 결정한 날)는 config/publication-calendar.yaml에 둔다. _previous_publication_date가 이
# 날짜를 건너뛰어 그 직전 실제 발행일까지 거슬러 올라가므로, 다음 발행의 창이 자동으로 넓어져
# 빠진 날짜의 보도를 포함한다(예: 9/26을 건너뛴 9/29(화)의 창은 9/25(금) 05:00 KST부터).
PUBLICATION_CALENDAR_FILE = "publication-calendar.yaml"


def _skipped_publication_dates() -> frozenset[date]:
    return load_skipped_publication_dates(project_root() / "config" / PUBLICATION_CALENDAR_FILE)


def _previous_publication_date(date_value: date) -> date:
    skipped = _skipped_publication_dates()
    for offset in range(1, PUBLICATION_LOOKBACK_LIMIT_DAYS + 1):
        candidate = date_value - timedelta(days=offset)
        if candidate.weekday() in PUBLICATION_WEEKDAYS and candidate not in skipped:
            return candidate
    return date_value - timedelta(days=1)


def _report_window(args: argparse.Namespace):
    now_kst = datetime.now(KST)
    date_value = datetime.strptime(args.date, "%Y-%m-%d").date() if args.date else now_kst.date()
    default_end = datetime.combine(
        date_value, time(hour=REPORT_WINDOW_END_HOUR), tzinfo=KST
    ).astimezone(UTC)
    end = parse_datetime(args.end) if args.end else default_end
    if args.start:
        start = parse_datetime(args.start)
    elif date_value == REPORT_WINDOW_TRANSITION_DATE:
        start = datetime.combine(
            date_value - timedelta(days=1),
            time(hour=REPORT_WINDOW_TRANSITION_START_HOUR),
            tzinfo=KST,
        ).astimezone(UTC)
    else:
        start = datetime.combine(
            _previous_publication_date(date_value),
            time(hour=REPORT_WINDOW_END_HOUR),
            tzinfo=KST,
        ).astimezone(UTC)
    assert start is not None and end is not None
    if start >= end:
        raise SystemExit("start must be earlier than end")
    return date_value, start, end


if __name__ == "__main__":
    sys.exit(main())
