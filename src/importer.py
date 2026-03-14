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
    upload_attachments_for_issue, issues_dir,
)
from .transformer import (
    UserMapper, FieldMapper,
    build_import_payload,
    replace_issue_key_refs, replace_issue_key_refs_in_adf,
)

logger = logging.getLogger("jira_migrate")


class JiraRequestError(RuntimeError):
    """Jira API 요청 실패 정보를 상태코드와 본문으로 함께 전달한다."""

    def __init__(self, method: str, url: str, status_code: int, response_text: str):
        self.method = method
        self.url = url
        self.status_code = status_code
        self.response_text = response_text
        preview = (response_text or "")[:500]
        super().__init__(f"{method} {url} 실패 ({status_code}): {preview}")


_issue_type_cache: Dict[str, List[str]] = {}


# ─────────────────────────────────────────────────────────────────────────────
# 헬퍼
# ─────────────────────────────────────────────────────────────────────────────

def _retry(fn, retries: int = MAX_RETRIES, delay: int = RETRY_DELAY):
    retryable_statuses = {408, 409, 429, 500, 502, 503, 504}
    for attempt in range(1, retries + 1):
        try:
            return fn()
        except JiraRequestError as e:
            if e.status_code not in retryable_statuses:
                raise
            if attempt < retries:
                wait = delay * attempt
                logger.warning(f"재시도 ({attempt}/{retries}) — {wait}초 후: {e}")
                time.sleep(wait)
            else:
                raise
        except Exception as e:
            if attempt < retries:
                wait = delay * attempt
                logger.warning(f"재시도 ({attempt}/{retries}) — {wait}초 후: {e}")
                time.sleep(wait)
            else:
                raise


def _extract_unsettable_fields(response_text: str) -> List[str]:
    """400 응답에서 설정 불가 필드 키를 추출한다.
    - 'cannot be set' : 화면/권한 미지원 필드
    - 'does not exist': 사용자/옵션 미존재 (assignee, reporter 등)
    """
    try:
        data = json.loads(response_text or "{}")
    except Exception:
        return []

    errors = data.get("errors") or {}
    blocked: List[str] = []
    for key, msg in errors.items():
        if not isinstance(key, str):
            continue
        if not isinstance(msg, str):
            continue
        if "cannot be set" in msg or "does not exist" in msg:
            blocked.append(key)
    return blocked


def _drop_fields_from_payload(payload: dict, field_ids: List[str]) -> dict:
    protected_fields = {"project", "summary", "issuetype"}
    fields = dict((payload or {}).get("fields") or {})
    for fid in field_ids:
        if fid in protected_fields:
            continue
        fields.pop(fid, None)
    return {"fields": fields}


def _uses_string_description_only(response_text: str) -> bool:
    """description 필드가 문자열이어야 한다는 400 응답인지 판별한다."""
    try:
        data = json.loads(response_text or "{}")
    except Exception:
        return False
    errors = data.get("errors") or {}
    msg = errors.get("description")
    return isinstance(msg, str) and "Operation value must be a string" in msg


def _uses_invalid_issuetype(response_text: str) -> bool:
    """issuetype이 대상 프로젝트에서 허용되지 않는다는 400 응답인지 판별한다."""
    try:
        data = json.loads(response_text or "{}")
    except Exception:
        return False
    errors = data.get("errors") or {}
    msg = errors.get("issuetype")
    return isinstance(msg, str) and "issue type selected is invalid" in msg.lower()


