"""MySQL 스냅샷 캡처/백업.

MSSQL 캡처(capture.py/backup.py)와 같은 스냅샷 JSON 구조(schema/name/columns/
params/body)로 저장하므로 비교 엔진(diff_engine)과 리포트(report)는 그대로 쓴다.
대상은 테이블/뷰/프로시저(SP)뿐이다 - "사용자 지정 테이블 형식"은 MSSQL 전용
개념이라 MySQL에는 없다.

용어 대응: MySQL의 database가 이 도구의 "카탈로그"다. 접속할 때 database를 지정하므로
(USE와 동일) 조회는 information_schema에서 현재 DATABASE()로만 걸러 읽는다.
MySQL에는 database 아래의 dbo 같은 스키마 단계가 따로 없어서, 스냅샷의 `schema` 칸에는
database명을 넣는다(리포트에 `GOLFZON_DB.TB_USER`처럼 표시됨).

본문(body) 정책: information_schema.VIEWS.VIEW_DEFINITION / ROUTINES.ROUTINE_DEFINITION은
CREATE 선언부(DEFINER, 파라미터 등) 없이 본문만 담고 있어서 그대로 비교용 본문으로 쓴다
(선언부/파라미터 차이는 파라미터 비교로 따로 잡힌다). 권한 부족으로 NULL이 오면 MSSQL의
"암호화"와 동일하게 본문 비교 불가(is_encrypted=True)로 처리한다. 백업 .sql은 비교와
별개로 SHOW CREATE TABLE/VIEW/PROCEDURE의 완전한 원문을 쓴다.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional

from .capture import _proc_matches, _table_matches, _view_matches, build_snapshot, save_snapshot
from .config import FilterConfig, sanitize_filename_component
from .db import fetch_all

# 크기를 비교에서 뺄 타입: 정수 계열(표시 폭), year(4), bit(n), float/double(M,D).
# 이 타입들은 5.7 <-> 8.0 사이에 표기가 달라지거나(int(11)/int, year(4)/year) 의미 있는
# 구조 정보가 아닌 값이라 공통 형태(크기 없음)로 통일한다. 반대로 문자형(varchar/char),
# binary/varbinary, decimal(정밀도), enum/set(값 목록), datetime/timestamp/time(소수점 초)은
# 크기/값이 실제 구조 정보이고 버전 간 표기도 같으므로 그대로 둔다.
_SIZE_STRIPPED_TYPES_RE = re.compile(
    r"^(tinyint|smallint|mediumint|int|bigint|year|bit|float|double)\([^)]*\)", re.IGNORECASE
)
_AUTO_INCREMENT_OPTION_RE = re.compile(r"\s+AUTO_INCREMENT=\d+")


def normalize_mysql_type(column_type) -> str:
    """information_schema의 COLUMN_TYPE을 비교용 공통 표기로 정규화한다.

    정수 계열/year/bit/float/double은 크기를 뺀다(`int(11)`->`int`, `year(4)`->`year`,
    `float(10,2)`->`float`) - MySQL 8.0.19 이전(5.7 포함)과 이후의 표기 차이 때문에
    버전이 다른 서버를 비교하면 전 컬럼이 "데이터형 다름"으로 오탐되기 때문이다.
    `unsigned` 같은 속성은 그대로 둔다. 문자형/binary/decimal/enum/set/시간형은
    크기·값을 그대로 둔다(실제 구조 변경이므로 - enum/set 값은 대소문자도 유지)."""
    text = _to_text(column_type).strip()
    keyword = re.match(r"^(enum|set)\(", text, re.IGNORECASE)
    if keyword:
        # enum/set의 값 목록은 대소문자도 의미가 있어('Y' vs 'y') 값 부분은 원문 그대로 둔다
        return keyword.group(1).lower() + text[len(keyword.group(1)):]
    text = text.lower()
    return _SIZE_STRIPPED_TYPES_RE.sub(lambda m: m.group(1), text)


def _to_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def _definition_unavailable(body) -> bool:
    """정의(본문)를 읽을 수 없는 경우: NULL이거나(권한 부족), 서버/권한에 따라 NULL 대신
    빈 문자열이 오는 경우도 같게 본다. MSSQL의 "암호화"와 동일하게 본문 비교 불가로 처리한다
    (리포트에는 암호화 표기로 나오지만 MySQL에서는 "정의를 읽을 수 없음(권한 부족)"이라는 뜻)."""
    return body is None or not _to_text(body).strip()


def _q(identifier: str) -> str:
    return "`" + identifier.replace("`", "``") + "`"


_COLUMNS_SQL = """
SELECT
    c.TABLE_SCHEMA AS schema_name,
    c.TABLE_NAME AS object_name,
    c.ORDINAL_POSITION AS ordinal,
    c.COLUMN_NAME AS column_name,
    c.COLUMN_TYPE AS column_type
