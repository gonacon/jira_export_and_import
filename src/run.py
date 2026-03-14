"""
run.py - Jira Migration Tool CLI

대화형 모드 또는 CLI 인자 모드로 실행 가능합니다.

사용 예:
  python -m jira_migration              # 대화형 모드
  python -m jira_migration export       # export만
  python -m jira_migration import       # import만 (2-Pass)
  python -m jira_migration migrate      # export + import
  python -m jira_migration export --jql "AND issuetype = Bug"
  python -m jira_migration import --force-update --workers 4
"""
import argparse
import os
import sys
from typing import Optional
import getpass

from .config import (
    OLD_BASE, NEW_BASE, OLD_PROJECT, NEW_PROJECT,
    MAX_WORKERS, EXPORT_DIR, logger,
    old_session, new_session, login,
    OLD_USER, OLD_PASS, NEW_USER, NEW_PASS,
)
from .exporter import export_all
from .importer import import_all


# ─────────────────────────────────────────────────────────────────────────────
# 대화형 헬퍼
# ─────────────────────────────────────────────────────────────────────────────

def _input(prompt: str, default: Optional[str] = None, required: bool = False) -> Optional[str]:
    full_prompt = prompt + (f" [기본값: {default}]" if default else "") + ": "
    while True:
        val = input(full_prompt).strip()
        if val:
            return val
        if default is not None:
            return default
        if not required:
            return None
        print("필수 입력 항목입니다.")


def _yn(prompt: str, default: bool = False) -> bool:
    hint = "Y/n" if default else "y/N"
    val  = input(f"{prompt} [{hint}]: ").strip().lower()
    if not val:
        return default
    return val in ("y", "yes", "예")


# ─────────────────────────────────────────────────────────────────────────────
# 대화형 모드
# ─────────────────────────────────────────────────────────────────────────────

def interactive_mode() -> None:
    print("=" * 60)
    print("  Jira Migration Tool — 대화형 모드")
    print("=" * 60)
    print()
    print("  구 Jira :", OLD_BASE)
    print("  신 Jira :", NEW_BASE)
    print("  구 프로젝트:", OLD_PROJECT, "  →  신 프로젝트:", NEW_PROJECT)
    print("  저장 경로  :", EXPORT_DIR)
    print()

    # 모드 선택
    print("작업 모드를 선택하세요:")
    print("  1) export  — 구 Jira에서 이슈 다운로드")
    print("  2) import  — 신 Jira로 이슈 업로드 (2-Pass)")
    print("  3) migrate — export + import 한번에")
    print()
    while True:
        sel = input("선택 [1-3]: ").strip()
        if sel in ("1", "2", "3"):
            mode = {"1": "export", "2": "import", "3": "migrate"}[sel]
            break
        print("1, 2, 3 중 하나를 선택해주세요.")
    print(f"\n선택된 모드: {mode}\n")

    # Export 설정
    extra_jql       = ""
    include_history = False
    export_workers  = MAX_WORKERS
    if mode in ("export", "migrate"):
        print("─── Export 설정 ───────────────────────────────────")
        extra_jql_input = _input(
            "추가 JQL 필터 (없으면 Enter, 예: AND issuetype = Story)",
            default=""
        ) or ""
        extra_jql = extra_jql_input
        include_history = _yn("변경 이력(changelog)도 저장하시겠습니까?", default=False)
        import multiprocessing
        cpu = multiprocessing.cpu_count()
        recommended = min(cpu, 16)
        if _yn(f"워커 수를 직접 입력하시겠습니까? (권장: {recommended})", default=False):
            while True:
                try:
                    export_workers = int(_input("워커 수", default=str(recommended)))
                    break
                except (TypeError, ValueError):
                    print("숫자를 입력하세요.")
        else:
            export_workers = recommended
        print(f"→ 워커 수: {export_workers}\n")

    # Import 설정
    force_update   = False
    import_workers = MAX_WORKERS
    if mode in ("import", "migrate"):
        print("─── Import 설정 ───────────────────────────────────")
        force_update = _yn("이미 import된 이슈도 재생성하시겠습니까?", default=False)
        import multiprocessing
        cpu = multiprocessing.cpu_count()
        recommended = min(cpu, 16)
        if _yn(f"워커 수를 직접 입력하시겠습니까? (권장: {recommended})", default=False):
            while True:
                try:
                    import_workers = int(_input("워커 수", default=str(recommended)))
                    break
                except (TypeError, ValueError):
                    print("숫자를 입력하세요.")
        else:
            import_workers = recommended
        print(f"→ 워커 수: {import_workers}\n")

    # 확인
    print("=" * 60)
    print("설정 확인")
    print("=" * 60)
    print(f"  모드          : {mode}")
    if mode in ("export", "migrate"):
        print(f"  추가 JQL      : {extra_jql or '(없음)'}")
        print(f"  변경이력 저장 : {include_history}")
        print(f"  Export 워커   : {export_workers}")
    if mode in ("import", "migrate"):
        print(f"  강제 재생성   : {force_update}")
        print(f"  Import 워커   : {import_workers}")
    print("=" * 60)
    if not _yn("위 설정으로 진행하시겠습니까?", default=True):
        print("작업을 취소합니다.")
        return

    print("\n작업을 시작합니다...\n")
    _run(mode, extra_jql, include_history, force_update, export_workers, import_workers)