def _get_allowed_issue_types(project_key: str) -> List[str]:
    """대상 프로젝트에서 생성 가능한 이슈 타입 목록을 조회한다.

    Jira 9.x 이상은 /rest/api/2/issue/createmeta 가 deprecated(404)됨.
    아래 순서로 시도한다:
      1) /rest/api/2/issue/createmeta  (8.x 호환)
      2) /rest/api/2/project/{key}/statuses  (9.x: issuetypes 포함)
      3) /rest/api/2/issuetype  (전체 이슈타입 목록 fallback)
    """
    if project_key in _issue_type_cache:
        return _issue_type_cache[project_key]

    names: List[str] = []

    # ── 시도 1: createmeta (Jira 8.x) ─────────────────────────────────────
    try:
        r = new_session.get(
            f"{NEW_BASE}/rest/api/2/issue/createmeta",
            params={"projectKeys": project_key, "expand": "projects.issuetypes"},
            timeout=30,
        )
        if r.status_code == 200:
            projects = (r.json() or {}).get("projects") or []
            if projects:
                names = [it.get("name") for it in (projects[0].get("issuetypes") or []) if it.get("name")]
    except Exception:
        pass

    # ── 시도 2: project statuses API (Jira 9.x 이상, issuetypes 포함) ──────
    if not names:
        try:
            r = new_session.get(
                f"{NEW_BASE}/rest/api/2/project/{project_key}/statuses",
                timeout=30,
            )
            if r.status_code == 200:
                for item in (r.json() or []):
                    name = item.get("name")
                    if name:
                        names.append(name)
        except Exception:
            pass

    # ── 시도 3: 전체 이슈타입 목록 (최후 fallback) ──────────────────────────
    if not names:
        try:
            r = new_session.get(f"{NEW_BASE}/rest/api/2/issuetype", timeout=30)
            if r.status_code == 200:
                names = [it.get("name") for it in (r.json() or []) if it.get("name") and not it.get("subtask")]
        except Exception:
            pass

    if not names:
        logger.warning(f"허용 이슈 타입을 조회할 수 없습니다 [{project_key}]. Task로 폴백합니다.")

    _issue_type_cache[project_key] = names
    return names


def _choose_fallback_issuetype(original_name: str, allowed_names: List[str]) -> Optional[str]:
    """허용 타입 중 원본과 가장 가까운 폴백 타입을 고른다."""
    if not allowed_names:
        return None
    if original_name in allowed_names:
        return original_name

    normalized = {name.lower(): name for name in allowed_names}
    preferred_map = {
        "improvement": ["Task", "Story", "Bug"],
        "bug": ["Bug", "Task", "Story"],
        "story": ["Story", "Task", "Bug"],
        "epic": ["Epic", "Task", "Story"],
        "sub-task": ["Sub-task", "Task"],
        "subtask": ["Sub-task", "Task"],
    }
    candidates = preferred_map.get((original_name or "").lower(), ["Task", "Story", "Bug"])
    for candidate in candidates:
        resolved = normalized.get(candidate.lower())
        if resolved:
            return resolved
    return allowed_names[0]


def _replace_issuetype_in_payload(payload: dict, issuetype_name: str) -> dict:
    fields = dict((payload or {}).get("fields") or {})
    fields["issuetype"] = {"name": issuetype_name}
    return {"fields": fields}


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
        raise JiraRequestError("POST", url, r.status_code, r.text)
    return r.json()


def _jira_put(url: str, payload: dict) -> dict:
    r = new_session.put(url, json=payload, timeout=60)
    try:
        r.raise_for_status()
    except Exception:
        raise JiraRequestError("PUT", url, r.status_code, r.text)
    return r.json() if r.text else {}