FROM information_schema.COLUMNS c
JOIN information_schema.TABLES t
  ON t.TABLE_SCHEMA = c.TABLE_SCHEMA AND t.TABLE_NAME = c.TABLE_NAME
WHERE c.TABLE_SCHEMA = DATABASE() AND t.TABLE_SCHEMA = DATABASE() AND t.TABLE_TYPE = '{table_type}'
ORDER BY c.TABLE_NAME, c.ORDINAL_POSITION
"""

_STATISTICS_SQL = """
SELECT
    TABLE_SCHEMA AS schema_name,
    TABLE_NAME AS table_name,
    INDEX_NAME AS index_name,
    SEQ_IN_INDEX AS seq,
    COLUMN_NAME AS column_name,
    COLLATION AS collation_dir,
    NON_UNIQUE AS non_unique,
    INDEX_TYPE AS index_type,
    SUB_PART AS sub_part{extra}
FROM information_schema.STATISTICS
WHERE TABLE_SCHEMA = DATABASE()
ORDER BY TABLE_NAME, INDEX_NAME, SEQ_IN_INDEX
"""

_VIEW_DEFS_SQL = """
SELECT TABLE_SCHEMA AS schema_name, TABLE_NAME AS view_name, VIEW_DEFINITION AS body
FROM information_schema.VIEWS
WHERE TABLE_SCHEMA = DATABASE()
ORDER BY TABLE_NAME
"""

_PROCS_SQL = """
SELECT ROUTINE_SCHEMA AS schema_name, ROUTINE_NAME AS proc_name, ROUTINE_DEFINITION AS body
FROM information_schema.ROUTINES
WHERE ROUTINE_SCHEMA = DATABASE() AND ROUTINE_TYPE = 'PROCEDURE'
ORDER BY ROUTINE_NAME
"""

_PARAMS_SQL = """
SELECT
    SPECIFIC_NAME AS proc_name,
    ORDINAL_POSITION AS ordinal,
    PARAMETER_MODE AS param_mode,
    PARAMETER_NAME AS param_name,
    DTD_IDENTIFIER AS column_type
