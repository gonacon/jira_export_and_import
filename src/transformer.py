"""
transformer.py - 필드 변환 / 사용자 매핑 / 본문(ADF) 변환

Jira 8.x → 9.x 마이그레이션 시 주요 변환:
  1. 사용자 식별자: username(str) → accountId(str)
  2. description 형식: Wiki Markup(str) → ADF(dict)  ※Jira 9.x REST v3
  3. 커스텀 필드 ID 재매핑
  4. 이슈 키 참조 교체: GIFTICON-123 → GIFTICON11-xxx
"""
import json
import logging
import os
import re
from typing import Any, Optional, List, Dict, Tuple

logger = logging.getLogger("jira_migrate")


# ─────────────────────────────────────────────────────────────────────────────
# 1. 사용자 매핑
# ─────────────────────────────────────────────────────────────────────────────

class UserMapper:
    """구 Jira username → 신 Jira accountId 매핑."""

    def __init__(self, map_file: Optional[str] = None):
        self._map: Dict[str, str] = {}
        if map_file and os.path.exists(map_file):
            with open(map_file, "r", encoding="utf-8") as f:
                self._map = json.load(f)
            logger.info(f"사용자 매핑 로드: {len(self._map)}개 ({map_file})")

    def get(self, old_username: Optional[str]) -> Optional[str]:
        """old_username → new accountId. 매핑 없으면 원본 반환."""
        if not old_username:
            return None
        return self._map.get(old_username, old_username)

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self._map, f, ensure_ascii=False, indent=2)

    def add(self, old_name: str, new_account_id: str) -> None:
        self._map[old_name] = new_account_id

    @classmethod
    def build_from_new_jira(cls, new_session, new_base: str, usernames: List[str]) -> "UserMapper":
        """신 Jira에서 username 목록으로 accountId를 조회하여 매핑 생성."""
        mapper = cls()
        for uname in set(usernames):
            if not uname:
                continue
            try:
                r = new_session.get(
                    f"{new_base}/rest/api/2/user/search",
                    params={"username": uname, "maxResults": 1},
                    timeout=10
                )
                results = r.json() if r.status_code == 200 else []
                if results:
                    account_id = results[0].get("accountId") or results[0].get("name", uname)
                    mapper.add(uname, account_id)
                    logger.debug(f"사용자 매핑: {uname} → {account_id}")
                else:
                    logger.warning(f"신 Jira에서 사용자 미발견: {uname} (assignee/reporter 제외됨)")
            except Exception as e:
                logger.debug(f"사용자 조회 실패 [{uname}]: {e}")
        return mapper


# ─────────────────────────────────────────────────────────────────────────────
# 2. 커스텀 필드 매핑
# ─────────────────────────────────────────────────────────────────────────────

class FieldMapper:
    """구 Jira customfield_XXXXX → 신 Jira customfield_YYYYY 매핑."""

    def __init__(self, map_file: Optional[str] = None):
        # map: {old_field_id: new_field_id}
        self._map: Dict[str, str] = {}
        if map_file and os.path.exists(map_file):
            with open(map_file, "r", encoding="utf-8") as f:
                self._map = json.load(f)
            logger.info(f"필드 매핑 로드: {len(self._map)}개 ({map_file})")

    def get(self, old_field_id: str) -> str:
        return self._map.get(old_field_id, old_field_id)

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(self._map, f, ensure_ascii=False, indent=2)

    @classmethod
    def build_from_both(
        cls,
        old_session, old_base: str,
        new_session, new_base: str,
    ) -> "FieldMapper":
        """양쪽 Jira에서 필드 목록을 수집, 이름 기반으로 자동 매핑."""
        mapper = cls()
        try:
            old_fields = {
                f["name"]: f["id"]
                for f in old_session.get(f"{old_base}/rest/api/2/field", timeout=15).json()
                if f.get("custom")
            }
            new_fields = {
                f["name"]: f["id"]
                for f in new_session.get(f"{new_base}/rest/api/2/field", timeout=15).json()
                if f.get("custom")
            }
            for name, old_id in old_fields.items():
                if name in new_fields:
                    mapper._map[old_id] = new_fields[name]
                    logger.debug(f"필드 매핑: {name} → {old_id} → {new_fields[name]}")
                else:
                    logger.warning(f"신 Jira에 해당 필드 없음: {name} ({old_id})")
        except Exception as e:
            logger.error(f"필드 매핑 자동 수집 실패: {e}")
        return mapper


