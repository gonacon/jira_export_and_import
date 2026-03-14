"""
importer.py - 신 Jira로 이슈를 2-Pass로 Import합니다.

Pass 1 — 이슈 생성:
  - 이슈 본문·메타 생성 (issuetype, summary, description, priority, …)
  - 첨부파일 업로드
  - key_map 기록 (old_key → new_key)

Pass 2 — 관계 설정:
  - 댓글 추가
  - 이슈 링크 복원 (Blocks, Clones, Relates to, …)
  - Epic → Story 관계 설정
  - 부모-서브태스크 관계 설정
  - 이슈 키 참조 교체 (본문 + 댓글 내 old_key → new_key)
"""
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Optional, List, Dict, Tuple

from tqdm import tqdm

from .config import (
    new_session, NEW_BASE, NEW_PROJECT,
    EXPORT_DIR, MAX_WORKERS, MAX_RETRIES, RETRY_DELAY,
    USER_MAP_FILE, FIELD_MAP_FILE,
)
from .io_utils import (
    load_resume_state, save_resume_state, append_failed,
    upload_attachments_for_issue, issue_folder, issues_dir,
)
from .transformer import (
    UserMapper, FieldMapper,
    build_import_payload,
    wiki_to_adf, replace_issue_key_refs, replace_issue_key_refs_in_adf,
)

logger = logging.getLogger("jira_migrate")


# ─────────────────────────────────────────────────────────────────────────────
# 헬퍼
# ─────────────────────────────────────────────────────────────────────────────

def _retry(fn, retries: int = MAX_RETRIES, delay: int = RETRY_DELAY):
    for attempt in range(1, retries + 1):
        try:
            return fn()
        except Exception as e:
            if attempt < retries:
                wait = delay * attempt
                logger.warning(f"재시도 ({attempt}/{retries}) — {wait}초 후: {e}")
                time.sleep(wait)
            else:
                raise


def _load_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _get_all_issue_folders() -> list[str]:
    """EXPORT_DIR/issues/ 아래 모든 이슈 폴더를 반환."""
    base = issues_dir()
    if not os.path.isdir(base):
        return []
    return [
        os.path.join(base, d)
        for d in sorted(os.listdir(base))
        if os.path.isdir(os.path.join(base, d))
    ]


def _jira_post(url: str, payload: dict) -> dict:
    r = new_session.post(url, json=payload, timeout=60)
    try:
        r.raise_for_status()
    except Exception:
        raise RuntimeError(f"POST {url} 실패 ({r.status_code}): {r.text[:500]}")
    return r.json()


def _jira_put(url: str, payload: dict) -> dict:
    r = new_session.put(url, json=payload, timeout=60)
    try:
        r.raise_for_status()
    except Exception:
        raise RuntimeError(f"PUT {url} 실패 ({r.status_code}): {r.text[:500]}")
    return r.json() if r.text else {}


# ─────────────────────────────────────────────────────────────────────────────
# Pass 1: 이슈 생성
# ─────────────────────────────────────────────────────────────────────────────

def create_issue(payload: dict) -> str:
    """이슈를 생성하고 new_key를 반환."""
    data = _jira_post(f"{NEW_BASE}/rest/api/2/issue", payload)
    return data["key"]


def pass1_create_issue(
    folder: str,
    resume_state: dict,
    user_mapper: UserMapper,
    field_mapper: FieldMapper,
    key_map: dict,
    force_update: bool = False,
)-> Tuple[str, Optional[str], Optional[str]]:
    """
    Returns:
        (old_key, new_key (Optional[str]), error (Optional[str]))
    """
    meta_path  = os.path.join(folder, "meta.json")
    issue_path = os.path.join(folder, "issue.json")

    if not os.path.exists(meta_path) or not os.path.exists(issue_path):
        return "UNKNOWN", None, "meta.json 또는 issue.json 없음"

    meta  = _load_json(meta_path)
    issue = _load_json(issue_path)
    old_key = meta["key"]

    # 이미 import 완료
    if not force_update and old_key in resume_state.get("imported", []):
        new_key = resume_state.get("key_map", {}).get(old_key)
        logger.debug(f"이미 import 완료 (skip): {old_key} → {new_key}")
        return old_key, new_key, None

    # 이슈 페이로드 빌드
    try:
        payload = build_import_payload(
            issue=issue,
            new_project_key=NEW_PROJECT,
            user_mapper=user_mapper,
            field_mapper=field_mapper,
            key_map=key_map,
            use_adf=True,
        )
    except Exception as e:
        return old_key, None, f"payload 빌드 실패: {e}"

    # 이슈 생성
    try:
        new_key = _retry(lambda: create_issue(payload))
    except Exception as e:
        return old_key, None, f"이슈 생성 실패: {e}"

    # 첨부파일 업로드
    try:
        upload_attachments_for_issue(new_key, folder)
    except Exception as e:
        logger.error(f"첨부파일 업로드 실패 [{old_key}]: {e}")

    logger.info(f"Pass1 생성: {old_key} → {new_key}")
    return old_key, new_key, None


