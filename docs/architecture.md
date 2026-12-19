# 시스템 구조

## 설계 원칙

이 시스템의 목적은 장애인권 의제가 보수·자유주의 언론의 편집 과정에서 어떻게 가시화되거나
비가시화되는지 지속적으로 추적할 수 있는 최소한의 독립적 자료 기반을 만드는 데 있다. 상업적
플랫폼의 유료 API나 개인 PC 상시 실행에 종속되지 않으면서도, 언론사 통제권과 저작권을 침해하지
않도록 공개 발견 경로·robots.txt·메타데이터만을 사용한다.

```mermaid
flowchart LR
    A["GitHub Actions 예약/수동 실행"] --> B["출처별 공식 RSS·사이트맵·목록"]
    B --> C["robots.txt 실패 폐쇄 HTTP 계층"]
    C --> D["출처 어댑터: URL·제목·날짜·공개요약"]
    D --> E["1차 규칙 판별: 제목·요약·섹션"]
    E -->|"candidate 미만"| G["메타데이터 저장"]
    E -->|"candidate 이상"| F["robots 재확인 후 본문 일시 처리"]
    F --> H["2차 규칙 판별·본문 해시"]
    H --> I["원문·HTML 즉시 폐기"]
    I --> G
    G --> J["JSONL 메타데이터·provenance"]
    J --> K["공식목록 census·Naver gap detection"]
    K --> R["private Notion 구조화 대기열·queue_id"]
    R --> M["연결형 Claude 판별·초안"]
    M --> N["별도 연결형 Claude 독립 감사"]
    N --> O["진행형 사건 final-state 재수집"]
    O --> P["machine-checkable publish gate"]
    P -->|"PASS"| L["Notion 단일 writer 발행"]
    P -->|"BLOCK"| Q["브리핑 보고사항"]
```

## 모듈 책임

- `settings.py`: 공개 연락처 검증, User-Agent와 보수적 네트워크 기본값 구성
- `http.py`: origin별 robots 캐시, 실패 폐쇄, 직렬 속도 제한, 제한시간·재시도,
  `Retry-After`, 리다이렉트 재검사
- `adapters/`: 출처별 발견 URL, RSS/XML/HTML 파싱, 본문 추출 계약
- `classifier.py`: `topics.yml` 로딩, 필드 가중치·조합·제외 문맥·임계값 계산,
  선택적 의미판별 인터페이스
- `pipeline.py`: 출처 격리, 시간창 필터, 1·2차 판별, 본문 폐기, health 집계
- `policy.py`: `source-registry.yaml`과 `briefing-policy.yaml` 스키마 검증
- `gap_detection.py`: Naver API Hub 원문 URL을 결정론적 수집 URL 집합과 대조한 잠재 누락 탐지,
  지정 10개 매체 역검색 상태 기록
- `final_state.py`: 진행형 사건의 발행 직전 공식 출처 재수집 결과 비교
- `labor_subsections.py`: II절 하위 주제(돌봄·빈곤·소수자·노동) 순서·상한·용어 분류
- `assurance.py`: evidence manifest, 장애언론 census, publish gate 판정
- `chat_bridge.py`: 대기열·초안·감사의 고정 스키마, SHA-256 queue binding, 제출 순서와 후보 ID 검증
- `previous_briefing.py`: 직전 발행 브리핑(`reports/briefings/`)의 이슈 제목만 읽어 매니페스트 참고 목록으로 쓴다(기사 본문 없음)
- `scripts/draft_grounding_check.py`: 편집 초안의 수치·직함·기관명·인용을 근거 후보와 기계 대조하고 `--preflight`로 finalize와 같은 스키마·계획·문형 검증(`briefing_validation.issue_text_errors`, `editorial.validate_external_plan`)을 제출 전에 돌린다(출력에 기사 본문 없음, 힌트이며 판정이 아니다)
- `storage.py`: 멱등 JSONL upsert, 수집 실행 단위 배치 flush, review 동기화,
  state·health 원자적 쓰기
