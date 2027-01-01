"""config.ini에서 캡처 시 기본값(카탈로그/테이블·프로시저 포함·불포함 패턴)을
읽어온다.

config.ini는 exe(또는 main.py)와 같은 폴더에 두면 자동으로 읽힌다. 파일이
없거나 특정 키가 비어 있어도 에러 없이 내장 기본값으로 채워진다.

이전에 있었던 "캡처 세팅을 실행할 때마다 파일로 저장/재사용" 기능과는 다른
것이다 - 그건 프로그램이 실행 중 자동으로 썼다 지웠다 하는 파일이라 필요
없다고 해서 완전히 없앤 것이고, 이 config.ini는 사용자가 미리 손으로 채워
두는 "기본값 템플릿"이다. 프로그램은 이 파일을 읽기만 하고 절대 덮어쓰지
않는다 - 실행 중 입력한 값이 이 파일에 자동으로 반영되지도 않는다.

형식 ("키: 값" 한 줄씩. ':' 또는 '=' 구분자 둘 다 지원, 키는 영문). DB 종류별로
[mssql] / [mysql] 섹션으로 나눠서 쓴다 - 캡처 시 고른 DB 종류의 섹션 값이 기본값이 된다:

    [mssql]
    catalog: GOLFZON_DB,V25_TOURNAMENT
    table_include:
    table_exclude:_*
    proc_include:sp_*
    proc_exclude:_*
    table_type_include:
    table_type_exclude:
    view_include:
    view_exclude:

    [mysql]
    catalog: my_database
    table_exclude:tmp_*
    proc_include:
    view_include:

MySQL에는 사용자 지정 테이블 형식이 없어서 table_type_* 키는 [mysql]에서 쓰지 않는다.
이전 형식(섹션 헤더 없이 키만 나열)의 ini는 그대로 [mssql] 값으로 읽는다(하위 호환).
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Dict, Optional

from .config import DEFAULT_CATALOG

CONFIG_FILENAME = "config.ini"

# config.ini에 쓰는 키(영문, 대소문자 무시) -> 내부 키 매핑
_KEY_MAP = {
    "catalog": "catalog",
    "table_include": "table_include",
    "table_exclude": "table_exclude",
    "proc_include": "proc_include",
    "proc_exclude": "proc_exclude",
    "table_type_include": "table_type_include",
    "table_type_exclude": "table_type_exclude",
    "view_include": "view_include",
    "view_exclude": "view_exclude",
}

# 화면에 보여줄 때 쓰는 표시용 라벨 (순서 고정)
_DISPLAY_ORDER = [
    "catalog", "table_include", "table_exclude", "proc_include", "proc_exclude",
    "table_type_include", "table_type_exclude", "view_include", "view_exclude",
]
_LABELS = {
    "catalog": "카탈로그",
    "table_include": "테이블 포함",
    "table_exclude": "테이블 불포함",
    "proc_include": "프로시저 포함",
    "proc_exclude": "프로시저 불포함",
    "table_type_include": "테이블형식 포함",
    "table_type_exclude": "테이블형식 불포함",
    "view_include": "뷰 포함",
    "view_exclude": "뷰 불포함",
}


def _base_dir() -> Path:
    """exe로 빌드되어 실행 중이면 exe가 있는 폴더, 소스로 실행 중이면 프로젝트
    루트(main.py가 있는 폴더)를 기준으로 한다."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def config_path() -> Path:
    return _base_dir() / CONFIG_FILENAME


DB_TYPES = ("mssql", "mysql")
DB_TYPE_LABELS = {"mssql": "MSSQL", "mysql": "MySQL"}

# MySQL에는 사용자 지정 테이블 형식이 없다
_MYSQL_KEYS = [k for k in _DISPLAY_ORDER if not k.startswith("table_type_")]