# ─────────────────────────────────────────────────────────────────────────────
# 3. 본문 변환: Wiki Markup → ADF (Jira 9.x REST v3)
# ─────────────────────────────────────────────────────────────────────────────

def wiki_to_adf(wiki_text: Optional[str]) -> Dict:
    """
    Jira Wiki Markup을 Atlassian Document Format(ADF) dict으로 변환.

    완전한 변환을 위해서는 Atlassian의 'adf-utils' 라이브러리를 권장하지만,
    해당 패키지가 없는 환경을 위해 핵심 패턴을 직접 처리합니다.

    지원 변환:
      h1~h6.  →  heading
      *bold*  →  strong
      _italic_  →  em
      {{code}}  →  code inline
      {code}...{code}  →  codeBlock
      [링크텍스트|URL]  →  link
      ----  →  rule
      * item  →  bulletList
      # item  →  orderedList
    """
    if not wiki_text:
        return _empty_doc()

    lines = wiki_text.splitlines()
    nodes: List[Dict] = []
    i = 0

    while i < len(lines):
        line = lines[i]

        # ── 코드 블록 ──
        code_start = re.match(r'\{code(?::([a-zA-Z0-9+_-]*))?\}', line, re.IGNORECASE)
        if code_start:
            lang = code_start.group(1) or "text"
            code_lines: list[str] = []
            i += 1
            while i < len(lines) and not re.search(r'\{code\}', lines[i], re.IGNORECASE):
                code_lines.append(lines[i])
                i += 1
            nodes.append({
                "type": "codeBlock",
                "attrs": {"language": lang},
                "content": [{"type": "text", "text": "\n".join(code_lines)}]
            })
            i += 1
            continue

        # ── 제목 ──
        h_match = re.match(r'^h([1-6])\.\s*(.*)', line)
        if h_match:
            level = int(h_match.group(1))
            text  = h_match.group(2).strip()
            nodes.append({
                "type": "heading",
                "attrs": {"level": level},
                "content": _inline_nodes(text)
            })
            i += 1
            continue

        # ── 수평선 ──
        if re.match(r'^----+\s*$', line):
            nodes.append({"type": "rule"})
            i += 1
            continue

        # ── 순서 없는 목록 ──
        if re.match(r'^\*+ ', line):
            items, i = _collect_list_items(lines, i, r'^\*+ ')
            nodes.append({
                "type": "bulletList",
                "content": [
                    {"type": "listItem",
                     "content": [{"type": "paragraph", "content": _inline_nodes(txt)}]}
                    for txt in items
                ]
            })
            continue

        # ── 순서 있는 목록 ──
        if re.match(r'^#+ ', line):
            items, i = _collect_list_items(lines, i, r'^#+ ')
            nodes.append({
                "type": "orderedList",
                "content": [
                    {"type": "listItem",
                     "content": [{"type": "paragraph", "content": _inline_nodes(txt)}]}
                    for txt in items
                ]
            })
            continue

        # ── 빈 줄 ──
        if not line.strip():
            i += 1
            continue

        # ── 일반 단락 ──
        nodes.append({
            "type": "paragraph",
            "content": _inline_nodes(line)
        })
        i += 1

    return {"version": 1, "type": "doc", "content": nodes or [{"type": "paragraph", "content": []}]}


def _empty_doc() -> Dict:
    return {"version": 1, "type": "doc",
            "content": [{"type": "paragraph", "content": []}]}


def _collect_list_items(lines: List[str], start: int, pattern: str) -> Tuple[List[str], int]:
    items: List[str] = []
    i = start
    while i < len(lines) and re.match(pattern, lines[i]):
        text = re.sub(pattern, "", lines[i]).strip()
        items.append(text)
        i += 1
    return items, i


