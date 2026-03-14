"""
io_utils.py - 로컬 파일 I/O 및 첨부파일 다운로드/업로드 유틸
"""
import os
import json
import time
import logging
import re
from pathlib import Path
from typing import Optional, List, Dict
from .config import (
    EXPORT_DIR, OLD_BASE, old_session, new_session,
    MAX_RETRIES, RETRY_DELAY, RESUME_FILE, FAILED_LOG
)

logger = logging.getLogger("jira_migrate")


# ── 경로 헬퍼 ────────────────────────────────────────────────────────────────
def safe_folder_name(name: str, max_len: int = 80) -> str:
    """파일시스템에서 사용 가능한 폴더명으로 변환."""
    name = re.sub(r'[\\/*?:"<>|]', '_', name)
    name = name.strip('. ')
    return name[:max_len] or "untitled"


def issues_dir() -> str:
    return os.path.join(EXPORT_DIR, "issues")


def ensure_dirs() -> None:
    os.makedirs(issues_dir(), exist_ok=True)
    os.makedirs(os.path.join(EXPORT_DIR, "attachments"), exist_ok=True)


def issue_folder(issue_key: str) -> str:
    return os.path.join(issues_dir(), issue_key)


# ── Resume 상태 ───────────────────────────────────────────────────────────────
def load_resume_state() -> dict:
    if os.path.exists(RESUME_FILE):
        with open(RESUME_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {
        "exported": [],       # export 완료된 issue key 목록
        "imported": [],       # import 완료된 issue key 목록
        "key_map": {},        # {old_key: new_key}
        "comment_map": {},    # {old_issue_key: [new_comment_id, ...]}
    }


def save_resume_state(state: dict) -> None:
    tmp = RESUME_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    try:
        os.replace(tmp, RESUME_FILE)
    except Exception:
        with open(RESUME_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)


def append_failed(record: dict) -> None:
    """실패 항목을 FAILED_LOG에 누적 기록."""
    items: list = []
    if os.path.exists(FAILED_LOG):
        try:
            with open(FAILED_LOG, "r", encoding="utf-8") as f:
                items = json.load(f)
        except Exception:
            pass
    items.append(record)
    with open(FAILED_LOG, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)


# ── 이슈 파일 저장 ────────────────────────────────────────────────────────────
def save_issue(issue: dict) -> str:
    """이슈 JSON과 메타 정보를 로컬에 저장하고 폴더 경로를 반환."""
    key   = issue["key"]
    folder = issue_folder(key)
    os.makedirs(os.path.join(folder, "attachments"), exist_ok=True)

    # 전체 이슈 JSON
    with open(os.path.join(folder, "issue.json"), "w", encoding="utf-8") as f:
        json.dump(issue, f, ensure_ascii=False, indent=2)

    # 요약 메타
    fields = issue.get("fields", {})
    meta = {
        "key":          key,
        "id":           issue.get("id"),
        "summary":      fields.get("summary", ""),
        "issuetype":    (fields.get("issuetype") or {}).get("name", ""),
        "status":       (fields.get("status")    or {}).get("name", ""),
        "priority":     (fields.get("priority")  or {}).get("name", ""),
        "assignee":     ((fields.get("assignee") or {}).get("name") or
                         (fields.get("assignee") or {}).get("accountId", "")),
        "reporter":     ((fields.get("reporter") or {}).get("name") or
                         (fields.get("reporter") or {}).get("accountId", "")),
        "parent_key":   (fields.get("parent") or {}).get("key"),
        "epic_key":     fields.get("customfield_10014"),   # Jira 8.x Epic Link
        "sprint":       _extract_sprint_name(fields),
        "labels":       fields.get("labels", []),
        "components":   [c.get("name") for c in (fields.get("components") or [])],
    }
    with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)

    return folder


def _extract_sprint_name(fields: dict) -> Optional[str]:
    """customfield_10020 (Sprint) 에서 Sprint 이름을 추출합니다."""
    sprint_field = fields.get("customfield_10020")
    if not sprint_field:
        return None
    if isinstance(sprint_field, list) and sprint_field:
        item = sprint_field[-1]   # 마지막(현재) 스프린트
        if isinstance(item, dict):
            return item.get("name")
        # Jira 8.x: "com.atlassian.greenhopper.service.sprint.Sprint[id=...,name=XXXX,...]" 형식
        if isinstance(item, str):
            m = re.search(r'name=([^,\]]+)', item)
            return m.group(1) if m else item
    if isinstance(sprint_field, str):
        m = re.search(r'name=([^,\]]+)', sprint_field)
        return m.group(1) if m else sprint_field
    return None


# ── 첨부파일 다운로드 ─────────────────────────────────────────────────────────
def download_attachments_for_issue(issue: dict, folder: str) -> None:
    """이슈의 모든 첨부파일을 <folder>/attachments/ 에 저장."""
    attachments = issue.get("fields", {}).get("attachment") or []
    att_dir = os.path.join(folder, "attachments")
    os.makedirs(att_dir, exist_ok=True)

    for att in attachments:
        filename = att.get("filename", att.get("id", "unknown"))
        content_url = att.get("content", "")
        if not content_url:
            continue

        dest = os.path.join(att_dir, filename)
        if os.path.exists(dest):
            logger.debug(f"첨부파일 이미 존재 (skip): {filename}")
            continue

        for attempt in range(1, MAX_RETRIES + 1):
            try:
                r = old_session.get(content_url, timeout=60, stream=True)
                r.raise_for_status()
                with open(dest, "wb") as f:
                    for chunk in r.iter_content(chunk_size=8192):
                        f.write(chunk)
                logger.debug(f"첨부파일 다운로드: {filename}")
                break
            except Exception as e:
                if attempt < MAX_RETRIES:
                    wait = RETRY_DELAY * attempt
                    logger.warning(f"첨부파일 다운로드 재시도 ({attempt}/{MAX_RETRIES}) [{filename}] — {wait}초 후")
                    time.sleep(wait)
                else:
                    logger.error(f"첨부파일 다운로드 최종 실패 [{filename}]: {e}")


# ── 첨부파일 업로드 ───────────────────────────────────────────────────────────
def upload_attachments_for_issue(new_issue_key: str, folder: str) -> None:
    """로컬 첨부파일을 신 Jira 이슈에 업로드."""
    att_dir = os.path.join(folder, "attachments")
    if not os.path.isdir(att_dir):
        return

    url = f"{_new_base()}/rest/api/2/issue/{new_issue_key}/attachments"
    headers = {"X-Atlassian-Token": "no-check"}

    for fname in os.listdir(att_dir):
        fpath = os.path.join(att_dir, fname)
        if not os.path.isfile(fpath):
            continue
        for attempt in range(1, MAX_RETRIES + 1):
            try:
                with open(fpath, "rb") as f:
                    r = new_session.post(url, files={"file": (fname, f)},
                                         headers=headers, timeout=120)
                r.raise_for_status()
                logger.debug(f"첨부파일 업로드 성공: {fname} → {new_issue_key}")
                break
            except Exception as e:
                if attempt < MAX_RETRIES:
                    time.sleep(RETRY_DELAY * attempt)
                else:
                    logger.error(f"첨부파일 업로드 실패 [{fname}]: {e}")


def _new_base() -> str:
    from .config import NEW_BASE
    return NEW_BASE