- `reporting.py`: 05:00 KST 반개방 구간 보고서와 출처 장애 표시
- `briefing.py`: I~II 절 선정, 결과가 있을 때만 III절 칼럼 선정, 이슈 연결 칼럼 역검색,
  동일 주제 이전 보도 선정(사안 특정어·전환점·상세성 기준, 장애·노동 이력 분리)
- `notion_publish.py`: private 구조화 대기열 export/import, exact title/date 멱등 최종 발행,
  관리 표식 충돌 방지, 발행 health
- `sources.py`: 14개 출처명과 종합·노동대안·장애언론 매체군, 섹션별 지정매체 집합 정의
- `cli.py`: collect, backfill, report, briefing, publish-notion 명령

## robots.txt와 요청 흐름

모든 origin은 첫 요청 전에 `scheme://host/robots.txt`를 같은 정직한 User-Agent로 받는다.
200 응답을 파싱할 수 있을 때만 대상 URL을 평가한다. 연결 오류, 4xx/5xx, 과도한 리다이렉트,
cross-origin robots 리다이렉트는 모두 `unavailable`이며 대상 URL을 요청하지 않는다.
예외는 source-registry에서 `robots_absent_policy: allow_if_absent`로 승인된 host의 404/410
하나뿐이다(현재 승인된 출처 없음). 추가로 `robots_absent_extra_statuses: [415]`를 둔 host(더인디고, 2026-12-19 승인)의 415도 같은 판정이다. 이때 robots 판정은 `absent_allowed`이고 health `robots_absent_origins`에 기록된다.

기사 페이지 리다이렉트는 자동 추적하지 않는다. 각 `Location`을 절대 URL로 바꾼 뒤 새 URL의
origin별 robots를 다시 평가한다. 이로써 최초 URL만 허용되고 최종 경로가 금지된 경우의 우회를
막는다.

## 출처 어댑터

각 어댑터는 `SourceAdapter`를 구현한다.

1. `initial_discovery_urls(start, end)`가 공식 발견 경로를 반환한다.
2. `parse_discovery(content, url)`가 `ArticleDiscovery`와 검증된 동일 계열 child sitemap을 반환한다.
3. `extract_body(html, url)`가 fixture 계약과 live smoke로 검증되어야 하는 본문 영역만 임시
   텍스트로 변환한다.

파서 예외는 출처 경계 밖으로 전파되지 않는다. 발견 경로가 둘 이상이면 성공한 경로는 계속
처리하고 실패 경로는 health에 남긴다. 해당 출처의 모든 발견 경로가 실패해야 출처 실패로 본다.
모든 선택 출처가 실패한 경우에만 프로세스가 실패 코드로 종료된다.

한겨레는 최신기사 페이지를 새 페이지부터 순서대로 확인하며, 페이지에서 조사 시작시각보다 오래된
발행시각에 도달하면 이후 페이지 요청을 중단한다. `HANI_MAX_PAGES`는 구조 오류나 무한 순회를 막는
추가 상한이다.

XML 기반 매체는 공용 `XmlSyndicationAdapter` 계약을 재사용하되 출처별 모듈이 공식 URL,
허용 host와 live 검증 선택자를 독립적으로 선언한다. 더인디고는 본문 필드를 요청하지 않는
WordPress REST 어댑터를 사용한다. 참세상은 공식 전체기사 목록 HTML을 최신순으로 읽고, 조사 시작 이전 기사가 나오면 다음 쪽을 요청하지 않는다(한겨레와 같은 `date_ordered_list_prefix` 계약).