# ─────────────────────────────────────────────────────────────────────────────
# Pass 2: 댓글 / 링크 / Epic 관계
# ─────────────────────────────────────────────────────────────────────────────

def add_comments(new_key: str, comments: List[Dict], key_map: Dict[str, str], user_mapper: UserMapper) -> None:
    """댓글을 신 이슈에 추가."""
    url = f"{NEW_BASE}/rest/api/2/issue/{new_key}/comment"
    for c in comments:
        body_raw  = c.get("body", "")
        body_adf  = wiki_to_adf(body_raw) if isinstance(body_raw, str) else body_raw
        body_adf  = replace_issue_key_refs_in_adf(body_adf, key_map)

        # 작성자 메타 포함 (Jira가 허용하는 경우)
        author_raw = c.get("author") or {}
        old_name   = author_raw.get("name") or author_raw.get("accountId", "")
        new_id     = user_mapper.get(old_name) if old_name else None

        payload: dict = {"body": body_adf}
        if new_id:
            payload["visibility"] = None   # 공개

        try:
            _retry(lambda: _jira_post(url, payload))
            logger.debug(f"댓글 추가: {new_key}")
        except Exception as e:
            logger.error(f"댓글 추가 실패 [{new_key}]: {e}")


def add_issue_links(old_key: str, links: List[Dict], key_map: Dict[str, str]) -> None:
    """이슈 링크를 신 Jira에 재현."""
    url = f"{NEW_BASE}/rest/api/2/issueLink"

    for link in links:
        link_type = (link.get("type") or {}).get("name", "Relates")
        inward    = link.get("inwardIssue")
        outward   = link.get("outwardIssue")

        # 항상 outbound 방향으로 표현
        other_issue = outward or inward
        if not other_issue:
            continue
        other_old_key = other_issue.get("key", "")
        other_new_key = key_map.get(other_old_key)
        if not other_new_key:
            logger.warning(f"링크 대상 이슈가 key_map에 없음: {other_old_key} (skip)")
            continue

        new_self_key = key_map.get(old_key)
        if not new_self_key:
            continue

        if outward:
            in_key, out_key = new_self_key, other_new_key
        else:
            in_key, out_key = other_new_key, new_self_key

        payload = {
            "type":         {"name": link_type},
            "inwardIssue":  {"key": in_key},
            "outwardIssue": {"key": out_key},
        }
        try:
            _retry(lambda: _jira_post(url, payload))
            logger.debug(f"이슈 링크 추가: {in_key} ←{link_type}→ {out_key}")
        except Exception as e:
            logger.error(f"이슈 링크 추가 실패 [{old_key}]: {e}")


def set_epic_link(new_story_key: str, new_epic_key: str) -> None:
    """Story를 Epic에 연결 (Jira Software 8.x: customfield_10014)."""
    # Jira 9.x는 parent 방식을 권장하지만, customfield_10014도 여전히 동작
    url = f"{NEW_BASE}/rest/api/2/issue/{new_story_key}"
    payload = {"fields": {"customfield_10014": new_epic_key}}
    try:
        _retry(lambda: _jira_put(url, payload))
        logger.debug(f"Epic 연결: {new_story_key} → {new_epic_key}")
    except Exception as e:
        logger.warning(f"Epic 연결 실패 [{new_story_key}]: {e}")