FROM information_schema.PARAMETERS
WHERE SPECIFIC_SCHEMA = DATABASE() AND ROUTINE_TYPE = 'PROCEDURE' AND ORDINAL_POSITION > 0
ORDER BY SPECIFIC_NAME, ORDINAL_POSITION
"""


def _group_columns(rows: List[dict], matcher, filters: FilterConfig) -> List[dict]:
    items: Dict[str, dict] = {}
    order: List[str] = []
    for row in rows:
        schema, name = _to_text(row["schema_name"]), _to_text(row["object_name"])
        if not matcher(schema, name, filters):
            continue
        key = f"{schema}.{name}"
        if key not in items:
            items[key] = {"schema": schema, "name": name, "columns": []}
            order.append(key)
        items[key]["columns"].append({
            "ordinal": int(row["ordinal"]),
            "name": _to_text(row["column_name"]),
            "data_type": normalize_mysql_type(row["column_type"]),
        })
    return [items[k] for k in order]


def _capture_mysql_indexes(conn) -> Optional[Dict[str, List[dict]]]:
    """테이블별 인덱스(PRIMARY/UNIQUE 포함)를 {"database.테이블": [인덱스...]}로 돌려준다.

    information_schema.STATISTICS를 쓴다. 8.0에서만 있는 컬럼(EXPRESSION: 함수 기반 인덱스,
    IS_VISIBLE: 보이지 않는 인덱스)은 먼저 포함해서 조회하고, 5.7처럼 컬럼이 없어 실패하면
    뺀 채로 다시 조회한다. 그래도 실패하면 None(정보 없음)을 돌려준다 - 빈 목록(인덱스 없음)과
    구분해서 "비교하지 않음"으로 안내하기 위함이다."""
    rows = None
    for extra in (", EXPRESSION AS expression, IS_VISIBLE AS is_visible", ""):
        try:
            rows = fetch_all(conn, _STATISTICS_SQL.format(extra=extra))
            break
        except Exception:
            continue
    if rows is None:
        return None
    result: Dict[str, Dict[str, dict]] = {}
    for row in rows:
        key = f"{_to_text(row['schema_name'])}.{_to_text(row['table_name'])}"
        per_table = result.setdefault(key, {})
        index_name = _to_text(row["index_name"])
        ix = per_table.get(index_name)
        if ix is None:
            ix = {
                "name": index_name,
                "type": _to_text(row["index_type"]),
                "unique": int(row["non_unique"]) == 0,
                "pk": index_name == "PRIMARY",
                "disabled": _to_text(row.get("is_visible")).upper() == "NO",
                "columns": [],
                "included": [],
            }
            per_table[index_name] = ix
        col = {
            "name": _to_text(row["column_name"]) if row["column_name"] is not None else None,
            "desc": _to_text(row["collation_dir"]).upper() == "D",
        }
        if row["sub_part"] is not None:
            col["prefix"] = int(row["sub_part"])
        expr = row.get("expression")
        if expr is not None and _to_text(expr):
            col["expr"] = _to_text(expr)
        ix["columns"].append(col)
    return {k: list(v.values()) for k, v in result.items()}


def capture_mysql_tables(conn, filters: FilterConfig, include_indexes: bool = False) -> List[dict]:
    rows = fetch_all(conn, _COLUMNS_SQL.format(table_type="BASE TABLE"))
    tables = _group_columns(rows, _table_matches, filters)
    indexes = _capture_mysql_indexes(conn) if include_indexes else None
    if indexes is not None:
        for t in tables:
            t["indexes"] = indexes.get(f"{t['schema']}.{t['name']}", [])
    return tables


def capture_mysql_views(conn, filters: FilterConfig) -> List[dict]:
    """뷰: 컬럼 구조(COLUMNS)와 정의 본문(VIEWS)을 합친다 - MSSQL 뷰 캡처와 같은 구조."""
    columns = {
        (i["schema"], i["name"]): i["columns"]
        for i in _group_columns(
            fetch_all(conn, _COLUMNS_SQL.format(table_type="VIEW")), lambda s, n, f: True, filters
        )
    }
    views = []
    for row in fetch_all(conn, _VIEW_DEFS_SQL):
        schema, name = _to_text(row["schema_name"]), _to_text(row["view_name"])
        if not _view_matches(schema, name, filters):
            continue
        body = row["body"]
        views.append({
            "schema": schema,
            "name": name,
            "is_encrypted": _definition_unavailable(body),  # 권한 부족(SHOW VIEW 없음) 등 - 본문 비교 불가
            "body": _to_text(body),
            "columns": columns.get((schema, name), []),
        })
    return views


def capture_mysql_procedures(conn, filters: FilterConfig) -> List[dict]:
    params_by_proc: Dict[str, List[dict]] = {}
    for row in fetch_all(conn, _PARAMS_SQL):
        mode = _to_text(row["param_mode"]).upper()
        params_by_proc.setdefault(_to_text(row["proc_name"]), []).append({
            "ordinal": int(row["ordinal"]),
            "name": _to_text(row["param_name"]),
            "data_type": normalize_mysql_type(row["column_type"]),
            "is_output": mode in ("OUT", "INOUT"),
            "param_mode": mode or "IN",  # IN/OUT/INOUT - OUT<->INOUT 변경도 잡기 위해 따로 기록
        })

    procedures = []
    for row in fetch_all(conn, _PROCS_SQL):
        schema, name = _to_text(row["schema_name"]), _to_text(row["proc_name"])
        if not _proc_matches(schema, name, filters):
            continue
        body = row["body"]
        procedures.append({
            "schema": schema,
            "name": name,
            "is_encrypted": _definition_unavailable(body),  # 권한 부족 등 - 본문 비교 불가
            "body": _to_text(body),
            "params": params_by_proc.get(name, []),
        })
    return procedures


# ---------------------------------------------------------------------------
# 백업(.sql) - SHOW CREATE 원문 사용
# ---------------------------------------------------------------------------

def _show_create(conn, kind: str, schema: str, name: str) -> Optional[str]:
    """SHOW CREATE TABLE/VIEW/PROCEDURE 결과의 CREATE 문 원문. 권한 부족 등으로
    실패하거나 NULL이면 None (해당 객체만 건너뛰고 나머지 백업은 계속한다)."""
    column_index = 2 if kind == "PROCEDURE" else 1  # Procedure: (이름, sql_mode, CREATE문, ...)
    try:
        cursor = conn.cursor()
        try:
            cursor.execute(f"SHOW CREATE {kind} {_q(schema)}.{_q(name)}")
            row = cursor.fetchone()
        finally:
            cursor.close()
    except Exception as e:  # noqa: BLE001
        # 연결이 끊긴 경우(2006/2013)는 "권한 부족"으로 오해하지 않도록 그대로 올려서 이
        # 카탈로그 캡처가 실패로 보이게 한다. 그 외(권한 거부 등)는 해당 객체만 건너뛴다.
        if e.args and e.args[0] in (2006, 2013):
            raise
        return None
    if not row or len(row) <= column_index or row[column_index] is None:
        return None
    return _to_text(row[column_index])


def _missing_note(kind_label: str) -> str:
    return f"-- ({kind_label} 정의를 가져오지 못했습니다 - SHOW CREATE 권한 부족 등)"


def _normalize_newlines(text: str) -> str:
    """정의 안의 \\r\\n을 \\n으로 통일한다. 그대로 문자열에 넣고 Windows에서 텍스트 모드로
    쓰면 \\n이 다시 \\r\\n이 되어 \\r\\r\\n(줄이 이중으로 떨어짐)이 된다."""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def build_mysql_table_script(catalog: str, entries: List[dict]) -> str:
    # 테이블이 이름 순서로 나열되어 FK 참조 순서가 맞지 않을 수 있으므로 실행 중에는 FK 체크를 끈다.
    lines = [
        f"-- Schema Diff 백업 스크립트 (MySQL 테이블) - 카탈로그: {catalog}",
        f"USE {_q(catalog)};",
        "SET FOREIGN_KEY_CHECKS=0;",
        "",
    ]
    for e in sorted(entries, key=lambda x: (x["schema"], x["name"])):
        lines.append(f"-- {e['schema']}.{e['name']}")
        if e["ddl"] is None:
            lines.append(_missing_note("테이블"))
        else:
            # AUTO_INCREMENT=<현재값>은 서버마다 계속 달라지는 카운터라 스크립트에서는 뺀다.
            lines.append(_normalize_newlines(_AUTO_INCREMENT_OPTION_RE.sub("", e["ddl"])).rstrip() + ";")
        lines.append("")
    lines.append("SET FOREIGN_KEY_CHECKS=1;")
    lines.append("")
    return "\n".join(lines)


def build_mysql_view_script(catalog: str, entries: List[dict]) -> str:
    lines = [f"-- Schema Diff 백업 스크립트 (MySQL 뷰) - 카탈로그: {catalog}", f"USE {_q(catalog)};", ""]
    for e in sorted(entries, key=lambda x: (x["schema"], x["name"])):
        lines.append(f"-- {e['schema']}.{e['name']}")
        lines.append(_missing_note("뷰") if e["ddl"] is None else _normalize_newlines(e["ddl"]).rstrip() + ";")
        lines.append("")
    return "\n".join(lines)


def build_mysql_proc_script(catalog: str, entries: List[dict]) -> str:
    """프로시저 본문 안에 ';'가 있으므로 DELIMITER로 감싼다 (mysql 클라이언트/Workbench에서
    그대로 실행 가능)."""
    lines = [f"-- Schema Diff 백업 스크립트 (MySQL 프로시저) - 카탈로그: {catalog}", f"USE {_q(catalog)};", ""]
    for e in sorted(entries, key=lambda x: (x["schema"], x["name"])):
        lines.append(f"-- {e['schema']}.{e['name']}")
        if e["ddl"] is None:
            lines.append(_missing_note("프로시저"))
        else:
            lines.extend(["DELIMITER $$", _normalize_newlines(e["ddl"]).rstrip() + "$$", "DELIMITER ;"])
        lines.append("")
    return "\n".join(lines)


def save_mysql_backup_scripts(
    conn, out_dir: Path, catalog: str, server_label: str,
    tables: List[dict], procedures: List[dict], views: List[dict],
) -> Dict[str, Path]:
    """비교와 동일한 대상(방금 캡처한 tables/procedures/views 목록)을 SHOW CREATE로 백업한다.
    파일명은 MSSQL 백업과 같은 규칙(날짜 없음 - 재캡처 시 덮어씀)이다."""
    safe_catalog = sanitize_filename_component(catalog)
    safe_server = sanitize_filename_component(server_label)

    def collect(kind: str, items: List[dict]) -> List[dict]:
        return [
            {"schema": i["schema"], "name": i["name"], "ddl": _show_create(conn, kind, i["schema"], i["name"])}
            for i in items
        ]

    paths = {
        "tbl": out_dir / f"bak_{safe_server}_{safe_catalog}_tbl.sql",
        "sp": out_dir / f"bak_{safe_server}_{safe_catalog}_sp.sql",
        "view": out_dir / f"bak_{safe_server}_{safe_catalog}_view.sql",
    }
    paths["tbl"].write_text(build_mysql_table_script(catalog, collect("TABLE", tables)), encoding="utf-8")
    paths["sp"].write_text(build_mysql_proc_script(catalog, collect("PROCEDURE", procedures)), encoding="utf-8")
    paths["view"].write_text(build_mysql_view_script(catalog, collect("VIEW", views)), encoding="utf-8")
    return paths


def capture_mysql_catalog(
    conn,
    catalog: str,
    server_label: str,
    filters: FilterConfig,
    out_dir: Path,
    backup_enabled: bool = False,
    include_indexes: bool = False,
) -> Dict[str, Path]:
    """한 카탈로그(database)의 테이블/프로시저/뷰 스냅샷을 조회해 저장한다
    (테이블 형식 스냅샷은 만들지 않는다 - MySQL에는 없는 개념)."""
    tables = capture_mysql_tables(conn, filters, include_indexes=include_indexes)
    procedures = capture_mysql_procedures(conn, filters)
    views = capture_mysql_views(conn, filters)

    result: Dict[str, Path] = {
        "tbl": save_snapshot(out_dir, catalog, server_label, "tables",
                             build_snapshot("tables", server_label, catalog, tables, db_type="mysql")),
        "sp": save_snapshot(out_dir, catalog, server_label, "procedures",
                            build_snapshot("procedures", server_label, catalog, procedures, db_type="mysql")),
        "view": save_snapshot(out_dir, catalog, server_label, "views",
                              build_snapshot("views", server_label, catalog, views, db_type="mysql")),
    }
    if backup_enabled:
        backup_paths = save_mysql_backup_scripts(conn, out_dir, catalog, server_label, tables, procedures, views)
        result["backup_tbl"] = backup_paths["tbl"]
        result["backup_sp"] = backup_paths["sp"]
        result["backup_view"] = backup_paths["view"]
    return result