# ─────────────────────────────────────────────────────────────────────────────
# 실행 로직
# ─────────────────────────────────────────────────────────────────────────────

def _run(
    mode: str,
    extra_jql: str = "",
    include_history: bool = False,
    force_update: bool = False,
    export_workers: int = MAX_WORKERS,
    import_workers: int = MAX_WORKERS,
) -> None:
    try:
        if mode in ("export", "migrate"):
            logger.info("=" * 60)
            logger.info("STEP 1: Export 시작")
            logger.info("=" * 60)
            # Ensure credentials: if not set, prompt interactively (if possible)
            old_user = OLD_USER
            old_pass = OLD_PASS
            attempt = 0
            while True:
                if not old_user or not old_pass:
                    if not sys.stdin.isatty():
                        logger.error("구 Jira 로그인 정보(O_USER/O_PASS)가 설정되어 있지 않습니다. 비대화형 환경에서는 환경변수로 설정해 주세요.")
                        sys.exit(1)
                    print("구 Jira 로그인 정보가 설정되어 있지 않습니다. 인증 정보를 입력하세요 (아무것도 입력하면 익명으로 진행할 수 있습니다).")
                    u = _input("구 Jira 사용자명", default=old_user)
                    p = getpass.getpass("구 Jira 비밀번호: ") if u else ""
                    # If user entered username but empty password, prompt again for password
                    if u and not p:
                        p = getpass.getpass("구 Jira 비밀번호(재입력): ")
                    # If both empty, confirm anonymous proceed
                    if not u and not p:
                        if _yn("인증 없이 익명으로 진행하시겠습니까? (이 경우 접근 권한 문제로 실패할 수 있습니다)", default=False):
                            old_user, old_pass = None, None
                            break
                        else:
                            continue
                    old_user, old_pass = u, p

                try:
                    login(old_session, OLD_BASE, old_user, old_pass)
                    # store to env for downstream modules if provided
                    if old_user:
                        os.environ.setdefault("O_USER", old_user)
                    if old_pass:
                        os.environ.setdefault("O_PASS", old_pass)
                    break
                except Exception as e:
                    attempt += 1
                    logger.error(f"구 Jira 로그인 실패: {e}")
                    if attempt >= 3 or not sys.stdin.isatty():
                        sys.exit(1)
                    print("로그인에 실패했습니다. 인증 정보를 다시 입력하세요.")
            export_all(
                project=OLD_PROJECT,
                extra_jql=extra_jql,
                include_history=include_history,
                workers=export_workers,
            )

        if mode in ("import", "migrate"):
            logger.info("")
            logger.info("=" * 60)
            logger.info("STEP 2: Import 시작 (2-Pass)")
            logger.info("=" * 60)
            # Ensure credentials for new Jira as well
            new_user = NEW_USER
            new_pass = NEW_PASS
            attempt = 0
            while True:
                if not new_user or not new_pass:
                    print("신 Jira 로그인 정보가 설정되어 있지 않습니다. 인증 정보를 입력하세요 (아무것도 입력하면 익명으로 진행할 수 있습니다).")
                    try:
                        u = _input("신 Jira 사용자명", default=new_user)
                        p = getpass.getpass("신 Jira 비밀번호: ") if u else ""
                    except (EOFError, KeyboardInterrupt):
                        logger.error("신 Jira 로그인 정보(N_USER/N_PASS)가 설정되어 있지 않고 입력도 받을 수 없습니다. 환경변수로 설정해 주세요.")
                        sys.exit(1)
                    if u and not p:
                        try:
                            p = getpass.getpass("신 Jira 비밀번호(재입력): ")
                        except (EOFError, KeyboardInterrupt):
                            logger.error("신 Jira 비밀번호 입력이 중단되었습니다. N_PASS 환경변수로 설정 후 다시 실행해 주세요.")
                            sys.exit(1)
                    if not u and not p:
                        if _yn("인증 없이 익명으로 진행하시겠습니까? (이 경우 접근 권한 문제로 실패할 수 있습니다)", default=False):
                            new_user, new_pass = None, None
                            break
                        else:
                            continue
                    new_user, new_pass = u, p

                try:
                    login(new_session, NEW_BASE, new_user, new_pass)
                    if new_user:
                        os.environ.setdefault("N_USER", new_user)
                    if new_pass:
                        os.environ.setdefault("N_PASS", new_pass)
                    break
                except Exception as e:
                    attempt += 1
                    logger.error(f"신 Jira 로그인 실패: {e}")
                    if attempt >= 3:
                        sys.exit(1)
                    print("로그인에 실패했습니다. 인증 정보를 다시 입력하세요.")
            import_all(
                project=NEW_PROJECT,
                force_update=force_update,
                workers=import_workers,
            )

        print()
        print("=" * 60)
        print("  작업이 완료되었습니다!")
        print("=" * 60)

    except Exception as e:
        logger.error(f"작업 중 오류 발생: {e}")
        import traceback; traceback.print_exc()
        sys.exit(1)


# ─────────────────────────────────────────────────────────────────────────────
# CLI 진입점
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        prog="jira_migration",
        description="Jira 8.x → 9.x 마이그레이션 도구",
        epilog="인자 없이 실행하면 대화형 모드로 실행됩니다.",
    )
    parser.add_argument(
        "mode", nargs="?",
        choices=["export", "import", "migrate"],
        help="작업 모드 (생략 시 대화형 모드)",
    )
    parser.add_argument("--jql",             default="",    help="추가 JQL 필터 (export 시)")
    parser.add_argument("--include-history", action="store_true", help="변경 이력(changelog) 저장")
    parser.add_argument("--force-update",    action="store_true", help="이미 import된 이슈 재생성")
    parser.add_argument("--workers",         type=int, default=None, help="병렬 워커 수")

    args = parser.parse_args()

    if args.workers is not None:
        os.environ["MAX_WORKERS"] = str(args.workers)

    if args.mode is None:
        interactive_mode()
    else:
        w = args.workers or MAX_WORKERS
        _run(
            mode=args.mode,
            extra_jql=args.jql,
            include_history=args.include_history,
            force_update=args.force_update,
            export_workers=w,
            import_workers=w,
        )


if __name__ == "__main__":
    main()
