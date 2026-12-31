"""편집·감사 지침 문서, 편집 프롬프트, 발행 검증 코드가 같은 규칙 숫자를 말하는지 고정한다.

2026-10-07 다른 세션이 발행 검증의 문장 수 규칙만 바꾸고 지침 문서를 그대로 둔 채 병합해,
지침대로 쓴 초안이 다음 날 거부될 뻔했다. 검증 규칙의 숫자는 코드 상수가 정본이고, 문서와
프롬프트가 그 숫자를 그대로 옮겨 적고 있어야 한다. 규칙을 바꾸면 이 시험이 어긋난 문서를
지목한다.
"""

from __future__ import annotations

import re
from pathlib import Path

from news_topic_monitor.briefing_validation import (
    TONE_MULTI_MAX_SENTENCES,
    TONE_MULTI_MIN_SENTENCES,
    TONE_SINGLE_MAX_SENTENCES,
)
from news_topic_monitor.editorial import (
    MAX_EXCLUSIONS,
    SECTION_MAX_ISSUES,
    EditorialSection,
    _planning_prompt,
)
from news_topic_monitor.labor_subsections import (
    LABOR_SECTION_MAX_ISSUES,
    LABOR_SUBSECTION_MAX_ISSUES,
    LaborSubsection,
)

ROOT = Path(__file__).resolve().parents[1]


def _doc(name: str) -> str:
    # 줄바꿈 위치와 들여쓰기는 규칙이 아니므로 공백을 하나로 모아 비교한다.
    return re.sub(r"\s+", " ", (ROOT / "docs" / name).read_text(encoding="utf-8"))


EDITORIAL = _doc("claude-editorial-instructions.md")
AUDITOR = _doc("claude-auditor-task.md")
PROMPT = re.sub(r"\s+", " ", _planning_prompt())


def _tone_rule() -> str:
    return (
        f"단일 보도 0~{TONE_SINGLE_MAX_SENTENCES}문장, "
        f"복수 보도 {TONE_MULTI_MIN_SENTENCES}~{TONE_MULTI_MAX_SENTENCES}문장"
    )


def test_editorial_instructions_state_the_tone_sentence_limits_of_the_validator() -> None:
    assert _tone_rule() in EDITORIAL


def test_planning_prompt_states_the_tone_sentence_limits_of_the_validator() -> None:
    expected = (
        f"단일 보도면 0~{TONE_SINGLE_MAX_SENTENCES}문장, "
        f"복수 보도면 {TONE_MULTI_MIN_SENTENCES}~{TONE_MULTI_MAX_SENTENCES}문장"
    )
    assert expected in PROMPT


def test_auditor_task_states_the_tone_sentence_limits_of_the_validator() -> None:
    # 검증은 단일 보도의 논조가 비어 있는 것을 허용한다(편집 지침의 "0~1문장").
    expected = (
        f"단일 보도는 비어 있거나 정확히 {TONE_SINGLE_MAX_SENTENCES}문장, "
        f"복수 보도는 {TONE_MULTI_MIN_SENTENCES}~{TONE_MULTI_MAX_SENTENCES}문장"
    )
    assert expected in AUDITOR


def test_editorial_instructions_state_the_section_issue_caps() -> None:
    disability = SECTION_MAX_ISSUES[EditorialSection.DISABILITY]
    opinion = SECTION_MAX_ISSUES[EditorialSection.OPINION]
    assert disability == opinion  # 지침은 두 섹션을 한 문장으로 묶어 말한다.
    assert f"각각 최대 {disability}개 이슈" in EDITORIAL
    assert f"`labor` 섹션(II절)은 최대 {LABOR_SECTION_MAX_ISSUES}개 이슈" in EDITORIAL


def test_editorial_instructions_and_auditor_state_the_labor_subsection_caps() -> None:
    care = LABOR_SUBSECTION_MAX_ISSUES[LaborSubsection.CARE]
    poverty = LABOR_SUBSECTION_MAX_ISSUES[LaborSubsection.POVERTY]
    minority = LABOR_SUBSECTION_MAX_ISSUES[LaborSubsection.MINORITY]
    labor = LABOR_SUBSECTION_MAX_ISSUES[LaborSubsection.LABOR]
    total = LABOR_SECTION_MAX_ISSUES
    assert (
        f"돌봄(`care`) 0~{care}개, 빈곤(`poverty`) 0~{poverty}개, "
        f"소수자(`minority`) 0~{minority}개, 노동(`labor`) 0~{labor}개, II절 전체 0~{total}개"
    ) in EDITORIAL
    assert (
        f"(돌봄 ≤{care}, 빈곤 ≤{poverty}, 소수자 ≤{minority}, 노동 ≤{labor}, 전체 ≤{total})"
    ) in AUDITOR


def test_planning_prompt_states_the_labor_subsection_caps() -> None:
    care = LABOR_SUBSECTION_MAX_ISSUES[LaborSubsection.CARE]
    poverty = LABOR_SUBSECTION_MAX_ISSUES[LaborSubsection.POVERTY]
    minority = LABOR_SUBSECTION_MAX_ISSUES[LaborSubsection.MINORITY]
    labor = LABOR_SUBSECTION_MAX_ISSUES[LaborSubsection.LABOR]
    assert (
        f"돌봄 {care}개·빈곤 {poverty}개·소수자 {minority}개·노동 {labor}개, "
        f"labor 전체 {LABOR_SECTION_MAX_ISSUES}개"
    ) in PROMPT