def default_settings(db_type: str = "mssql") -> Dict[str, str]:
    """config.ini가 없을 때 쓰는 내장 기본값.

    사용자 지정 테이블 형식(table_type_include/exclude)의 기본값도 다른 세 쌍과
    동일하게 "포함=모두, 불포함=없음"(둘 다 빈 문자열)이다 - 사용자 요청에 따라
    하드코딩된 기본 제외 패턴은 넣지 않는다. MySQL은 기본 카탈로그(database)가
    없다(빈 값 - 캡처 때 직접 입력)."""
    settings = {
        "catalog": DEFAULT_CATALOG if db_type == "mssql" else "",
        "table_include": "",
        "table_exclude": "",
        "proc_include": "",
        "proc_exclude": "",
        "table_type_include": "",
        "table_type_exclude": "",
        "view_include": "",
        "view_exclude": "",
    }
    return settings


def _split_key_value(line: str) -> Optional[tuple]:
    """"키: 값" 또는 "키=값" 줄을 (키, 값)으로 나눈다. 구분자가 없으면 None."""
    idx_colon = line.find(":")
    idx_equals = line.find("=")
    candidates = [i for i in (idx_colon, idx_equals) if i != -1]
    if not candidates:
        return None
    sep_idx = min(candidates)
    return line[:sep_idx].strip(), line[sep_idx + 1:].strip()


def load_defaults(path: Optional[Path] = None, db_type: str = "mssql") -> Dict[str, str]:
    """config.ini를 읽어서 db_type("mssql"/"mysql")용 기본값 dict를 만든다.

    파일이 없거나 읽기/파싱에 실패해도 프로그램이 죽지 않고 내장 기본값으로
    조용히 대체한다 (이 설정은 편의 기능일 뿐이라 여기서 문제가 나도 캡처
    자체를 막으면 안 됨). 알아볼 수 없는 줄(구분자 없음, 모르는 키, 주석
    '#'/';')은 그냥 건너뛴다.

    섹션: `[mssql]`/`[mysql]` 헤더 아래의 키는 그 DB 종류 전용이다. 그 외의 헤더
    (예: 예전 [기본값])나 헤더가 아예 없는 앞부분의 키는 이전 형식으로 보고
    [mssql] 값으로 읽는다(하위 호환)."""
    if db_type not in DB_TYPES:
        db_type = "mssql"
    settings = default_settings(db_type)
    cfg_path = path or config_path()
    if not cfg_path.exists():
        return settings

    try:
        raw_text = cfg_path.read_text(encoding="utf-8-sig")
    except Exception:
        return settings

    current = "mssql"  # 헤더 없는 이전 형식 -> mssql
    for raw_line in raw_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("[") and line.endswith("]"):
            name = line[1:-1].strip().lower()
            current = name if name in DB_TYPES else "mssql"
            continue
        if current != db_type:
            continue
        parsed = _split_key_value(line)
        if parsed is None:
            continue
        key, value = parsed
        internal_key = _KEY_MAP.get(key.lower())
        if internal_key:
            settings[internal_key] = value

    if db_type == "mssql" and not settings["catalog"].strip():
        settings["catalog"] = DEFAULT_CATALOG
    return settings


def format_settings_summary(
    settings: Dict[str, str], source: Optional[Path] = None, db_type: str = "mssql"
) -> str:
    """지금 사용 중인 기본값을 화면에 보여줄 문자열을 만든다."""
    cfg_path = source or config_path()
    header = (
        f"[config.ini 기본값 불러옴: {cfg_path} - {DB_TYPE_LABELS.get(db_type, db_type)} 설정]"
        if cfg_path.exists()
        else f"[config.ini 없음 ({cfg_path}) - 내장 기본값 사용]"
    )
    lines = [header]
    for key in (_MYSQL_KEYS if db_type == "mysql" else _DISPLAY_ORDER):
        value = settings.get(key, "")
        if value:
            display = value
        elif key == "catalog" and db_type == "mysql":
            display = "(비어있음 - 캡처 때 직접 입력해야 함)"  # MySQL은 카탈로그 필수
        else:
            display = "(비어있음 - 전체 대상)"
        lines.append(f"  - {_LABELS[key]}: {display}")
    return "\n".join(lines)