def _create_issue_with_issuetype_fallback(
    payload: dict,
    old_key: str,
    new_project_key: str,
) -> str:
    """issuetype invalid 시 대상 프로젝트 허용 타입으로 폴백해 생성한다."""
    original_issuetype = (((payload or {}).get("fields") or {}).get("issuetype") or {}).get("name", "Task")
    allowed_issue_types = _get_allowed_issue_types(new_project_key)
    fallback_issuetype = _choose_fallback_issuetype(original_issuetype, allowed_issue_types)

    # 조회 실패 또는 동일 타입일 경우 Task 강제 적용
    if not fallback_issuetype or fallback_issuetype == original_issuetype:
        fallback_issuetype = "Task"
        logger.warning(
            f"issuetype 조회 실패 또는 폴백 없음 [{old_key}]: {original_issuetype} → Task(강제)"
        )
    else:
        logger.warning(
            f"issuetype 폴백 후 재시도 [{old_key}]: {original_issuetype} → {fallback_issuetype}"
        )
    return create_issue(_replace_issuetype_in_payload(payload, fallback_issuetype))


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
    new_project_key: str,
    force_update: bool = False,
)-> Tuple[str, Optional[str], Optional[str], bool]:
    """
    Returns:
        (old_key, new_key (Optional[str]), error (Optional[str]), created_now)
    """
    meta_path  = os.path.join(folder, "meta.json")
    issue_path = os.path.join(folder, "issue.json")

    if not os.path.exists(meta_path) or not os.path.exists(issue_path):
        return "UNKNOWN", None, "meta.json 또는 issue.json 없음", False

    meta  = _load_json(meta_path)
    issue = _load_json(issue_path)
    old_key = meta["key"]

    # 이미 import 완료
    if not force_update and old_key in resume_state.get("imported", []):
        new_key = resume_state.get("key_map", {}).get(old_key)
        logger.debug(f"이미 import 완료 (skip): {old_key} → {new_key}")
        return old_key, new_key, None, False

    # 이슈 페이로드 빌드
    try:
        payload = build_import_payload(
            issue=issue,
            new_project_key=new_project_key,
            user_mapper=user_mapper,
            field_mapper=field_mapper,
            key_map=key_map,
            use_adf=True,
        )
    except Exception as e:
        return old_key, None, f"payload 빌드 실패: {e}", False

    # 이슈 생성
    try:
        new_key = _retry(lambda: create_issue(payload))
    except JiraRequestError as e:
        if e.status_code == 400:
            blocked_fields = _extract_unsettable_fields(e.response_text)
            if blocked_fields:
                logger.warning(
                    f"생성 화면 미지원 필드 제거 후 재시도 [{old_key}]: {', '.join(sorted(blocked_fields))}"
                )
                sanitized_payload = _drop_fields_from_payload(payload, blocked_fields)
                try:
                    new_key = create_issue(sanitized_payload)
                except JiraRequestError as e2:
                    if e2.status_code == 400 and _uses_string_description_only(e2.response_text):
                        logger.warning(f"description 문자열 폴백 후 재시도 [{old_key}]")
                        try:
                            string_payload = build_import_payload(
                                issue=issue,
                                new_project_key=new_project_key,
                                user_mapper=user_mapper,
                                field_mapper=field_mapper,
                                key_map=key_map,
                                use_adf=False,
                            )
                            string_payload = _drop_fields_from_payload(string_payload, blocked_fields)
                            try:
                                new_key = create_issue(string_payload)
                            except JiraRequestError as e3:
                                if e3.status_code == 400 and _uses_invalid_issuetype(e3.response_text):
                                    new_key = _create_issue_with_issuetype_fallback(
                                        string_payload, old_key, new_project_key
                                    )
                                else:
                                    raise
                        except Exception as e3:
                            logger.error(f"Pass1 최종 실패 [{old_key}]: {e3}")
                            return old_key, None, f"이슈 생성 실패: {e3}", False
                    elif e2.status_code == 400 and _uses_invalid_issuetype(e2.response_text):
                        try:
                            new_key = _create_issue_with_issuetype_fallback(
                                sanitized_payload, old_key, new_project_key
                            )
                        except Exception as e3:
                            logger.error(f"Pass1 최종 실패 [{old_key}]: {e3}")
                            return old_key, None, f"이슈 생성 실패: {e3}", False
                    else:
                        logger.error(f"Pass1 최종 실패 [{old_key}]: {e2}")
                        return old_key, None, f"이슈 생성 실패: {e2}", False
                except Exception as e2:
                    logger.error(f"Pass1 최종 실패 [{old_key}]: {e2}")
                    return old_key, None, f"이슈 생성 실패: {e2}", False
            else:
                logger.error(f"Pass1 최종 실패 [{old_key}]: {e}")
                return old_key, None, f"이슈 생성 실패: {e}", False
        else:
            logger.error(f"Pass1 최종 실패 [{old_key}]: {e}")
            return old_key, None, f"이슈 생성 실패: {e}", False
    except Exception as e:
        logger.error(f"Pass1 최종 실패 [{old_key}]: {e}")
        return old_key, None, f"이슈 생성 실패: {e}", False

    # 첨부파일 업로드
    try:
        upload_attachments_for_issue(new_key, folder)
    except Exception as e:
        logger.error(f"첨부파일 업로드 실패 [{old_key}]: {e}")

    logger.info(f"Pass1 생성: {old_key} → {new_key}")
    return old_key, new_key, None, True


# ─────────────────────────────────────────────────────────────────────────────
# Pass 2: 댓글 / 링크 / Epic 관계
# ─────────────────────────────────────────────────────────────────────────────

def _adf_to_plain_text(node: Any) -> str:
    """ADF 구조를 Jira v2 comment용 문자열로 평탄화한다."""
    if node is None:
        return ""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(_adf_to_plain_text(item) for item in node)
    if isinstance(node, dict):
        if node.get("type") == "text":
            return str(node.get("text") or "")
        if "content" in node:
            return _adf_to_plain_text(node.get("content"))
    return ""


