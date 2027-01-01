"""Schema Diff 콘솔 진입점.

DB Safer 등으로 인해 두 서버에 동시 접속하지 못할 수 있다는 전제 하에,
'캡처'와 '검증'을 완전히 분리된 두 개의 실행으로 나눈다.

결과는 "패치 스펙(YYMM)" 단위 폴더 밑에 저장된다 (예: 2609/). 그 안에 서버
식별자 이름의 하위 폴더(예: DEV/, QA/, LIVE_전/, LIVE_후/)가 생기고, 각
서버 폴더 안에 그 서버의 스냅샷 JSON과 (백업을 켰다면) CREATE 스크립트(.sql)가
저장된다. 한 스펙 폴더 밑에서 DEV-QA, QA-LIVE_전, QA-LIVE_후처럼 비교를 여러
번 실행하는 경우를 염두에 둔 구조다.

  1) 캡처 모드: 서버 1대에 접속해서 카탈로그별 테이블/프로시저/테이블형식
     스냅샷 JSON을 `{스펙}/{서버 폴더}/`에 저장한다. 서버 개수만큼 반복
     실행한다(각각 다른 네트워크/DB Safer 상태에서 실행 가능).
  2) 검증 모드: 비교할 스펙 폴더 경로 하나만 입력받아, 그 안의 서버 폴더 목록을
     보여주고 그중 두 개(A, B)를 고르게 한다. 카탈로그별로 짝을 맞춰 비교하고
     diff json(`diff_{A}_{B}_{카탈로그}_{종류}.json`) + 통합 `diff.xlsx`를 그
     스펙 폴더에 생성한다(결과 저장 위치를 별도로 묻지 않음 - 항상 입력한 스펙
     폴더 루트). `diff.xlsx`는 스펙 폴더당 하나만 쓰고, 비교를 실행할 때마다 그
     비교쌍(A vs B) 전용 시트(탭)를 추가/갱신한다 - 한 달(스펙) 안에서 여러
     비교를 실행해도 파일 하나에 탭으로 쌓인다.

카탈로그 짝짓기는 파일명이 아니라 JSON 내부에 저장된 catalog 값을 기준으로
하므로(카탈로그명 자체에 언더스코어가 들어가도 안전), 파일명은 사람이 보기
편하라고 붙이는 부가 정보일 뿐이다. 반면 A/B 짝짓기는(예전처럼 서버 이름
알파벳 순 자동 정렬이 아니라) 검증 시 사용자가 직접 고른 폴더 순서를 그대로
따른다 - 폴더 자체가 서버 단위로 분리되어 있어 자동 정렬이 필요 없어졌다.
"""

from __future__ import annotations

import datetime
import getpass
import json
import re
import shutil
import traceback
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional

try:
    import msvcrt  # Windows 전용 - 콘솔 여부 판별용
except ImportError:
    msvcrt = None

from . import diff_engine, report
from .config import DEFAULT_CATALOG, FilterConfig, ServerConnectionInfo, parse_pattern_list
from .db import ConnectionError_, connect, connect_mysql
from .settings import DB_TYPE_LABELS, format_settings_summary, load_defaults

BANNER = r"""
============================================
  Schema Diff - MS SQL / MySQL 서버간 구조 비교 도구
============================================
"""


def _prompt(msg: str, default: Optional[str] = None) -> str:
    suffix = f" [{default}]" if default else ""
    val = input(f"{msg}{suffix}: ").strip()
    return val if val else (default or "")


def _enable_vt_mode() -> bool:
    """Windows 콘솔에서 ANSI 커서 제어(줄 지우기/커서 이동)를 쓸 수 있게 켠다.
    실패해도(구형 콘솔 등) 조용히 False만 반환 - 마스킹 덮어쓰기만 생략되고 입력 자체는 정상."""
    try:
        import ctypes
        import ctypes.wintypes as wintypes

        kernel32 = ctypes.windll.kernel32
        # GetStdHandle의 반환형(HANDLE)을 명시하지 않으면 ctypes 기본값인 32비트
        # c_int로 취급되어 64비트 핸들 값이 잘릴 위험이 있다 - 명시적으로 선언한다.
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        handle = kernel32.GetStdHandle(-11)  # STD_OUTPUT_HANDLE
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        ENABLE_VIRTUAL_TERMINAL_PROCESSING = 0x0004
        return bool(kernel32.SetConsoleMode(handle, mode.value | ENABLE_VIRTUAL_TERMINAL_PROCESSING))
    except Exception:
        return False


def _display_width(text: str) -> int:
    """터미널에 표시될 폭(칸 수)을 계산한다. 한글 등 동아시아 넓은 문자는 2칸으로
    센다 - 커서를 몇 줄 올려야 입력 줄 전체(프롬프트 포함)를 덮을 수 있는지
    계산하는 데 쓰인다(완벽한 터미널 렌더링 시뮬레이션은 아니지만 줄바꿈 줄 수를
    가늠하기에는 충분하다)."""
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return width


