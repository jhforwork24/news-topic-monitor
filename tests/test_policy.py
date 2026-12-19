from pathlib import Path

from news_topic_monitor.policy import (
    load_briefing_policy,
    load_source_registry,
    validate_policy_contract,
)


def test_stable_policy_files_define_exact_census_and_reverse_search_sets() -> None:
    root = Path(__file__).parents[1]
    registry = load_source_registry(root / "config" / "source-registry.yaml")
    policy = load_briefing_policy(root / "config" / "briefing-policy.yaml")
    validate_policy_contract(registry, policy)

    assert policy.publication.owner == "claude_editorial_bridge"
    assert policy.publish_gate.disability_press_census_required == [
        "beminor",
        "ablenews",
        "theindigo",
    ]
    assert len(policy.publish_gate.designated_reverse_search_required) == 10
    assert all(
        registry.sources[source].tier == "designated_reverse_search"
        for source in policy.publish_gate.designated_reverse_search_required
    )
    assert registry.gap_detectors["naver_api_hub"].original_validation_replacement is False


def test_no_source_currently_opts_into_reading_an_absent_robots_file_as_allow_all() -> None:
    root = Path(__file__).parents[1]
    registry = load_source_registry(root / "config" / "source-registry.yaml")
    opted_in = {
        source
        for source, policy in registry.sources.items()
        if policy.robots_absent_policy == "allow_if_absent"
    }
    # 참세상은 2026-10-07 robots.txt를 게시해 opt-in을 철회했다. 새 opt-in은 사용자 승인이 먼저다.
    assert opted_in == set()
    assert registry.robots_absent_allowed_hosts() == frozenset()


def test_only_theindigo_reads_a_415_robots_answer_as_absent() -> None:
    root = Path(__file__).parents[1]
    registry = load_source_registry(root / "config" / "source-registry.yaml")
    assert registry.robots_absent_extra_statuses_by_host() == {
        "theindigo.co.kr": frozenset({415}),
        "www.theindigo.co.kr": frozenset({415}),
    }