KBS·MBC·SBS·JTBC 방송 4사는 한때 별도 방송 어댑터로 수집했으나, 뉴스9·8시 뉴스·뉴스룸·
뉴스데스크 같은 특정 프로그램 단위로 장애 보도를 정확히 추릴 방법이 없어 프로젝트에서
완전히 제거되었다. 방송사 뉴스 사이트는 프로그램 태그 없이 전체 기사를 발행하고, MBC의
YouTube 업로드도 여러 프로그램이 섞여 있어 신뢰할 수 있는 자동 필터를 만들 수 없었다.

## 판별 모델

`config/topics.yml`은 여러 주제를 담을 수 있고 현재 `disability_rights`를 기본으로 한다. 각
일치어 점수에 title 1.5, summary 1.0, section 0.6, body 1.0의 기본 필드 가중치를 곱한다.
조합 규칙은 같은 필드 안에서 필요한 단어가 모두 나타날 때 가산한다.

`장애`는 낮은 모호어 점수만 가진다. 서버·통신·시스템 장애 등 제외어가 일치하고 3점 이상의
강한 장애인 관련 표현이 없으면 최종 점수를 review 임계값 미만으로 제한한다. 강한 문맥과 제외
문맥이 함께 있으면 둘 다 기록하고 전체 점수로 판단한다. 모든 판정에는 사람이 읽을 수 있는
근거가 붙는다.

`SemanticClassifier`는 유료 의미판별기를 위한 추상 경계이다. 현재 기본
`DisabledSemanticClassifier`는 입력을 그대로 반환하며 네트워크를 사용하지 않는다. 향후
구현도 review 기사만 정제하도록 제한하고, 원문 보관 금지와 사용자 사전 승인을 지켜야 한다.

## 브리핑과 노션 발행

브리핑은 저장 메타데이터의 실제 발행시각으로 05:00 KST 반개방 구간을 다시 계산한다(2026-09-16자
발행만 전날 07:00 KST부터 당일 05:00 KST까지의 전환 구간을 쓴다). 구간의 시작은 직전 발행일의
05:00 KST 경계다. 예약 발행이 KST 화~토라 월요일 아침 발행이 없으므로, 화요일 구간만 토요일
경계까지 내려가 72시간이 되고(토·일 보도 포함) 나머지 요일은 24시간이다. 창이 길어진 날에는
후보·본문 확인 상한도 창 길이에 비례해 올라가지만 섹션별 이슈 상한은 그대로여서, 늘어난 후보
가운데 무엇을 싣느냐만 편집·감사 단계가 판단한다. I절은
`relevant` 자동확정 기사만 발행하고 `review` 기사는 사람 검토 목록에만 남긴다. I절은
상위 10개 검토군을 먼저 고정하고 단순 홍보·모집·의전성 보도를 제외하며 빈자리를 차순위로
채우지 않는다. CRPD 20주년 행사는 연간 핵심의제로 보아 예외적으로 최하단에 둔다. II절은 별도
`labor_care_poverty` 규칙의 `relevant` 기사만 사용하고 사진·화보·연예·스포츠 보도를 제외한다.
II절은 돌봄(0~4) → 빈곤(0~3) → 노동(0~3) 순으로 배치하고 전체는 0~7개이며, 상한은 최대치일
뿐이라 0개 발행도 허용한다(`labor_subsections.py`, `editorial._labor_subsection_errors`).
III절은 3개 지정 칼럼, 8개 종합매체의 장애 관련 칼럼, 비마이너 오피니언 섹션 전체(주제 무관,
제외 불가)만 선정하며, 결과가 없으면 절 자체를
생략한다. 생성 문서는 형식·문장·분류 검증을 통과해야만 노션 발행 단계로 진행한다.