def set_parent(new_subtask_key: str, new_parent_key: str) -> None:
    """Sub-task의 부모를 설정."""
    url = f"{NEW_BASE}/rest/api/2/issue/{new_subtask_key}"
    payload = {"fields": {"parent": {"key": new_parent_key}}}
    try:
        _retry(lambda: _jira_put(url, payload))
        logger.debug(f"부모 설정: {new_subtask_key} → {new_parent_key}")
    except Exception as e:
        logger.warning(f"부모 설정 실패 [{new_subtask_key}]: {e}")


def pass2_set_relations(
    folder: str,
    key_map: Dict[str, str],
    user_mapper: UserMapper,
) -> Tuple[str, bool, Optional[str]]:
    """
    댓글 + 이슈 링크 + Epic/부모 관계 설정.

    Returns:
        (old_key, success, error)
    """
    meta_path     = os.path.join(folder, "meta.json")
    comments_path = os.path.join(folder, "comments.json")
    links_path    = os.path.join(folder, "links.json")

    if not os.path.exists(meta_path):
        return "UNKNOWN", False, "meta.json 없음"

    meta    = _load_json(meta_path)
    old_key = meta["key"]
    new_key = key_map.get(old_key)

    if not new_key:
        return old_key, False, f"key_map에 없음 (Pass1 미완료?)"

    # ── 댓글 ──────────────────────────────────────────────────────────────
    if os.path.exists(comments_path):
        try:
            comments = _load_json(comments_path)
            if comments:
                add_comments(new_key, comments, key_map, user_mapper)
        except Exception as e:
            logger.error(f"댓글 처리 실패 [{old_key}]: {e}")

    # ── 이슈 링크 ─────────────────────────────────────────────────────────
    if os.path.exists(links_path):
        try:
            links = _load_json(links_path)
            if links:
                add_issue_links(old_key, links, key_map)
        except Exception as e:
            logger.error(f"이슈 링크 처리 실패 [{old_key}]: {e}")

    # ── Epic 연결 ─────────────────────────────────────────────────────────
    epic_old_key = meta.get("epic_key")
    if epic_old_key:
        new_epic_key = key_map.get(epic_old_key)
        if new_epic_key:
            set_epic_link(new_key, new_epic_key)
        else:
            logger.warning(f"Epic key 매핑 없음: {epic_old_key} → skip [{old_key}]")

    # ── 부모-서브태스크 ───────────────────────────────────────────────────
    parent_old_key = meta.get("parent_key")
    if parent_old_key and meta.get("issuetype", "").lower() in ("sub-task", "subtask"):
        new_parent_key = key_map.get(parent_old_key)
        if new_parent_key:
            set_parent(new_key, new_parent_key)

    logger.info(f"Pass2 완료: {old_key} → {new_key}")
    return old_key, True, None


# ─────────────────────────────────────────────────────────────────────────────
# 전체 Import 진입점 (2-Pass)
# ─────────────────────────────────────────────────────────────────────────────

