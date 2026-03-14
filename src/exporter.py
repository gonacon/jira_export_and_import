"""
exporter.py - 구 Jira에서 이슈·댓글·첨부파일·링크를 로컬로 내려받습니다.

수집 항목:
  - 이슈 본문·제목·메타 (JQL 전체 페이징)
  - 댓글 전체
  - 첨부파일 바이너리
  - 이슈 링크 (링크 정보는 issue.json 내에 포함)
  - Sprint / Epic 정보 (메타 필드로 저장)
  - 변경 이력 (changelog, 옵션)
"""
import json
import os
import shutil
import datetime
import logging
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Optional, List, Dict, Tuple
from tqdm import tqdm
import requests

from .config import (
    old_session, OLD_BASE, OLD_PROJECT,
    EXPORT_DIR, MAX_WORKERS, MAX_RETRIES, RETRY_DELAY
)
from .io_utils import (
    ensure_dirs, save_issue, download_attachments_for_issue,
    load_resume_state, save_resume_state, append_failed, issue_folder
)

logger = logging.getLogger("jira_migrate")

# Jira REST v2 에서 expand에 포함할 항목
_EXPAND = "changelog,renderedFields,names,schema,transitions,editmeta,changelog"
_FIELDS = (
    "summary,description,issuetype,status,priority,assignee,reporter,"
    "created,updated,duedate,labels,components,fixVersions,"
    "attachment,comment,issuelinks,subtasks,parent,"
    "timeoriginalestimate,timespent,timeestimate,"
    "customfield_10014,"   # Epic Link (Jira 8.x)
    "customfield_10020,"   # Sprint
    "customfield_10016,"   # Story Points
    "*all"                 # 나머지 커스텀 필드 전부
)


# ─────────────────────────────────────────────────────────────────────────────
# JQL 기반 이슈 목록 수집
# ─────────────────────────────────────────────────────────────────────────────

def fetch_all_issues(project: str, extra_jql: str = "") -> List[Dict]:
    """
    JQL로 프로젝트 전체 이슈를 페이징 수집합니다.

    Args:
        project:    프로젝트 키 (예: GIFTICON)
        extra_jql:  추가 JQL 조건 (예: "AND issueType = Bug")
    """
    jql = f'project = "{project}" ORDER BY created ASC'
    if extra_jql:
        jql = f'project = "{project}" {extra_jql} ORDER BY created ASC'

    issues: List[Dict] = []
    start = 0
    batch = 100

    while True:
        url = f"{OLD_BASE}/rest/api/2/search"
        params = {
            "jql":        jql,
            "startAt":    start,
            "maxResults": batch,
            "expand":     _EXPAND,
            "fields":     _FIELDS,
        }
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                r = old_session.get(url, params=params, timeout=60)
                r.raise_for_status()
                break
            except requests.HTTPError as he:
                # HTTP error: log response body for diagnosis and provide actionable hint
                body = he.response.text if getattr(he, "response", None) is not None else ""
                # Try to parse JSON body for clearer messages
                try:
                    body_json = he.response.json()
                except Exception:
                    body_json = None

                if attempt < MAX_RETRIES:
                    import time; time.sleep(RETRY_DELAY * attempt)
                else:
                    # If Jira indicates project/issuetype missing and anonymous access, give explicit guidance
                    hints = []
                    if isinstance(body_json, dict):
                        msgs = body_json.get("errorMessages") or []
                        for m in msgs:
                            if "does not exist for the field 'project'" in m or "Field 'issuetype' does not exist" in m:
                                hints.append("Jira returned that the project or issuetype is not visible to anonymous users.")
                    if hints:
                        msg = (
                            f"이슈 목록 수집 실패 (start={start}): {he} — body={body}\n"
                            "원인: 익명(비인증) 접근으로 인해 프로젝트 또는 필드가 조회되지 않습니다.\n"
                            "해결: 환경변수 O_USER, O_PASS(또는 OLD_USER, OLD_PASS)를 설정하여 인증 후 재시도하세요.\n"
                            "예: export O_USER=youruser && export O_PASS=yourpass && python -m src.run export"
                        )
                        logger.error(msg)
                        raise RuntimeError(msg)
                    logger.error(f"이슈 목록 수집 실패 (start={start}): {he} — body={body}")
                    raise
            except Exception as e:
                if attempt < MAX_RETRIES:
                    import time; time.sleep(RETRY_DELAY * attempt)
                else:
                    logger.error(f"이슈 목록 수집 실패 (start={start}): {e}")
                    raise

        data    = r.json()
        results = data.get("issues", [])
        total   = data.get("total", 0)

        if start == 0:
            logger.info(f"수집 대상 이슈: 총 {total}개 (프로젝트: {project})")

        if not results:
            break

        issues.extend(results)
        start += len(results)
        logger.debug(f"이슈 수집 중: {start}/{total}")

        if start >= total:
            break

    logger.info(f"이슈 목록 수집 완료: {len(issues)}개")
    return issues


