"""
config.py - Jira 마이그레이션 설정 모듈

환경변수 목록:
  OLD_BASE              구 Jira URL          (예: https://jira.11stcorp.com)
  NEW_BASE              신 Jira URL          (예: https://jira.skplanet.com)
  OLD_PROJECT           구 프로젝트 키        (예: GIFTICON)
  NEW_PROJECT           신 프로젝트 키        (예: GIFTICON11)
  O_USER / O_PASS       구 Jira 계정
  N_USER / N_PASS       신 Jira 계정
  EXPORT_DIR            로컬 저장 경로        (기본: ./jira_export)
  MAX_WORKERS           병렬 스레드 수        (기본: 8)
  MAX_RETRIES           API 재시도 횟수       (기본: 5)
  RETRY_DELAY           재시도 대기 초        (기본: 2)
  USER_MAP_FILE         사용자 매핑 JSON 경로 (선택)
  FIELD_MAP_FILE        필드 매핑 JSON 경로   (선택)
"""
import os
import sys
import logging
import requests
from typing import Optional

# ── 기본 설정 ────────────────────────────────────────────────────────────────
OLD_BASE        = os.getenv("OLD_BASE",    "https://jira.11stcorp.com")
NEW_BASE        = os.getenv("NEW_BASE",    "https://jira.skplanet.com")
OLD_PROJECT     = os.getenv("OLD_PROJECT", "GIFTICON")
NEW_PROJECT     = os.getenv("NEW_PROJECT", "GIFTICON11")

OLD_USER = os.getenv("O_USER")
OLD_PASS = os.getenv("O_PASS")
NEW_USER = os.getenv("N_USER")
NEW_PASS = os.getenv("N_PASS")

EXPORT_DIR   = os.getenv("EXPORT_DIR",  "./jira_export")
MAX_WORKERS  = int(os.getenv("MAX_WORKERS",  "8"))
MAX_RETRIES  = int(os.getenv("MAX_RETRIES",  "5"))
RETRY_DELAY  = int(os.getenv("RETRY_DELAY",  "2"))

# 사용자·필드 매핑 파일 경로 (없으면 자동 수집)
USER_MAP_FILE  = os.getenv("USER_MAP_FILE",  os.path.join(EXPORT_DIR, "user_map.json"))
FIELD_MAP_FILE = os.getenv("FIELD_MAP_FILE", os.path.join(EXPORT_DIR, "field_map.json"))

# resume / failed 로그
RESUME_FILE     = os.path.join(EXPORT_DIR, "resume_state.json")
FAILED_LOG      = os.path.join(EXPORT_DIR, "failed_issues.json")

# ── HTTP 세션 ─────────────────────────────────────────────────────────────────
old_session = requests.Session()
new_session = requests.Session()

# ── 로거 ─────────────────────────────────────────────────────────────────────
def setup_logger() -> logging.Logger:
    os.makedirs(EXPORT_DIR, exist_ok=True)
    logger = logging.getLogger("jira_migrate")
    logger.setLevel(logging.DEBUG)

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")

    ch = logging.StreamHandler(sys.stdout)
    ch.setLevel(logging.INFO)
    ch.setFormatter(fmt)

    fh = logging.FileHandler(os.path.join(EXPORT_DIR, "migrate.log"), encoding="utf-8")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)

    if not logger.handlers:
        logger.addHandler(ch)
        logger.addHandler(fh)
    return logger


logger = setup_logger()


# ── 인증 헬퍼 ─────────────────────────────────────────────────────────────────
def login(session: requests.Session, base: str, user: Optional[str], password: Optional[str]) -> None:
    """Basic Auth를 세션에 설정합니다. Jira REST API는 Basic Auth를 지원합니다."""
    if not user or not password:
        logger.warning(f"로그인 정보 미설정: base={base} — 인증 없이 진행합니다.")
        return
    session.auth = (user, password)
    # 연결 테스트
    url = f"{base}/rest/api/2/myself"
    try:
        r = session.get(url, timeout=15)
        r.raise_for_status()
        display = r.json().get("displayName", user)
        logger.info(f"로그인 성공: {base} (계정: {display})")
    except Exception as e:
        logger.error(f"로그인 실패: {base} (error={e})")
        raise