def test_exclusion_cap_matches_the_instructions_and_the_prompt() -> None:
    assert f"exclusions는 최대 {MAX_EXCLUSIONS}개" in EDITORIAL
    assert f"최대 {MAX_EXCLUSIONS}개까지 기록한다" in PROMPT


def test_editorial_instructions_state_the_queue_lead_preview_length() -> None:
    from news_topic_monitor.notion_publish import QUEUE_LEAD_PREVIEW_CHARS

    assert f"읽기=앞부분({QUEUE_LEAD_PREVIEW_CHARS}자)" in EDITORIAL
    assert f"앞 {QUEUE_LEAD_PREVIEW_CHARS}자" in EDITORIAL
    assert "직전 발행 브리핑 이슈" in EDITORIAL


def test_auditor_task_states_the_targeted_reading_scope() -> None:
    from news_topic_monitor.notion_publish import QUEUE_LEAD_PREVIEW_CHARS

    assert "## 읽기 범위" in (ROOT / "docs" / "claude-auditor-task.md").read_text(encoding="utf-8")
    assert f"앞 {QUEUE_LEAD_PREVIEW_CHARS}자" in AUDITOR
    assert "직전 발행 브리핑 이슈" in AUDITOR
    assert '"읽기 범위"' in _doc("subagent-rules.md")


def test_instructions_state_that_non_text_elements_need_text_evidence() -> None:
    assert (
        "비텍스트 요소(도표·그래프·사진·영상)는 `evidence_text`에서 확인될 때만 쓴다" in EDITORIAL
    )
    assert "비텍스트 요소 점검(`warning`)" in AUDITOR
    assert "fatal`이 아니다" in AUDITOR


def test_subagents_read_the_small_rules_document_not_the_whole_routine() -> None:
    routine = _doc("daily-routine.md")
    rules = _doc("subagent-rules.md")

    # 에이전트 프롬프트 템플릿은 daily-routine.md 전체가 아니라 subagent-rules.md를 읽게 한다.
    for template in routine.split("```")[1::2]:
        if "report_date={report_date}" in template:
            assert "docs/subagent-rules.md" in template
            assert "docs/daily-routine.md" not in template
    # 에이전트에게 필요 없는 절차(재시도·발행·보고)는 에이전트용 문서에 들어가지 않는다.
    for heading in ("### 5단계", "## 보고 원칙", "### 4단계"):
        assert heading not in rules
    assert len(rules) < len(routine)


def test_submission_checks_use_rows_query_and_the_preflight_script() -> None:
    rules = _doc("subagent-rules.md")
    assert 'mode: "rows"' in rules and "전체를 다시 가져오지 않고" in rules
    assert "scripts/draft_grounding_check.py" in EDITORIAL and "--preflight" in EDITORIAL
    assert "scripts/draft_grounding_check.py" in AUDITOR and "기계 점검 먼저" in AUDITOR
    assert "figure" in EDITORIAL and "의미·귀속·논조" in AUDITOR


def test_subagent_rules_ban_delete_commands_and_routine_reports_stalls() -> None:
    rules = _doc("subagent-rules.md")
    assert "삭제 명령(`rm`" in rules and "덮어" in rules
    routine = _doc("daily-routine.md")
    assert "STALLS_DETECTED" in routine and "STALL" in routine
    assert "STALL" in _doc("operations.md")


def test_routine_fixes_kst_date_by_command_and_reports_unpublished_runs() -> None:
    # 2026-11-06 예약이 UTC 날짜를 report_date로 잡아 조용히 끝난 사례의 재발 방지 규칙.
    routine = _doc("daily-routine.md")
    stage0 = routine.split("### 0단계", 1)[1].split("### 1단계", 1)[0]
    assert "TZ=Asia/Seoul date +%F" in stage0 and "TZ=Asia/Seoul date +%A" in stage0
    report = routine.split("## 보고 원칙", 1)[1]
    assert "- (g)" in report and "발행하지 않고" in report


def test_issue_placement_layers_are_shared_by_editor_and_auditor() -> None:
    # 2026-11-07 사용자 결정: 주간과 같은 층위 배치, 같은 층위 안에서는 비중 순.
    editorial = _doc("claude-editorial-instructions.md")
    assert "이슈 배치 기준" in editorial
    assert "같은 층위 안에서는 비중" in editorial
    assert "인사 소식(기관장 임명 등)은 맨 뒤" in editorial
    assert "이슈 배치 기준" in _doc("claude-auditor-task.md")


def test_presidential_disability_items_are_shared_by_editor_auditor_and_prompt() -> None:
    # 2026-12-31 사용자 결정: 대통령의 장애 관련 행보는 사소해 보여도 싣는다.
    assert "대통령의 장애 관련 행보는 사소해 보여도 싣는다" in _doc(
        "claude-editorial-instructions.md"
    )
    assert "대통령(부부 동행 포함)의 장애인·장애 의제 관련" in _doc("claude-auditor-task.md")
    assert "대통령의 장애 관련" in _planning_prompt()