def import_all(
    project: Optional[str] = None,
    force_update: bool = False,
    workers: Optional[int] = None,
) -> None:
    """
    2-Pass Jira Import.

    Pass 1: 이슈 생성 + 첨부파일 업로드
    Pass 2: 댓글 + 이슈 링크 + Epic/Parent 관계 설정

    Args:
        project:      신 프로젝트 키 (None이면 NEW_PROJECT 사용)
        force_update: 이미 import된 이슈도 재생성
        workers:      병렬 스레드 수
    """
    _project    = project or NEW_PROJECT
    num_workers = workers if workers is not None else MAX_WORKERS
    resume      = load_resume_state()
    key_map: Dict[str, str] = resume.get("key_map", {})

    folders = _get_all_issue_folders()
    if not folders:
        logger.error(f"export된 이슈 폴더가 없습니다: {issues_dir()}")
        return

    logger.info(f"Import 대상: {len(folders)}개 이슈 폴더")

    # ── 매핑 객체 초기화 ──────────────────────────────────────────────────
    user_mapper  = UserMapper(USER_MAP_FILE)
    field_mapper = FieldMapper(FIELD_MAP_FILE)

    # 사용자 매핑이 비어 있으면 자동 수집
    if not user_mapper._map:
        logger.info("사용자 매핑 자동 수집 시작...")
        usernames = _collect_all_usernames(folders)
        user_mapper = UserMapper.build_from_new_jira(new_session, NEW_BASE, usernames)
        user_mapper.save(USER_MAP_FILE)
        logger.info(f"사용자 매핑 저장: {USER_MAP_FILE}")

    # 필드 매핑이 비어 있으면 자동 수집
    if not field_mapper._map:
        logger.info("커스텀 필드 매핑 자동 수집 시작...")
        from .config import old_session, OLD_BASE
        field_mapper = FieldMapper.build_from_both(old_session, OLD_BASE, new_session, NEW_BASE)
        field_mapper.save(FIELD_MAP_FILE)
        logger.info(f"필드 매핑 저장: {FIELD_MAP_FILE}")

    failed_pass1: list[dict] = []
    failed_pass2: list[dict] = []

    # ══════════════════════════════════════════════════════════════════════
    # PASS 1: 이슈 생성
    # ══════════════════════════════════════════════════════════════════════
    logger.info("=" * 60)
    logger.info("PASS 1: 이슈 생성 + 첨부파일 업로드")
    logger.info("=" * 60)

    with ThreadPoolExecutor(max_workers=num_workers) as executor:
        futures = {
            executor.submit(
                pass1_create_issue,
                folder, resume, user_mapper, field_mapper, key_map, force_update
            ): folder
            for folder in folders
        }
        for future in tqdm(as_completed(futures), total=len(futures), desc="Pass1"):
            old_key, new_key, err = future.result()
            if new_key:
                key_map[old_key] = new_key
                if old_key not in resume.get("imported", []):
                    resume.setdefault("imported", []).append(old_key)
                resume["key_map"] = key_map
                save_resume_state(resume)
            else:
                rec = {"key": old_key, "error": err, "pass": 1}
                failed_pass1.append(rec)
                append_failed(rec)

    logger.info(f"Pass 1 완료: {len(key_map)}개 생성, 실패 {len(failed_pass1)}개")

    # ══════════════════════════════════════════════════════════════════════
    # PASS 2: 댓글 / 링크 / Epic 관계
    # ══════════════════════════════════════════════════════════════════════
    logger.info("")
    logger.info("=" * 60)
    logger.info("PASS 2: 댓글 + 이슈 링크 + Epic/부모 관계 설정")
    logger.info("=" * 60)

    with ThreadPoolExecutor(max_workers=num_workers) as executor:
        futures = {
            executor.submit(pass2_set_relations, folder, key_map, user_mapper): folder
            for folder in folders
        }
        for future in tqdm(as_completed(futures), total=len(futures), desc="Pass2"):
            old_key, success, err = future.result()
            if not success:
                rec = {"key": old_key, "error": err, "pass": 2}
                failed_pass2.append(rec)
                append_failed(rec)

    logger.info(f"Pass 2 완료, 실패 {len(failed_pass2)}개")

    # ── 결과 요약 ─────────────────────────────────────────────────────────
    total_failed = len(failed_pass1) + len(failed_pass2)
    logger.info("")
    logger.info("=" * 60)
    logger.info(f"Import 완료: 전체 {len(folders)}개")
    logger.info(f"  Pass1 실패: {len(failed_pass1)}개")
    logger.info(f"  Pass2 실패: {len(failed_pass2)}개")
    if total_failed == 0:
        logger.info("  모든 이슈가 성공적으로 import되었습니다!")
    else:
        logger.warning(f"  실패 상세: {EXPORT_DIR}/failed_issues.json")
    logger.info("=" * 60)

    # key_map 저장 (별도 파일로도)
    import os as _os
    with open(_os.path.join(EXPORT_DIR, "key_map.json"), "w", encoding="utf-8") as f:
        json.dump(key_map, f, ensure_ascii=False, indent=2)
    logger.info(f"이슈 키 매핑 저장: {EXPORT_DIR}/key_map.json")


# ─────────────────────────────────────────────────────────────────────────────
# 유틸
# ─────────────────────────────────────────────────────────────────────────────

def _collect_all_usernames(folders: List[str]) -> List[str]:
    """모든 이슈 폴더에서 username을 수집."""
    names: set = set()
    for folder in folders:
        meta_path = os.path.join(folder, "meta.json")
        if not os.path.exists(meta_path):
            continue
        try:
            meta = _load_json(meta_path)
            for field in ("assignee", "reporter"):
                val = meta.get(field)
                if val:
                    names.add(val)
        except Exception:
            pass
    return list(names)