각 이슈에는 동일 주제의 이전 보도를 0~5건 날짜순으로 붙인다. 후보는 공유 개념어 기준을 통과하고,
그 이력 풀에서 드물게 나오는 사안 특정어(앵커, 풀의 1% 이하 빈도)를 하나 이상 공유하거나
흔하지 않은 공유어가 3개 이상이어야 한다. '발달장애'·'최중증'처럼 많은 기사에 붙는 말이나
교섭·사고·통계 절차어만 겹친 보도는 제외한다. 순위는 앵커 수, 전환점·종합 보도 표지(판결·
폐원·타결, 단독·기획 등), 최초 보도 여부, 상세성(본문 검증·지정매체·요약 길이) 순으로 반영하며
하루에 1건만 남긴다. II절 이슈는 저장된 장애 판정 대신 노동 분류기로 고른 이력에서 찾는다.
노동 분류기가 거르는 노동시간·특례·사회적 대화 보도(52시간·근로시간·특별연장근로·노동특례·
근로기준법·사회적 대화·경사노위·노동계)는 이력 풀 전용 보조어로 함께 넣는다(`config/topics.yml`은
수집 판정에도 쓰여 바꾸지 않는다). 이전 보도 매칭에 한해 요약 속 법률명('…법', 3자 이상, '현행법'·
'특별법' 같은 일반어 제외)도 토큰으로 읽고, 개명·표기 차이(메가특구법→초광역특구법, 주52시간제→
주52시간)는 하나로 모은다. 클러스터링 토큰은 바꾸지 않는다(2026-10-27 초광역특구법 0건 사례).
풀의 1%를 넘게 집중 보도된 사안명은 단독 근거가 되지 못하므로 고정 고유명 목록에 올린다.
현재 이슈 기사 제목에 광역 시·도(서울·경기·충북 등)가 나오면 이전 보도도 같은 지역으로 한정한다. 후보 제목이 다른 지역만 내세우면 제외하고, 지역이 없는 전국 단위 보도는 남긴다. 지역은 제목에서만 읽으며 수집 기사로 직위를 확인한 광역단체장 이름(오세훈·추미애·박찬대)도 해당 지역으로 읽는다. '경기 침체'·'서울중앙지법' 같은 비행정구역 표기는 지역으로 보지 않는다(2026-11-11 경기도 권리중심공공일자리 이슈에 서울·충북 보도가 붙은 사례).
CRPD 조항 연결, 단체 공식입장 원문 확인,
현행법/발의안 구분, 정책연구자료 매핑은 매주 새로 확인해야 하는 자료라 일간 파이프라인에서는
다루지 않고 주간 브리핑에서 수행한다. 서로 다른 매체가 2개 이상 포함된 이슈의 논조 비교는
후보의 `evidence_text`(본문이 확보된 경우 요약이 아니라 실제 본문)를 근거로 최소 2가지
관찰 가능한 요소를 비교하도록 편집·감사 지침에 명시돼 있으며, 매체 진영(보수·진보·전문지)은
실제 텍스트를 읽고 확인한 차이를 묶어 설명하는 용도로만 허용하고 본문을 읽지 않은 채 매체
성향만으로 논조를 추정하면 독립 감사에서 fatal로 판정한다.

노션 발행은 같은 날짜에 이미 브리핑이 있으면 새 페이지를 만들지 않는 날짜 단위 멱등성을
적용한다. `editorial-finalize.yml`만 production 예약 writer다. 연결된 Claude 편집자와 감사자는
private `대기열 초안 감사 등` data source(`NOTION_QUEUE_DATA_SOURCE_ID`)에 구조화 초안·감사만
쓰며 최종 브리핑을 발행하지 않는다. 대기열·초안·감사는 고빈도 기계 판독용 staging 데이터이므로
`브리핑 보고사항` data source(`NOTION_REPORTS_DATA_SOURCE_ID`)와는 분리되어 있으며, 후자는 발행
성공·실패 등 특이 보고사항 전용이다. 이전 `editorial-publish.yml`은 유료 API 수동 fallback,
`publish-notion.yml`은 결정론적 수동 fallback으로 예약이 없다. 브리핑에서 배제한 편집·분류·출처
점검 사항과 gate의 degraded·차단 사유는 보고사항에 기록한다. 토큰은 secret으로만 받고
로그·health에 기록하지 않는다.