def fetch_issue_comments(issue_key: str) -> List[Dict]:
    """이슈의 전체 댓글을 페이징 수집."""
    comments: List[Dict] = []
    start = 0
    batch = 100
    url   = f"{OLD_BASE}/rest/api/2/issue/{issue_key}/comment"

    while True:
        try:
            r = old_session.get(url, params={"startAt": start, "maxResults": batch}, timeout=30)
            r.raise_for_status()
            data = r.json()
            items = data.get("comments", [])
            if not items:
                break
            comments.extend(items)
            total = data.get("total", 0)
            start += len(items)
            if start >= total:
                break
        except Exception as e:
            logger.error(f"댓글 수집 실패 [{issue_key}]: {e}")
            break

    return comments


# ─────────────────────────────────────────────────────────────────────────────
# 이슈 1건 처리
# ─────────────────────────────────────────────────────────────────────────────

def process_issue(issue: Dict, resume_state: Dict, include_history: bool = False) -> Tuple[str, bool, Optional[str]]:
    """
    단일 이슈를 로컬에 저장.

    Returns:
        (issue_key, success, error_msg)
    """
    key = issue.get("key", "UNKNOWN")
    try:
        if key in resume_state.get("exported", []):
            return key, True, None

        # 1) 이슈 저장 (meta.json + issue.json)
        folder = save_issue(issue)

        # 2) 댓글 저장
        comments = issue.get("fields", {}).get("comment", {}).get("comments", [])
        if not comments:
            # API를 통해 별도 수집 (페이징 대응)
            comments = fetch_issue_comments(key)
        with open(os.path.join(folder, "comments.json"), "w", encoding="utf-8") as f:
            json.dump(comments, f, ensure_ascii=False, indent=2)

        # 3) 이슈 링크 저장
        links = issue.get("fields", {}).get("issuelinks", [])
        with open(os.path.join(folder, "links.json"), "w", encoding="utf-8") as f:
            json.dump(links, f, ensure_ascii=False, indent=2)

        # 4) 첨부파일 다운로드
        try:
            download_attachments_for_issue(issue, folder)
        except Exception as e:
            logger.warning(f"첨부파일 다운로드 일부 실패 [{key}]: {e}")

        # 5) changelog(이력) 저장 (옵션)
        if include_history:
            changelog = issue.get("changelog", {}).get("histories", [])
            with open(os.path.join(folder, "changelog.json"), "w", encoding="utf-8") as f:
                json.dump(changelog, f, ensure_ascii=False, indent=2)

        return key, True, None

    except Exception as e:
        logger.error(f"이슈 처리 실패 [{key}]: {e}")
        return key, False, str(e)


# ─────────────────────────────────────────────────────────────────────────────
# 전체 Export 진입점
# ─────────────────────────────────────────────────────────────────────────────

def export_all(
    project: Optional[str] = None,
    extra_jql: str = "",
    include_history: bool = False,
    workers: Optional[int] = None,
) -> None:
    """
    프로젝트 전체 이슈를 export합니다.

    Args:
        project:         프로젝트 키 (None이면 OLD_PROJECT 사용)
        extra_jql:       추가 JQL 필터
        include_history: changelog(변경이력) 저장 여부
        workers:         병렬 스레드 수 (None이면 MAX_WORKERS)
    """
    project = project or OLD_PROJECT

    # ── 기존 export 폴더 백업 ──────────────────────────────────────────────
    iss_dir = os.path.join(EXPORT_DIR, "issues")
    if os.path.exists(iss_dir):
        backups = os.path.join(EXPORT_DIR, "backups")
        os.makedirs(backups, exist_ok=True)
        ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
        dst = os.path.join(backups, f"issues_backup_{ts}")
        try:
            shutil.move(iss_dir, dst)
            logger.info(f"기존 issues 폴더 백업: {dst}")
        except Exception as e:
            logger.warning(f"백업 실패: {e}")

    ensure_dirs()
    resume_state = load_resume_state()

    # ── 이슈 목록 수집 ────────────────────────────────────────────────────
    issues = fetch_all_issues(project, extra_jql)
    logger.info(f"Export 대상: {len(issues)}개 이슈")

    num_workers = workers if workers is not None else MAX_WORKERS
    failed: list[dict] = []

    with ThreadPoolExecutor(max_workers=num_workers) as executor:
        futures = {
            executor.submit(process_issue, issue, resume_state, include_history): issue
            for issue in issues
        }
        for future in tqdm(as_completed(futures), total=len(futures), desc="Export"):
            key, success, err = future.result()
            if success:
                if key not in resume_state.get("exported", []):
                    resume_state.setdefault("exported", []).append(key)
                    save_resume_state(resume_state)
            else:
                rec = {"key": key, "error": err}
                failed.append(rec)
                append_failed(rec)

    if failed:
        logger.warning(f"Export 실패: {len(failed)}개")
    logger.info(f"Export 완료: 성공 {len(issues) - len(failed)}/{len(issues)}개")

    # ── 이슈 목록 인덱스 저장 ─────────────────────────────────────────────
    index = [
        {
            "key":      iss.get("key"),
            "id":       iss.get("id"),
            "summary":  (iss.get("fields") or {}).get("summary", ""),
            "type":     ((iss.get("fields") or {}).get("issuetype") or {}).get("name", ""),
            "parent":   ((iss.get("fields") or {}).get("parent") or {}).get("key"),
        }
        for iss in issues
    ]
    with open(os.path.join(EXPORT_DIR, "issues_index.json"), "w", encoding="utf-8") as f:
        json.dump(index, f, ensure_ascii=False, indent=2)
    logger.info(f"이슈 인덱스 저장: issues_index.json")
