# Jira Migration Tool
**Jira 8.x → 9.x REST API 기반 마이그레이션**

구 Jira(`https://jira.11stcorp.com/projects/GIFTICON`) →
신 Jira(`https://jira.skplanet.com/projects/GIFTICON`)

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
  └─ key_map 저장 (GIFTICON-123 → GIFTICON-456)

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

---

## 주요 변경 사항
다음은 최근 코드 개선으로 인해 동작이 달라지거나 새로 추가된 주요 동작입니다. 마이그레이션 실행 전 영향 범위를 검토하세요.

- config: `NEW_PROJECT` 기본값을 `GIFTICON11`에서 `GIFTICON`으로 변경
  - 영향: 기본 환경에서 프로젝트 키를 별도 설정하지 않으면 신 프로젝트 키로 `GIFTICON`이 사용됩니다.

- issuetype 폴백 및 Jira 9.x 호환성
  - 신 Jira에서 프로젝트의 생성 가능한 이슈 타입을 여러 엔드포인트(`/issue/createmeta`, `/project/{key}/statuses`, `/issuetype`)로 조회하고, 원본 이슈 타입이 허용되지 않으면 우선순위에 따라 폴백합니다. (최후에는 `Task`로 강제)
  - 영향: 이전에 `issuetype` 오류로 실패하던 이슈가 자동으로 폴백되어 생성될 수 있습니다. 원치 않으면 수동으로 `field_map.json`이나 페이로드를 조정하세요.

- 설정 불가 필드 자동 제거 및 description 폴백
  - 생성 화면에서 지원하지 않는 커스텀 필드(또는 존재하지 않는 사용자 등)에 대한 400 응답이 올 경우 해당 필드를 페이로드에서 자동으로 제거하고 재시도합니다.
  - `description` 필드가 구조화된 객체로 전달되어 실패할 경우 문자열(plain text)로 폴백하여 재시도합니다.
  - 영향: 불필요한 실패가 줄어들지만, 일부 커스텀 필드는 신 Jira에 반영되지 않을 수 있습니다. 중요한 필드는 `field_map.json`에서 수동 매핑을 권장합니다.

- 댓글 처리 호환성 향상
  - Jira v2 댓글 API는 문자열 본문을 기대하므로, ADF나 구조화된 댓글을 평문으로 평탄화하여 전송합니다.
  - 댓글 추가 실패 건수를 집계해 Pass2 결과에 반영합니다.
  - 영향: ADF 형태의 댓글은 서식이 손실되어 평문으로 저장됩니다.

- 사용자 매핑 동작 변경
  - 신 Jira에서 사용자를 찾지 못한 경우(매핑값이 원본과 동일한 경우), 기존처럼 원본 값을 그대로 넣지 않고 `assignee`/`reporter` 페이로드에서 제외합니다. 이는 "User does not exist" 오류를 방지합니다.
  - 영향: 미존재 사용자는 자동으로 비워지므로, 필요한 경우 `user_map.json`에 수동 매핑을 추가하세요.

- 재시도 및 오류 보고 개선
  - Jira API 호출 실패 시 전용 예외를 사용하여 재시도 가능한 상태(408, 409, 429, 5xx 등)에 대해 지수적 백오프 형태로 재시도합니다.
  - 영향: 일시적 네트워크/서버 오류로 인한 실패가 감소합니다.

- Pass1/Pass2 실행 흐름 개선
  - Pass1에서 실제로 새로 생성한 이슈(금회 생성)와 이미 생성되어 건너뛴 이슈를 구분하여 통계로 출력합니다.
  - Pass1에서 생성되지 않은(또는 실패한) 이슈에 대해서는 Pass2를 실행하지 않도록 개선되었습니다.

- 실행(로그인) UX 향상
  - 비대화형 환경에서 로그인 입력을 받지 못하는 경우(EOF/인터럽트) 명확한 오류 메시지를 출력하고 종료합니다.

---

## Git 추적 제외
프로젝트에서 대용량 아카이브 파일의 실수 커밋을 방지하기 위해 `.gitignore`에 `*.zip` 패턴을 추가했습니다.
또한 내보낸 Jira 데이터 전체를 담는 `jira_export/` 디렉터리도 기본적으로 무시됩니다.

- 목적: ZIP 등 대용량 바이너리 파일이 저장소에 포함되는 것을 방지하여 리포지토리 크기 증가를 막기 위함입니다.
- 영향: 새로 생성되는 `*.zip` 파일은 Git에 추적되지 않습니다. 이미 커밋되어 있는 ZIP 파일은 별도 작업(예: 언트랙)으로 제거해야 합니다.
