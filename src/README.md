# Jira Migration Tool
**Jira 8.x → 9.x REST API 기반 마이그레이션**

구 Jira(`https://jira.11stcorp.com/projects/GIFTICON`) →
신 Jira(`https://jira.skplanet.com/projects/GIFTICON11`)

---

## 마이그레이션 범위

| 항목 | 지원 여부 |
|------|----------|
| 이슈 제목 / 본문 | ✅ (Wiki Markup → ADF 자동 변환) |
| 댓글 | ✅ |
| 첨부파일 | ✅ |
| 이슈 링크 (Blocks, Relates, etc.) | ✅ (Pass 2) |
| Epic → Story 관계 | ✅ (Pass 2) |
| 부모 → Sub-task 관계 | ✅ (Pass 2) |
| Sprint 이름 메타 저장 | ✅ (저장됨, 직접 할당은 Board API 필요) |
| 변경 이력 (Changelog) | ✅ (저장 옵션, import 미지원) |
| 커스텀 필드 | ✅ (이름 기반 자동 매핑) |
| 사용자 매핑 | ✅ (username → accountId 자동 조회) |

---

## 프로젝트 구조

```
jira_migration/
├── src/jira_migration/
│   ├── __init__.py
│   ├── __main__.py       # python -m jira_migration 진입점
│   ├── config.py         # 환경변수 설정, 세션, 로거
│   ├── exporter.py       # 구 Jira → 로컬 저장
│   ├── importer.py       # 로컬 → 신 Jira (2-Pass)
│   ├── transformer.py    # 필드 변환, Wiki→ADF, 사용자/필드 매핑
│   ├── io_utils.py       # 파일 I/O, 첨부파일 다운로드/업로드
│   └── run.py            # CLI 진입점 (대화형 + argparse)
├── .env.example
└── pyproject.toml
```

---

## 설치

```bash
# Python 3.11+ 필요
pip install requests tqdm

# 또는 패키지로 설치
pip install -e .
```

---

## 사용법

### 1. 환경변수 설정

```bash
cp .env.example .env
# .env 파일을 편집하여 계정 정보 입력

# 환경변수 로드
export $(grep -v '^#' .env | xargs)
```

### 2. 실행

```bash
# 대화형 모드 (권장, 처음 사용 시)
python -m jira_migration

# Export만 (구 Jira → 로컬)
python -m jira_migration export

# Import만 (로컬 → 신 Jira, 2-Pass)
python -m jira_migration import

# Export + Import 한번에
python -m jira_migration migrate

# 특정 이슈 타입만 export
python -m jira_migration export --jql "AND issuetype = Story"

# 변경이력 포함 export
python -m jira_migration export --include-history

# 병렬 워커 조절
python -m jira_migration migrate --workers 4

# 이미 import된 이슈 강제 재생성
python -m jira_migration import --force-update
```

---

## 2-Pass Import 흐름

```
Pass 1 ─ 이슈 생성
  ├─ issue.json 로드
  ├─ Wiki Markup → ADF 변환
  ├─ 사용자/필드 매핑 적용
  ├─ POST /rest/api/2/issue
  ├─ 첨부파일 업로드
  └─ key_map 저장 (GIFTICON-123 → GIFTICON11-456)

Pass 2 ─ 관계 설정
  ├─ 댓글 추가 (이슈 키 참조 교체 포함)
  ├─ 이슈 링크 복원
  ├─ Epic 연결
  └─ Sub-task 부모 설정
```

---

## Export 결과물 구조

```
jira_export/
├── issues/
│   ├── GIFTICON-1/
│   │   ├── issue.json          # 전체 이슈 데이터
│   │   ├── meta.json           # 요약 메타
│   │   ├── comments.json       # 댓글 목록
│   │   ├── links.json          # 이슈 링크
│   │   ├── changelog.json      # 변경 이력 (--include-history)
│   │   └── attachments/        # 첨부파일 바이너리
│   └── GIFTICON-2/ ...
├── issues_index.json           # 전체 이슈 인덱스
├── key_map.json                # {old_key: new_key}
├── user_map.json               # {username: accountId}
├── field_map.json              # {old_field_id: new_field_id}
├── resume_state.json           # 진행 상태 (재시도 지원)
├── failed_issues.json          # 실패 항목
└── migrate.log                 # 상세 로그
```

---

## 주의사항

### Sprint 할당
Sprint 정보는 `meta.json`에 저장되지만, 신 Jira에 자동 할당하려면
Jira Software Agile API(`/rest/agile/1.0/sprint/{id}/issue`)가 추가로 필요합니다.
Sprint ID는 구/신 Jira 간에 다르므로 Sprint 이름 기반으로 별도 스크립트 작성을 권장합니다.

### 커스텀 필드
`field_map.json`이 없으면 이름 기반 자동 매핑을 시도합니다.
자동 매핑이 실패한 필드는 로그에 `WARNING`으로 표시됩니다.
중요한 커스텀 필드는 `field_map.json`을 수동으로 검토하세요.

### 이슈 상태 (Status)
Jira의 Workflow는 인스턴스마다 다르기 때문에 상태(Status)는 자동 이관되지 않습니다.
신 Jira에서 기본 상태로 생성된 후, 필요시 Transition API로 별도 처리하세요.

### API 버전
- 구 Jira 8.x: REST API v2 (`/rest/api/2/`)
- 신 Jira 9.x: REST API v2도 여전히 지원하므로 호환됩니다.
  (`/rest/api/3/`는 ADF 필수이지만, v2는 string description도 허용)