def _inline_nodes(text: str) -> List[Dict]:
    """인라인 wiki markup을 ADF inline node 리스트로 변환."""
    if not text:
        return [{"type": "text", "text": ""}]

    nodes: List[Dict] = []
    # 변환 순서: 링크 → 볼드 → 이탤릭 → 인라인코드
    PATTERNS = [
        # [텍스트|URL]
        (r'\[([^\|\]]+)\|([^\]]+)\]', 'link'),
        # *bold*
        (r'\*([^*\n]+)\*', 'strong'),
        # _italic_
        (r'_([^_\n]+)_', 'em'),
        # {{code}}
        (r'\{\{([^}]+)\}\}', 'code'),
    ]

    remaining = text
    while remaining:
        earliest_match = None
        earliest_start = len(remaining)
        earliest_pattern = None

        for pat, kind in PATTERNS:
            m = re.search(pat, remaining)
            if m and m.start() < earliest_start:
                earliest_match = m
                earliest_start = m.start()
                earliest_pattern = kind

        if not earliest_match:
            nodes.append({"type": "text", "text": remaining})
            break

        # 앞 텍스트
        if earliest_start > 0:
            nodes.append({"type": "text", "text": remaining[:earliest_start]})

        kind = earliest_pattern
        m = earliest_match

        if kind == 'link':
            label, href = m.group(1), m.group(2)
            nodes.append({
                "type": "text",
                "text": label,
                "marks": [{"type": "link", "attrs": {"href": href}}]
            })
        elif kind == 'strong':
            nodes.append({
                "type": "text",
                "text": m.group(1),
                "marks": [{"type": "strong"}]
            })
        elif kind == 'em':
            nodes.append({
                "type": "text",
                "text": m.group(1),
                "marks": [{"type": "em"}]
            })
        elif kind == 'code':
            nodes.append({
                "type": "text",
                "text": m.group(1),
                "marks": [{"type": "code"}]
            })

        remaining = remaining[m.end():]

    return nodes if nodes else [{"type": "text", "text": text}]


# ─────────────────────────────────────────────────────────────────────────────
# 4. 이슈 키 참조 교체
# ─────────────────────────────────────────────────────────────────────────────

def replace_issue_key_refs(text: Optional[str], key_map: Dict[str, str]) -> Optional[str]:
    """텍스트 내의 구 이슈 키(GIFTICON-123)를 신 이슈 키로 교체."""
    if not text or not key_map:
        return text
    for old_key, new_key in key_map.items():
        text = text.replace(old_key, new_key)
    return text


def replace_issue_key_refs_in_adf(adf: Optional[Dict], key_map: Dict[str, str]) -> Optional[Dict]:
    """ADF dict 내 모든 text 노드에서 이슈 키를 교체."""
    if not adf or not key_map:
        return adf
    return _walk_adf(adf, key_map)


def _walk_adf(node: Any, key_map: Dict[str, str]) -> Any:
    if isinstance(node, dict):
        if node.get("type") == "text" and "text" in node:
            node["text"] = replace_issue_key_refs(node["text"], key_map)
        if "content" in node:
            node["content"] = [_walk_adf(c, key_map) for c in node["content"]]
        if "attrs" in node:
            attrs = node["attrs"]
            if isinstance(attrs, dict) and "href" in attrs:
                attrs["href"] = replace_issue_key_refs(attrs["href"], key_map)
    elif isinstance(node, list):
        return [_walk_adf(item, key_map) for item in node]
    return node


# ─────────────────────────────────────────────────────────────────────────────
# 5. 이슈 필드 변환 (export → import payload)
# ─────────────────────────────────────────────────────────────────────────────

_SKIP_FIELDS = {
    # Jira가 자동 관리하는 시스템 필드
    "created", "updated", "status", "resolutiondate",
    "votes", "watches", "workratio", "lastViewed",
    "aggregateprogress", "progress", "timespent",
    "aggregatetimespent", "aggregatetimeestimate",
    "aggregatetimeoriginalestimate",
    "comment",       # 댓글은 별도 처리
    "attachment",    # 첨부파일은 별도 처리
    "subtasks",      # 서브태스크는 부모 생성 후 별도
    "issuelinks",    # 링크는 2-pass에서 처리
    "changelog",
    "transitions",
    "worklog",
}