def add_comments(new_key: str, comments: List[Dict], key_map: Dict[str, str], user_mapper: UserMapper) -> int:
    """댓글을 신 이슈에 추가. 실패 건수를 반환."""
    url = f"{NEW_BASE}/rest/api/2/issue/{new_key}/comment"
    failed_count = 0

    for idx, c in enumerate(comments, start=1):
        body_raw = c.get("body", "")

        # Jira v2 comment API는 문자열 본문을 기대한다.
        if isinstance(body_raw, str):
            body_text = replace_issue_key_refs(body_raw, key_map) or ""
        elif isinstance(body_raw, dict):
            body_adf = replace_issue_key_refs_in_adf(body_raw, key_map)
            body_text = _adf_to_plain_text(body_adf)
        else:
            body_text = str(body_raw or "")

        payload: dict = {"body": body_text}

        try:
            _retry(lambda: _jira_post(url, payload))
            logger.debug(f"댓글 추가: {new_key} #{idx}")
        except Exception as e:
            failed_count += 1
            logger.error(f"댓글 추가 실패 [{new_key}] #{idx}: {e}")

    return failed_count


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

    relation_errors: List[str] = []

    # ── 댓글 ──────────────────────────────────────────────────────────────
    if os.path.exists(comments_path):
        try:
            comments = _load_json(comments_path)
            if comments:
                comment_failures = add_comments(new_key, comments, key_map, user_mapper)
                if comment_failures:
                    relation_errors.append(f"댓글 실패 {comment_failures}건")
        except Exception as e:
            msg = f"댓글 처리 실패: {e}"
            relation_errors.append(msg)
            logger.error(f"{msg} [{old_key}]")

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
    if relation_errors:
        return old_key, False, "; ".join(relation_errors)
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
    logger.info(f"Import 프로젝트: {_project} ({NEW_BASE}/projects/{_project})")

    imported_set = set(resume.get("imported", []))
    pending_count = 0
    for folder in folders:
        meta_path = os.path.join(folder, "meta.json")
        if not os.path.exists(meta_path):
            continue
        try:
            old_key = _load_json(meta_path).get("key")
        except Exception:
            continue
        if not old_key:
            continue
        if force_update or old_key not in imported_set:
            pending_count += 1
    if force_update:
        logger.info(f"Pass1 예상 생성 건수(강제 재생성): {pending_count}개")
    else:
        logger.info(f"Pass1 예상 생성 건수(이미 import된 이슈 제외): {pending_count}개")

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
    created_pass1 = 0
    skipped_pass1 = 0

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
                folder, resume, user_mapper, field_mapper, key_map, _project, force_update
            ): folder
            for folder in folders
        }
        for future in tqdm(as_completed(futures), total=len(futures), desc="Pass1"):
            old_key, new_key, err, created_now = future.result()
            if new_key:
                if created_now:
                    created_pass1 += 1
                else:
                    skipped_pass1 += 1
                key_map[old_key] = new_key
                if old_key not in resume.get("imported", []):
                    resume.setdefault("imported", []).append(old_key)
                resume["key_map"] = key_map
                save_resume_state(resume)
            else:
                rec = {"key": old_key, "error": err, "pass": 1}
                failed_pass1.append(rec)
                append_failed(rec)
                logger.error(f"Pass1 실패 [{old_key}]: {err}")

    logger.info(
        f"Pass 1 완료: 금회 생성 {created_pass1}개, 기처리 스킵 {skipped_pass1}개, 실패 {len(failed_pass1)}개"
    )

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
            if _should_run_pass2(folder, key_map)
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
    logger.info(f"  Pass1 금회 생성: {created_pass1}개")
    logger.info(f"  Pass1 기처리 스킵: {skipped_pass1}개")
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


def _should_run_pass2(folder: str, key_map: Dict[str, str]) -> bool:
    """Pass1에서 key_map이 만들어진 이슈만 Pass2를 실행한다."""
    meta_path = os.path.join(folder, "meta.json")
    if not os.path.exists(meta_path):
        return False
    try:
        old_key = _load_json(meta_path).get("key")
    except Exception:
        return False
    return bool(old_key and key_map.get(old_key))