대기열 후보는 상한(기본 180개) 안에서 고정 칼럼·감시 기관 인사를 먼저 앉히고, 규칙상 장애 또는 빈곤·돌봄·소수자·노동 관련(relevant·review) 후보를 매체별로 고르게 배정한 뒤, 남는 자리만 나머지 후보로 채운다(매체 안에서는 최신순). 장애언론 3곳(비마이너·에이블뉴스·더인디고)과 노동 전문매체 2곳(매일노동뉴스·참세상) 기사는 규칙 판정과 무관하게 관련 후보로 본다. 관련 후보는 상한 때문에 잘리지 않으며, 상한을 넘는 날에는 대기열이 그만큼 커진다(편집 입력 보호를 위해 360개까지, 넘으면 경고 로그). 최신순만으로 배정하던 2026-11-12에는 경향·한겨레의 염전업주 실형 기사가 같은 매체의 무관 기사에 밀려 상한 밖으로 빠졌다. 대기열을 다시 만드는 모든 경로(대기열 생성·Notion 발행·사전선별 그림자)는 같은 우선순위 판정을 써서 queue_id가 재현되게 한다.
대기열 후보의 정규화 JSON 전체를 SHA-256으로 계산한 `queue_id`를 매니페스트와 각 묶음에 넣는다.
finalizer는 같은 날짜의 매니페스트·초안·감사 활성 페이지가 각각 정확히 1개인지, queue_id와
draft_id가 연결되는지, 감사 제출이 초안보다 늦고 초안이 대기열보다 늦은지, 선정·제외·감사 ID가
실제 후보 집합 안에 있는지 검사한다. 연결형 모델 출력은 이 검사를 통과하기 전까지 신뢰하지 않는다.

대기열 생성에 사용한 전수 수집 health는 `health/editorial_queue/initial_health/YYYY-MM-DD.json`에
queue_id와 함께 고정 스냅샷으로 남긴다. `health/latest.json`은 이후의 정기 collect·backfill
실행(지연·재시도·수동 재실행 포함)마다 계속 덮어써지므로 대기열 바인딩 검증에 다시 쓰지 않는다.
finalizer는 이 날짜별 스냅샷을 로드해 queue_id와 `initial_health_finished_at`이 매니페스트와
일치하는지 확인한다.

## 저장과 멱등성

`evidence/YYYY-MM-DD.json`은 기사 본문을 제외하고 기사별 `canonical_url`, `title`, `outlet`,
`reporter`, `published_at`, `modified_at`, `discovered_at`, `last_checked_at`, `discovery_route`,
`full_body_status`, `body_hash`, `verification_grade(A-D)`, `issue_id`,
`primary_source_validation`을 기록한다. 같은 파일에 장애언론 census, Naver gap detection,
지정매체 reverse-search, final-state 결과도 함께 둬 최종 gate 판단을 재현할 수 있게 한다.
독립 검색 결과 중 등록 출처의 원문 URL이 결정론적 수집 집합에 없으면 `potential_gaps`로 남긴다.
검색 결과의 URL은 수집기의 정규화 URL과 스킴·`www.`·꼬리 번호가 달라도 같은 기사일 수 있으므로,
스킴·`www.`를 무시한 URL이 같거나 같은 출처에서 제목(공백·따옴표·말줄임표 무시)이 같으면 수집된
것으로 본다. 2026-10-15~27 `잠재 누락` 7건 중 6건이 이미 저장된 기사의 URL 표기 차이였다
(오마이뉴스 5건·동아일보 1건; 조선일보 1건만 실제 미수집).
장애언론 3곳의 potential gap은 census COMPLETE와 모순되므로 gate를 차단하고, 다른 출처의 gap은
명시적 경고와 다음 조치로 보고한다.