def build_import_payload(
    issue: Dict,
    new_project_key: str,
    user_mapper: "UserMapper",
    field_mapper: "FieldMapper",
    key_map: Dict[str, str],
    use_adf: bool = True,
) -> Dict:
    """
    구 Jira 이슈 dict → 신 Jira POST /rest/api/2/issue payload.

    Args:
        issue:           구 Jira 이슈 전체 dict
        new_project_key: 신 프로젝트 키 (예: GIFTICON11)
        user_mapper:     사용자 매핑 객체
        field_mapper:    커스텀 필드 매핑 객체
        key_map:         {old_key: new_key} 이슈 키 매핑
        use_adf:         True이면 description을 ADF dict으로, False면 Wiki string으로
    """
    fields_in = issue.get("fields", {})
    fields_out: Dict[str, Any] = {}

    # ── 프로젝트 ──────────────────────────────────────────────────────────────
    fields_out["project"] = {"key": new_project_key}

    # ── 필수 기본 필드 ────────────────────────────────────────────────────────
    fields_out["summary"] = fields_in.get("summary", "(제목 없음)")

    issuetype = fields_in.get("issuetype") or {}
    fields_out["issuetype"] = {"name": issuetype.get("name", "Task")}

    # ── 본문(description) ─────────────────────────────────────────────────────
    desc_raw = fields_in.get("description") or ""
    if use_adf and isinstance(desc_raw, str):
        desc_converted = wiki_to_adf(desc_raw)
        desc_converted = replace_issue_key_refs_in_adf(desc_converted, key_map)
    elif isinstance(desc_raw, dict):
        # 이미 ADF 형식이면 키 교체만
        desc_converted = replace_issue_key_refs_in_adf(desc_raw, key_map)
    else:
        desc_converted = replace_issue_key_refs(str(desc_raw), key_map)
    fields_out["description"] = desc_converted

    # ── 우선순위 ──────────────────────────────────────────────────────────────
    priority = fields_in.get("priority")
    if priority and isinstance(priority, dict):
        fields_out["priority"] = {"name": priority.get("name", "Medium")}

    # ── 담당자 / 보고자 ───────────────────────────────────────────────────────
    assignee = fields_in.get("assignee")
    if assignee:
        old_name = assignee.get("name") or assignee.get("accountId", "")
        new_id = user_mapper.get(old_name)
        # 매핑값이 원본과 다를 때만 설정 (신 Jira에 없는 사용자는 제외)
        if new_id and new_id != old_name:
            fields_out["assignee"] = {"accountId": new_id} if _looks_like_account_id(new_id) else {"name": new_id}
        elif new_id == old_name:
            logger.debug(f"assignee 매핑 없음 (신 Jira 미존재, 제외): {old_name}")

    reporter = fields_in.get("reporter")
    if reporter:
        old_name = reporter.get("name") or reporter.get("accountId", "")
        new_id = user_mapper.get(old_name)
        # 매핑값이 원본과 다를 때만 설정 (신 Jira에 없는 사용자는 제외)
        if new_id and new_id != old_name:
            fields_out["reporter"] = {"accountId": new_id} if _looks_like_account_id(new_id) else {"name": new_id}
        elif new_id == old_name:
            logger.debug(f"reporter 매핑 없음 (신 Jira 미존재, 제외): {old_name}")

    # ── 레이블 ────────────────────────────────────────────────────────────────
    labels = fields_in.get("labels")
    if labels:
        fields_out["labels"] = labels

    # ── 컴포넌트 ──────────────────────────────────────────────────────────────
    components = fields_in.get("components")
    if components:
        fields_out["components"] = [{"name": c["name"]} for c in components if c.get("name")]

    # ── Fix Version ───────────────────────────────────────────────────────────
    fix_versions = fields_in.get("fixVersions")
    if fix_versions:
        fields_out["fixVersions"] = [{"name": v["name"]} for v in fix_versions if v.get("name")]

    # ── Due Date ──────────────────────────────────────────────────────────────
    due_date = fields_in.get("duedate")
    if due_date:
        fields_out["duedate"] = due_date

    # ── 시간 추정 ─────────────────────────────────────────────────────────────
    time_estimate = fields_in.get("timeoriginalestimate")
    if time_estimate:
        fields_out["timeoriginalestimate"] = time_estimate

    # ── 커스텀 필드 ───────────────────────────────────────────────────────────
    for old_fid, value in fields_in.items():
        if old_fid in _SKIP_FIELDS:
            continue
        if not old_fid.startswith("customfield_"):
            continue
        new_fid = field_mapper.get(old_fid)
        if value is None:
            continue
        # Sprint 필드는 별도 처리 필요하므로 skip
        if old_fid == "customfield_10020":
            continue
        fields_out[new_fid] = value

    return {"fields": fields_out}


def _looks_like_account_id(s: str) -> bool:
    """Jira Cloud accountId(128bit hex) 형식인지 판별."""
    return bool(re.match(r'^[0-9a-f]{20,}$', s or ""))