def _wrapped_row_count(text: str) -> int:
    """text(프롬프트+입력값)가 현재 터미널 폭 기준으로 몇 개의 화면 줄에 걸쳐
    표시되는지 계산한다 (최소 1줄). 터미널 폭을 알 수 없으면(파이프로 리다이렉트된
    경우 등) 넉넉히 80컬럼으로 가정한다."""
    columns = shutil.get_terminal_size(fallback=(80, 24)).columns
    if columns <= 0:
        return 1
    width = _display_width(text)
    return max(1, -(-width // columns))  # 올림 나눗셈(ceil division)


def ask_password(prompt: str) -> str:
    """비밀번호 입력. 타이핑/붙여넣기(Ctrl+V, 마우스 우클릭 붙여넣기) 전부 표준 input()으로
    그대로 받는다 - 이 방식은 어떤 터미널에서든 붙여넣기가 100% 정상 동작한다
    (한 글자씩 가로채는 방식은 터미널에 따라 붙여넣기가 개별 키 입력으로 전달되지
    않아 누락될 수 있어서 이 방식으로 바꿈).

    Enter를 누른 직후, 방금 화면에 보였던 그 줄(들)을 커서를 올려 별표(*)로
    덮어써서 입력한 글자 수는 확인 가능하되 실제 값은 남지 않게 한다.
    (Enter 누르기 전까지는 순간적으로 원문이 화면에 보일 수 있음 - 실시간 마스킹과
    붙여넣기 완벽 지원을 동시에 만족하는 터미널 독립적 방법이 없어 택한 절충안)

    긴 비밀번호+좁은 터미널 조합이면 입력 줄이 여러 화면 줄로 줄바꿈(소프트 랩)될
    수 있다 - 이 경우 한 줄만 지우면 위쪽 줄에 실제 비밀번호 일부가 그대로 남는다.
    그래서 프롬프트+입력값이 차지하는 화면 줄 수를 계산해 그만큼 위로 올라간 뒤
    "커서부터 화면 끝까지 전부 지우기"(`\\x1b[0J`)로 랩된 줄 전부를 지운다.

    msvcrt를 못 쓰는 환경(Windows 아님 등)이면 getpass로 안전하게 대체한다."""
    if msvcrt is None:
        return getpass.getpass(prompt)

    raw = input(prompt)
    if _enable_vt_mode():
        masked = "*" * len(raw)
        rows = _wrapped_row_count(prompt + raw)
        print(f"\x1b[{rows}A\x1b[0J{prompt}{masked}", flush=True)
    return raw


_SPEC_RE = re.compile(r"^(\d{2})(\d{2})$")


def _validate_spec(spec: str) -> bool:
    """패치 스펙이 YYMM 형식(숫자 4자리, 뒤 2자리는 01~12월)인지 확인한다."""
    m = _SPEC_RE.match(spec)
    if not m:
        return False
    month = int(m.group(2))
    return 1 <= month <= 12


def _prompt_spec(msg: str = "패치 스펙 (YYMM, 예: 2609)") -> str:
    while True:
        spec = _prompt(msg)
        if _validate_spec(spec):
            return spec
        print("  !! YYMM 형식(숫자 4자리, 뒤 2자리는 01~12월)으로 입력하세요. 예: 2609")


def _list_subfolders(path: Path) -> List[str]:
    return sorted(p.name for p in path.iterdir() if p.is_dir())


def _log_exception(out_dir: Path, context: str) -> Optional[Path]:
    """현재 처리 중인 예외의 전체 traceback을 파일로 남긴다 (콘솔 창이 닫혀도
    나중에 원인을 확인할 수 있도록). 로그 파일 쓰기 자체가 실패하면 None을 반환."""
    ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    try:
        log_path = out_dir / f"error_{context}_{ts}.log"
        log_path.write_text(
            f"[{datetime.datetime.now().isoformat()}] {context}\n\n{traceback.format_exc()}",
            encoding="utf-8",
        )
        return log_path
    except Exception:
        return None


def _prompt_run_settings(out_dir: Path, defaults: dict, db_type: str = "mssql") -> tuple[FilterConfig, bool, bool]:
    """인덱스 포함 여부, 필터(포함/불포함), '.sql 백업 여부'를 물어본다.

    둘 다 카탈로그별 설정이 아니라 이번 캡처 실행 전체(선택한 모든 카탈로그)에
    공통으로 적용되는 전역 설정이다. 프로그램이 자동으로 저장/재사용하지는
    않지만, config.ini에 미리 채워둔 값이 있으면 그게 기본값(엔터만 치면 그대로
    쓰이는 값)으로 표시된다 - 매번 새로 입력하기 귀찮은 걸 덜기 위함."""
    print(
        "\n테이블 인덱스(PK/UNIQUE 포함)도 비교하려면 이번 캡처에 인덱스 정보를 함께 저장해야 합니다.\n"
        "  (비교할 양쪽 서버 모두 'y'로 캡처해야 인덱스가 비교됩니다. 이름은 무시하고 키 컬럼 구성으로 비교)"
    )
    include_indexes = _prompt("인덱스도 비교할까요? (y/N)", "N").strip().lower() in ("y", "yes")

    print("\n포함/불포함 패턴은 콤마로 여러 개 입력 가능, '*'와 '?' 와일드카드 지원, 비워두면 전체 대상.")
    table_include = parse_pattern_list(_prompt("테이블 포함 패턴 (예: TB_*, USR_*)", defaults.get("table_include", "")))
    table_exclude = parse_pattern_list(_prompt("테이블 불포함 패턴 (예: *_LOG, TMP_*)", defaults.get("table_exclude", "")))
    proc_include = parse_pattern_list(_prompt("프로시저 포함 패턴 (예: usp_*)", defaults.get("proc_include", "")))
    proc_exclude = parse_pattern_list(_prompt("프로시저 불포함 패턴 (예: *_deprecated)", defaults.get("proc_exclude", "")))
    table_type_include: List[str] = []
    table_type_exclude: List[str] = []
    if db_type == "mssql":  # MySQL에는 사용자 지정 테이블 형식이 없다
        table_type_include = parse_pattern_list(
            _prompt("테이블형식 포함 패턴 (예: TT_*)", defaults.get("table_type_include", ""))
        )
        table_type_exclude = parse_pattern_list(
            _prompt("테이블형식 불포함 패턴 (예: *_deprecated)", defaults.get("table_type_exclude", ""))
        )
    view_include = parse_pattern_list(
        _prompt("뷰 포함 패턴 (예: VW_*)", defaults.get("view_include", ""))
    )
    view_exclude = parse_pattern_list(
        _prompt("뷰 불포함 패턴 (예: *_deprecated)", defaults.get("view_exclude", ""))
    )

    filters = FilterConfig(
        table_include=table_include, table_exclude=table_exclude,
        proc_include=proc_include, proc_exclude=proc_exclude,
        table_type_include=table_type_include, table_type_exclude=table_type_exclude,
        view_include=view_include, view_exclude=view_exclude,
    )

    if db_type == "mysql":
        print(
            "\n비교 대상과 동일한 테이블/프로시저/뷰를 CREATE 스크립트(.sql)로도 백업할 수 있습니다 (SHOW CREATE 원문).\n"
            "  파일명: bak_서버_카탈로그_tbl.sql / _sp.sql / _view.sql (날짜 미포함 - 재캡처 시 덮어씀)"
        )
    else:
        print(
            "\n비교 대상과 동일한 테이블/프로시저/테이블형식/뷰를 CREATE 스크립트(.sql)로도 백업할 수 있습니다.\n"
            "  파일명: bak_서버_카탈로그_tbl.sql / _sp.sql / _tt.sql / _view.sql (날짜 미포함 - 재캡처 시 덮어씀)"
        )
    backup_raw = _prompt("전체 카탈로그에 대해 .sql 백업을 진행할까요? (Y/n)", "N")
    backup_enabled = backup_raw.lower() == "y"

    return filters, backup_enabled, include_indexes


def _prompt_auth() -> tuple[Optional[str], Optional[str]]:
    """접속 방식을 물어보고, ID/PW 방식이면 자격증명을 받아 반환한다.
    반환값이 (None, None)이면 AD/Windows 통합 인증(현재 로그인 계정)을 사용."""
    print("\n접속 방식을 선택하세요.")
    print("  1) AD 계정 (현재 로그인된 Windows 계정으로 접속)")
    print("  2) ID/PW (SQL Server 인증 계정 직접 입력)")
    choice = _prompt("선택", "1")

    if choice == "2":
        username = _prompt("SQL 로그인 ID")
        password = ask_password("SQL 로그인 비밀번호 (입력 후 Enter 시 별표로 마스킹됩니다): ")
        return username, password

    print("  -> AD 계정으로 접속합니다.")
    return None, None


def _prompt_db_type() -> str:
    """캡처 맨 앞에서 DB 종류를 고른다 (기본 MSSQL)."""
    print("\nDB 종류를 선택하세요.")
    print("  1) MSSQL  (테이블/프로시저/테이블형식/뷰)")
    print("  2) MySQL  (테이블/프로시저/뷰)")
    while True:
        choice = _prompt("선택", "1")
        if choice == "1":
            return "mssql"
        if choice == "2":
            return "mysql"
        print("1 또는 2를 입력하세요.")


def _remove_if_empty(out_dir: Path) -> None:
    """캡처가 시작되기 전에 중단된 경우 만들어 둔 빈 서버 폴더(와 비어 있는 스펙 폴더)를 지운다."""
    for folder in (out_dir, out_dir.parent):
        try:
            folder.rmdir()  # 비어 있지 않으면 OSError - 그대로 둔다
        except OSError:
            break


def _snapshot_count(path: Path) -> Optional[int]:
    try:
        return len(json.loads(Path(path).read_text(encoding="utf-8")).get("items", []))
    except Exception:  # noqa: BLE001
        return None


def _prompt_mysql_auth() -> tuple[str, str]:
    """MySQL은 ID/PW 인증만 지원한다 (AD/Windows 통합 인증 없음)."""
    print("\nMySQL은 ID/PW로 접속합니다.")
    username = ""
    while not username:
        username = _prompt("MySQL 로그인 ID")
        if not username:
            print("ID는 필수입니다.")
    password = ask_password("MySQL 로그인 비밀번호 (입력 후 Enter 시 별표로 마스킹됩니다): ")
    return username, password


def run_capture() -> None:
    print("\n[캡처 모드] 접속 정보를 입력하세요.")

    db_type = _prompt_db_type()
    db_label = DB_TYPE_LABELS[db_type]

    defaults = load_defaults(db_type=db_type)
    print("\n" + format_settings_summary(defaults, db_type=db_type))

    if db_type == "mysql":
        server = _prompt("서버 주소 (예: 192.168.0.10 또는 192.168.0.10:3306, 포트 생략 시 3306)")
    else:
        server = _prompt("서버 주소 (예: 192.168.0.10 또는 192.168.0.10,1433 또는 SERVER\\INSTANCE)")
    if not server:
        print("서버 주소는 필수입니다.")
        return
    label = _prompt("결과 파일에 쓸 서버 식별자", server)

    driver = None
    username: Optional[str]
    password: Optional[str]
    if db_type == "mysql":
        username, password = _prompt_mysql_auth()
    else:
        driver = _prompt("ODBC 드라이버명 직접 지정 (모르면 엔터로 자동탐지)", "") or None
        username, password = _prompt_auth()

    # 상위 경로를 따로 묻지 않는다 - exe를 실행한 현재 폴더(".") 밑에 바로
    # {스펙}/{서버 식별자}/ 폴더를 만든다 (검증 모드와 마찬가지로, 다른 위치에
    # 저장하고 싶으면 그 폴더로 이동해서 exe를 실행하면 된다).
    spec = _prompt_spec()

    conn_info = ServerConnectionInfo(server=server, label=label)
    out_dir = Path(".") / spec / conn_info.file_label()
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"\n[{spec}/{conn_info.file_label()}] 폴더에 저장합니다 ({db_label}): {out_dir.resolve()}")
    if any(out_dir.iterdir()):
        print("  (참고: 이미 파일이 있는 폴더입니다 - 같은 이름의 파일은 덮어써집니다.)")

    if db_type == "mysql":
        catalogs_raw = _prompt("카탈로그명 = MySQL database명 (콤마로 여러 개 가능)", defaults.get("catalog", ""))
        catalogs = parse_pattern_list(catalogs_raw)
        if not catalogs:
            print("MySQL은 카탈로그(database)명을 반드시 입력해야 합니다.")
            _remove_if_empty(out_dir)  # 방금 만든 빈 폴더가 검증 모드 목록에 남지 않도록 정리
            return
    else:
        catalogs_raw = _prompt("카탈로그명 (콤마로 여러 개 가능)", defaults.get("catalog", DEFAULT_CATALOG))
        catalogs = parse_pattern_list(catalogs_raw) or [DEFAULT_CATALOG]

    filters, backup_enabled, include_indexes = _prompt_run_settings(out_dir, defaults, db_type)

    for catalog in catalogs:
        print(f"\n[{catalog}] 접속 중...")
        try:
            if db_type == "mysql":
                conn = connect_mysql(server, catalog, username=username, password=password)
            else:
                conn = connect(server, catalog, driver=driver, username=username, password=password)
        except ConnectionError_ as e:
            print(f"  !! 접속 실패: {e}")
            continue

        try:
            if db_type == "mysql":
                from .mysql_capture import capture_mysql_catalog
                paths = capture_mysql_catalog(
                    conn, catalog, conn_info.file_label(), filters, out_dir,
                    backup_enabled=backup_enabled, include_indexes=include_indexes,
                )
            else:
                from .capture import capture_catalog
                paths = capture_catalog(
                    conn, catalog, conn_info.file_label(), filters, out_dir,
                    backup_enabled=backup_enabled, include_indexes=include_indexes,
                )
            if db_type == "mysql":
                _print_mysql_counts(paths)
            print(f"  -> 테이블 스냅샷: {paths['tbl']}")
            print(f"  -> 프로시저 스냅샷: {paths['sp']}")
            if "tt" in paths:
                print(f"  -> 테이블형식 스냅샷: {paths['tt']}")
            print(f"  -> 뷰 스냅샷: {paths['view']}")
            if "backup_tbl" in paths:
                print(f"  -> 테이블 백업 스크립트: {paths['backup_tbl']}")
                print(f"  -> 프로시저 백업 스크립트: {paths['backup_sp']}")
                if "backup_tt" in paths:
                    print(f"  -> 테이블형식 백업 스크립트: {paths['backup_tt']}")
                print(f"  -> 뷰 백업 스크립트: {paths['backup_view']}")
        except Exception as e:
            log_path = _log_exception(out_dir, f"capture_{catalog}")
            print(f"  !! [{catalog}] 캡처 중 오류 발생: {e}")
            if log_path:
                print(f"     상세 내용(전체 traceback)을 다음 파일에 저장했습니다: {log_path}")
            print("     이 카탈로그는 건너뛰고 다음 카탈로그로 계속 진행합니다.")
        finally:
            # conn.close() 자체가 실패해도(이미 끊긴 연결 등) 나머지 카탈로그
            # 처리가 중단되면 안 되므로 여기서도 예외를 삼킨다.
            try:
                conn.close()
            except Exception:
                pass

    print(
        f"\n캡처가 끝났습니다. (스펙: {spec}, 서버 폴더: {conn_info.file_label()})\n"
        f"같은 스펙({spec}) 폴더 밑에 비교할 다른 서버도 캡처한 뒤, 검증 모드를 실행하세요."
    )


def _print_mysql_counts(paths: Dict[str, Path]) -> None:
    """MySQL은 계정 권한이 부족하면 프로시저(ROUTINES) 등이 에러 없이 안 보일 수 있어서,
    캡처된 개수를 보여주고 0건이면 확인하라고 안내한다."""
    labels = {"tbl": "테이블", "sp": "프로시저", "view": "뷰"}
    counts = {key: _snapshot_count(paths[key]) for key in labels}
    print("  -> 캡처된 개수: " + ", ".join(f"{labels[k]} {counts[k]}개" for k in labels if counts[k] is not None))
    for key, count in counts.items():
        if count == 0:
            print(
                f"     (참고: {labels[key]} 0건입니다. 정말 없는 것이 아니라면 포함/불포함 패턴이나 "
                f"계정 권한(프로시저는 EXECUTE 등)을 확인하세요.)"
            )


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _group_by_catalog(files: List[Path]) -> Dict[str, List[dict]]:
    groups: Dict[str, List[dict]] = {}
    for f in files:
        try:
            data = _load_json(f)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            print(f"  !! {f.name} 읽기 실패, 건너뜀: {e}")
            continue
        catalog = str(data.get("catalog", "")).strip().lower()
        if not catalog:
            print(f"  !! {f.name}에 catalog 정보가 없어 건너뜀")
            continue
        data["_source_file"] = str(f)
        groups.setdefault(catalog, []).append(data)
    return groups


def _catalog_display_names(*groups: Dict[str, List[dict]]) -> Dict[str, str]:
    """소문자 카탈로그 키 -> 스냅샷에 적힌 원래 카탈로그 이름."""
    names: Dict[str, str] = {}
    for group in groups:
        for key, snaps in group.items():
            if snaps and key not in names:
                names[key] = str(snaps[0].get("catalog", key))
    return names


def _ask_catalog_pairs(only_a: List[str], only_b: List[str], names_a: Dict[str, str], names_b: Dict[str, str],
                       a_name: str, b_name: str) -> List[tuple]:
    """양쪽에 짝이 없는(이름이 서로 다른) 카탈로그를 사용자에게 보여주고 비교할 짝을 정하게 한다.
    반환: [(A쪽 키, B쪽 키), ...]. 둘 중 한쪽이라도 남은 게 없으면 묻지 않는다."""
    if not only_a or not only_b:
        return []
    print("\n카탈로그 이름이 서로 달라 자동으로 짝지어지지 않은 항목이 있습니다.")
    print(f"  {a_name}측: {', '.join(names_a[k] for k in only_a)}")
    print(f"  {b_name}측: {', '.join(names_b[k] for k in only_b)}")
    if len(only_a) == 1 and len(only_b) == 1:
        answer = _prompt(
            f"'{names_a[only_a[0]]}'({a_name}) 와 '{names_b[only_b[0]]}'({b_name})를 서로 비교할까요? (Y/n)", "Y"
        ).strip().lower()
        return [(only_a[0], only_b[0])] if answer in ("y", "yes", "") else []
    mapped: List[tuple] = []
    remaining_b = list(only_b)
    for ka in only_a:
        if not remaining_b:
            break
        print(f"\n'{names_a[ka]}'({a_name})와 비교할 {b_name}측 카탈로그 번호를 고르세요 (엔터=비교 안 함):")
        for i, kb in enumerate(remaining_b, 1):
            print(f"  {i}) {names_b[kb]}")
        raw = _prompt("번호", "").strip()
        if raw.isdigit() and 1 <= int(raw) <= len(remaining_b):
            mapped.append((ka, remaining_b.pop(int(raw) - 1)))
    return mapped


def _retarget_mysql_db(snapshot: dict, from_db: str, to_db: str) -> dict:
    """MySQL 스냅샷 복사본을 만들어 항목의 schema(= database 이름)를 from_db에서 to_db로 바꾼다.
    뷰 정의 안의 `from_db`. 접두어도 같이 바꿔서(뷰 비교는 자기 database 접두어를 지우고 비교) 같은 뷰로 인식되게 한다.
    원본 snapshot은 건드리지 않는다."""
    import re as _re
    new_items = []
    for it in snapshot.get("items", []):
        it = dict(it)
        if str(it.get("schema", "")).lower() == from_db.lower():
            it["schema"] = to_db
        if isinstance(it.get("body"), str) and snapshot.get("kind") == "views":
            it["body"] = _re.sub(r"`" + _re.escape(from_db) + r"`\.", "`" + to_db + "`.", it["body"], flags=_re.IGNORECASE)
        new_items.append(it)
    out = dict(snapshot)
    out["items"] = new_items
    return out


def _has_index_info(items: list) -> bool:
    """테이블 스냅샷 항목에 인덱스 정보가 들어 있는지 (인덱스 비교 기능 이전 버전으로 캡처하면 없음)."""
    return bool(items) and all(isinstance(t.get("indexes"), list) for t in items)


def _print_index_summary(table_diff: dict, items_a: list, items_b: list, a_name: str, b_name: str) -> None:
    if not items_a and not items_b:
        return
    missing = [n for n, it in ((a_name, items_a), (b_name, items_b)) if it and not _has_index_info(it)]
    if missing:
        print(
            f"  !! 인덱스는 비교하지 않았습니다: {', '.join(missing)}의 스냅샷에 인덱스 정보가 없습니다 "
            f"(캡처할 때 '인덱스도 비교할까요?'에 y를 고르지 않았거나, 인덱스 비교 기능 이전 버전으로 캡처했거나, "
            f"인덱스 조회 권한이 없는 경우). 인덱스를 비교하려면 양쪽 서버를 'y'로 다시 캡처하세요."
        )
        return
    diff_count = sum(
        len(t.get("indexes_removed", [])) + len(t.get("indexes_added", [])) + len(t.get("indexes_changed", []))
        for t in table_diff.get("tables_changed", [])
    )
    print(f"  -> 인덱스: 구성이 다르거나 한쪽에만 있는 인덱스 {diff_count}건 (이름은 무시하고 키 컬럼 구성으로 비교)")


def run_verify() -> None:
    print("\n[검증 모드] 비교할 패치 스펙(YYMM) 폴더 하나만 지정하면, 그 안의 서버 폴더 중 두 개(A, B)를 골라 비교합니다.")
    spec_dir = Path(_prompt("패치 스펙 폴더 경로 (예: 2609, 또는 C:\\SchemaDiff결과\\2609)"))
    if not spec_dir.is_dir():
        print(f"  !! 스펙 폴더를 찾을 수 없습니다: {spec_dir}")
        return

    server_folders = _list_subfolders(spec_dir)
    if len(server_folders) < 2:
        print(
            f"  !! {spec_dir} 안에서 캡처된 서버 폴더를 2개 이상 찾지 못했습니다 "
            f"(현재: {server_folders}). 비교할 서버를 최소 2개 먼저 캡처하세요."
        )
        return

    print(f"\n[{spec_dir.name}] 사용 가능한 서버 폴더: {', '.join(server_folders)}")
    # Windows 탐색기는 폴더명 대소문자를 구분하지 않으므로, 사용자가 실제 폴더명과
    # 대소문자만 다르게 입력해도(예: 폴더는 "QA"인데 "qa"라고 입력) 찾지 못했다고
    # 거부하지 않는다 - 대소문자 무시하고 찾은 뒤, 폴더명은 항상 디스크에 있는
    # 원래 대소문자 그대로(server_folders에 들어있는 값) 사용한다.
    folder_by_lower = {name.lower(): name for name in server_folders}

    a_input = _prompt("서버 A 폴더명")
    a_name = folder_by_lower.get(a_input.lower())
    if a_name is None:
        print(f"  !! '{a_input}' 폴더를 스펙 폴더 안에서 찾을 수 없습니다.")
        return
    b_input = _prompt("서버 B 폴더명")
    b_name = folder_by_lower.get(b_input.lower())
    if b_name is None:
        print(f"  !! '{b_input}' 폴더를 스펙 폴더 안에서 찾을 수 없습니다.")
        return
    if a_name == b_name:
        print("  !! 서버 A와 B는 서로 다른 폴더여야 합니다.")
        return

    dir_a, dir_b = spec_dir / a_name, spec_dir / b_name
    out_dir = spec_dir
    print(f"\n[{spec_dir.name}] 비교: A={a_name} ({dir_a})  vs  B={b_name} ({dir_b})")

    tbl_a = _group_by_catalog(sorted(dir_a.glob("*_tbl.json")))
    tbl_b = _group_by_catalog(sorted(dir_b.glob("*_tbl.json")))
    sp_a = _group_by_catalog(sorted(dir_a.glob("*_sp.json")))
    sp_b = _group_by_catalog(sorted(dir_b.glob("*_sp.json")))
    tt_a = _group_by_catalog(sorted(dir_a.glob("*_tt.json")))
    tt_b = _group_by_catalog(sorted(dir_b.glob("*_tt.json")))
    view_a = _group_by_catalog(sorted(dir_a.glob("*_view.json")))
    view_b = _group_by_catalog(sorted(dir_b.glob("*_view.json")))

    if not tbl_a and not sp_a and not tt_a and not view_a:
        print(f"  !! {dir_a} 폴더에서 스냅샷 파일(*_tbl.json, *_sp.json, *_tt.json, *_view.json)을 찾지 못했습니다.")
        return
    if not tbl_b and not sp_b and not tt_b and not view_b:
        print(f"  !! {dir_b} 폴더에서 스냅샷 파일(*_tbl.json, *_sp.json, *_tt.json, *_view.json)을 찾지 못했습니다.")
        return

    keys_a = set(tbl_a) | set(sp_a) | set(tt_a) | set(view_a)
    keys_b = set(tbl_b) | set(sp_b) | set(tt_b) | set(view_b)
    catalog_names_a = _catalog_display_names(tbl_a, sp_a, tt_a, view_a)
    catalog_names_b = _catalog_display_names(tbl_b, sp_b, tt_b, view_b)
    # 같은 이름의 카탈로그끼리 먼저 짝짓는다. 양쪽에 이름이 서로 다른 카탈로그가 남으면(예: 한쪽
    # DB 이름이 GOLFZON_DB, 다른 쪽이 GOLFZONGS) 사용자가 짝을 지정할 수 있게 물어본다.
    catalog_pairs: List[tuple] = [(k, k) for k in sorted(keys_a & keys_b)]
    only_a = sorted(keys_a - keys_b)
    only_b = sorted(keys_b - keys_a)
    mapped = _ask_catalog_pairs(only_a, only_b, catalog_names_a, catalog_names_b, a_name, b_name)
    catalog_pairs += mapped
    catalog_pairs += [(k, None) for k in only_a if k not in {m[0] for m in mapped}]
    catalog_pairs += [(None, k) for k in only_b if k not in {m[1] for m in mapped}]
    catalog_results = []

    for key_a, key_b in catalog_pairs:
        tbl_a_list, tbl_b_list = (tbl_a.get(key_a, []) if key_a else []), (tbl_b.get(key_b, []) if key_b else [])
        sp_a_list, sp_b_list = (sp_a.get(key_a, []) if key_a else []), (sp_b.get(key_b, []) if key_b else [])
        tt_a_list, tt_b_list = (tt_a.get(key_a, []) if key_a else []), (tt_b.get(key_b, []) if key_b else [])
        view_a_list, view_b_list = (view_a.get(key_a, []) if key_a else []), (view_b.get(key_b, []) if key_b else [])
        name_a = catalog_names_a.get(key_a, "") if key_a else ""
        name_b = catalog_names_b.get(key_b, "") if key_b else ""
        cross_catalog = bool(key_a and key_b and key_a != key_b)
        # 서로 다른 이름의 카탈로그를 짝지어 비교하는 경우 리포트에는 "A이름 vs B이름"으로 표시한다.
        display_catalog = f"{name_a} vs {name_b}" if cross_catalog else (name_a or name_b)

        if len(tbl_a_list) != 1 or len(tbl_b_list) != 1 or len(sp_a_list) != 1 or len(sp_b_list) != 1:
            print(
                f"  !! [{display_catalog}] {a_name}/{b_name} 양쪽 폴더에 테이블/프로시저 스냅샷이 "
                f"정확히 하나씩 있어야 비교합니다 "
                f"(테이블: {a_name} {len(tbl_a_list)}개 / {b_name} {len(tbl_b_list)}개, "
                f"프로시저: {a_name} {len(sp_a_list)}개 / {b_name} {len(sp_b_list)}개). 건너뜁니다."
            )
            continue

        # DB 종류(db_type)가 없는 이전 스냅샷은 MSSQL로 본다. MSSQL과 MySQL 스냅샷끼리는
        # 비교 의미가 없으므로(타입 표기/본문 문법이 다름) 그 카탈로그는 건너뛴다.
        # tbl/sp/tt/view 모든 스냅샷의 db_type을 본다(같은 폴더를 다른 DB 종류로 재캡처해서 섞인 경우도 거부).
        types_a = {str(d.get("db_type") or "mssql") for d in tbl_a_list + sp_a_list + tt_a_list + view_a_list}
        types_b = {str(d.get("db_type") or "mssql") for d in tbl_b_list + sp_b_list + tt_b_list + view_b_list}
        if types_a != types_b or len(types_a) != 1 or not types_a <= set(DB_TYPE_LABELS):
            def _desc(types):
                return "/".join(DB_TYPE_LABELS.get(t, t) for t in sorted(types))
            print(
                f"  !! [{display_catalog}] DB 종류가 달라서(또는 한 폴더에 섞여 있어서) 비교할 수 없습니다 "
                f"({a_name}: {_desc(types_a)} / {b_name}: {_desc(types_b)}). 건너뜁니다."
            )
            continue
        dialect = next(iter(types_a))
        if cross_catalog and dialect == "mysql":
            # MySQL은 database 이름이 schema 칸에 들어가므로, 이름이 다른 두 database를 짝지어 비교하려면
            # B쪽의 database 이름을 A쪽 이름으로 맞춰야 같은 개체로 인식된다.
            tbl_b_list = [_retarget_mysql_db(d, name_b, name_a) for d in tbl_b_list]
            sp_b_list = [_retarget_mysql_db(d, name_b, name_a) for d in sp_b_list]
            view_b_list = [_retarget_mysql_db(d, name_b, name_a) for d in view_b_list]

        # 테이블형식 스냅샷은 이 기능이 추가되기 전에 캡처한 폴더와 섞여 있을 수
        # 있으므로 관대하게 처리한다: 양쪽 다 0개면(과거 캡처) 조용히 건너뛰고,
        # 한쪽에만 있으면 경고만 하고 테이블형식 비교만 생략, 양쪽 다 정확히
        # 1개일 때만 정상적으로 비교한다.
        table_type_diff = None
        tt_comparable = len(tt_a_list) == 1 and len(tt_b_list) == 1
        if not tt_comparable and (tt_a_list or tt_b_list):
            print(
                f"  !! [{display_catalog}] 테이블형식 스냅샷이 {a_name}측 {len(tt_a_list)}개 / "
                f"{b_name}측 {len(tt_b_list)}개라 테이블형식 비교는 건너뜁니다 "
                f"(테이블/프로시저/뷰 비교는 계속 진행)."
            )

        # 뷰 스냅샷도 테이블형식과 동일하게 관대하게 처리한다 (이 기능이 나중에
        # 추가되었으므로 옛날 방식으로 캡처한 폴더와 섞여 있을 수 있음).
        view_diff = None
        view_comparable = len(view_a_list) == 1 and len(view_b_list) == 1
        if not view_comparable and (view_a_list or view_b_list):
            print(
                f"  !! [{display_catalog}] 뷰 스냅샷이 {a_name}측 {len(view_a_list)}개 / "
                f"{b_name}측 {len(view_b_list)}개라 뷰 비교는 건너뜁니다 "
                f"(테이블/프로시저/테이블형식 비교는 계속 진행)."
            )

        print(f"\n[{display_catalog}] 비교 중...")

        try:
            table_diff = diff_engine.diff_tables(tbl_a_list[0]["items"], tbl_b_list[0]["items"], dialect)
            proc_diff = diff_engine.diff_procedures(sp_a_list[0]["items"], sp_b_list[0]["items"], dialect)

            report.save_diff_json(out_dir, a_name, b_name, display_catalog, "tbl", table_diff)
            report.save_diff_json(out_dir, a_name, b_name, display_catalog, "sp", proc_diff)

            if tt_comparable:
                table_type_diff = diff_engine.diff_table_types(tt_a_list[0]["items"], tt_b_list[0]["items"])
                report.save_diff_json(out_dir, a_name, b_name, display_catalog, "tt", table_type_diff)

            if view_comparable:
                view_diff = diff_engine.diff_views(view_a_list[0]["items"], view_b_list[0]["items"], dialect)
                report.save_diff_json(out_dir, a_name, b_name, display_catalog, "view", view_diff)

            ts = table_diff["summary"]
            ps = proc_diff["summary"]
            print(
                f"  -> 테이블: {a_name} {ts['total_a']}개 / {b_name} {ts['total_b']}개 "
                f"(공통 {ts['common']}, {a_name}만 {ts['removed']}, {b_name}만 {ts['added']}, "
                f"구조가 다름 {ts['changed_structural']} - 순서만 다른 건 제외)"
            )
            _print_index_summary(table_diff, tbl_a_list[0]["items"], tbl_b_list[0]["items"], a_name, b_name)
            if table_type_diff is not None:
                tts = table_type_diff["summary"]
                print(
                    f"  -> 테이블형식: {a_name} {tts['total_a']}개 / {b_name} {tts['total_b']}개 "
                    f"(공통 {tts['common']}, {a_name}만 {tts['removed']}, {b_name}만 {tts['added']}, "
                    f"구조가 다름 {tts['changed_structural']} - 순서만 다른 건 제외)"
                )
            print(
                f"  -> 프로시저: {a_name} {ps['total_a']}개 / {b_name} {ps['total_b']}개 "
                f"(공통 {ps['common']}, {a_name}만 {ps['removed']}, {b_name}만 {ps['added']}, "
                f"내용이 다름 {ps['changed_content']} - 순서만 다른 건 제외)"
            )
            if view_diff is not None:
                vs = view_diff["summary"]
                print(
                    f"  -> 뷰: {a_name} {vs['total_a']}개 / {b_name} {vs['total_b']}개 "
                    f"(공통 {vs['common']}, {a_name}만 {vs['removed']}, {b_name}만 {vs['added']}, "
                    f"내용이 다름 {vs['changed_content']} - 순서만 다른 건 제외)"
                )
                paren_only = view_diff.get("views_paren_only_diff") or []
                if paren_only:
                    names = ", ".join(f"{v['schema']}.{v['name']}" for v in paren_only[:5])
                    more = f" 외 {len(paren_only) - 5}개" if len(paren_only) > 5 else ""
                    print(
                        f"     (참고: 괄호 표기만 다른 뷰 {len(paren_only)}개는 MySQL 5.7/8.0의 정의 재작성 차이로 보고 "
                        f"같은 뷰로 처리했습니다: {names}{more})"
                    )

            catalog_results.append({
                "catalog": display_catalog,
                "server_a": a_name,
                "server_b": b_name,
                "table_diff": table_diff,
                "proc_diff": proc_diff,
                "table_type_diff": table_type_diff or {},
                "view_diff": view_diff or {},
            })
        except Exception as e:
            log_path = _log_exception(out_dir, f"verify_{display_catalog}")
            print(f"  !! [{display_catalog}] 비교 중 오류 발생: {e}")
            if log_path:
                print(f"     상세 내용(전체 traceback)을 다음 파일에 저장했습니다: {log_path}")
            print("     이 카탈로그는 건너뛰고 계속 진행합니다.")
            continue

    if not catalog_results:
        print("\n비교할 수 있는 카탈로그가 없습니다.")
        return

    xlsx_path = out_dir / "diff.xlsx"
    try:
        report.build_consolidated_report(xlsx_path, a_name, b_name, catalog_results)
        print(f"\n통합 리포트 생성/갱신 완료: {xlsx_path} (탭: \"{a_name} vs {b_name}\")")
    except Exception as e:
        log_path = _log_exception(out_dir, "build_report")
        print(f"\n!! 통합 리포트(diff.xlsx) 생성 중 오류 발생: {e}")
        if log_path:
            print(f"   상세 내용(전체 traceback)을 다음 파일에 저장했습니다: {log_path}")
        print("   카탈로그별 diff json 파일은 이미 저장되어 있으니 그것으로 확인 가능합니다.")


def main() -> None:
    """캡처/검증을 여러 번 반복할 수 있도록 메인 메뉴로 계속 돌아온다.
    (한 번 끝나면 exe가 바로 닫히던 것을 개선 - 3번을 선택해야 종료된다.)"""
    print(BANNER)
    while True:
        print("\n1) 캡처 (MSSQL/MySQL 선택 -> 서버 접속 -> 테이블/프로시저/테이블형식(MSSQL만)/뷰 스냅샷 저장)")
        print("2) 검증 (두 서버 스냅샷 비교 -> diff 생성)")
        print("3) 종료")
        choice = _prompt("모드 선택", "1")

        if choice == "1":
            run_capture()
            print("\n" + "=" * 50)
            print("[[ 캡처 완료 ]] 메인 메뉴로 돌아갑니다.")
            print("=" * 50)
        elif choice == "2":
            run_verify()
            print("\n" + "=" * 50)
            print("[[ 검증 완료 ]] 메인 메뉴로 돌아갑니다.")
            print("=" * 50)
        elif choice in ("3", "q", "Q", "quit", "exit"):
            break
        else:
            print("1, 2, 3 중에서 입력하세요.")
            continue

    print("\n종료합니다.")
    input("엔터를 누르면 창을 닫습니다...")


if __name__ == "__main__":
    main()