검증등급 A는 공식 원문 본문과 해시를 확보한 경우, B는 공식 메타데이터만 확인한 경우, C는
독립 검색 색인에서만 발견한 경우, D는 검증할 수 없는 경우다. C·D는 핵심기사와 논조 분석의
근거가 될 수 없다. 정책·법률·통계의 별도 원자료 확인이 필요한 경우
`primary_source_validation=pending`으로 남기고 확인 전에는 `verified`로 올리지 않는다. 독립 GPT
감사는 evidence에 없거나 원자료 확인 상태가 없는 법률·통계 주장을 초안이 새로 덧붙이면 fatal로
판정한다.

저장키 우선순위는 정규화 canonical URL, `source + article_id`,
`source + title + published_at` SHA-256이다. URL에서 fragment와 알려진 추적 파라미터를 제거하고
query를 정렬한다. 같은 기사를 다시 보면 새 행을 추가하지 않고 `last_seen_at`과 변경된 판별·
메타데이터만 갱신한다(일반 수집은 변경이 없으면 `last_seen_at`을 24시간에 한 번만 갱신해 쓰기를
줄인다. `docs/operations.md` "저장량과 보존"). write는 같은 디렉터리 임시파일을 만든 뒤 `os.replace`하여 원자적으로
교체한다.

`ArticleStorage` 추상 클래스와 `JsonlStorage` 구현을 분리했다. D1 등으로 이전할 때에는 다음
계약만 구현하면 파이프라인과 보고서를 유지할 수 있다.

- `upsert(ArticleRecord) -> StoreResult`
- `iter_articles() -> Iterable[ArticleRecord]`
- `contains(source, canonical_url) -> bool`

D1에서는 canonical URL 해시를 primary key로, `published_at`, `source`, `classification`을
index로 두고 기존 JSONL을 순차 import한다. import 전후 출처별·날짜별 건수와 key checksum을
대조하고, 완전 전환 전에는 JSONL을 읽기 전용 보존본으로 유지한다.

## 시간과 실행 복구

내부 값은 모두 UTC timezone-aware datetime이며 구간은 `[start, end)`이다. 보고만
Asia/Seoul로 변환한다. 일간(화~토)은 05:10 명목의 private 대기열 생성(GitHub 지연으로 실제 발동은 대개 07:55~08:50이며, 07:35 루틴이 대기열이 없으면 직접 실행함), 05:20 백필, 06:17 최종 사전 수집,
07:35 연결형 예약 루틴 시작(독립 편집 서브에이전트, 독립 감사 서브에이전트, fatal 처리, 최종 발행
워크플로 실행, 발행 확인 순)으로 진행하며, final-state·gate·최종 발행은 감사 직후 루틴이 실행하는
`editorial-finalize`가 맡는다. 09:02 결정론적 보고는 매일 실행하고, 12:34 finalize 예약은 루틴이
작동하지 않았을 때를 위한 예비 안전망이며, 그날 브리핑이 이미 있으면 무동작 종료한다. 별도의 감독 단계는 두지 않는다. 대기열 생성의 cron
분값(10분)은 GitHub의 매시 정각 부근 예약 트리거 지연을 피하기 위해 정각에서 의도적으로 떨어뜨린
값이다. GitHub 데이터 작성 작업은 같은 concurrency
그룹으로 직렬화한다. 3시간 수집이 최근 6시간을 겹쳐 보고
일일 백필이 48시간을 다시 확인하므로, 예약 지연·한 차례 누락·발행시각 수정은 다음 실행에서
회복될 수 있다. 최종 작업의 48시간 재발견은 공식 목록 전체를 확인한다. 규칙 후보 본문은 모두
확인하고, 그 밖의 일반 기사 본문은 매체별 최신 24건까지 추가 확인한다. GPT 초안·독립 감사가
끝난 뒤에는 선정 출처를 별도 재수집하며, 이 사후 health의 시작시각이 초안 완료시각보다 빠르면
final-state를 실패로 판정한다. 단계별 소요시간은 `health/editorial/latest.json`에 기록한다.
