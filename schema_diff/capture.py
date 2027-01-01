"""사용자 생성 테이블/프로시저/테이블 형식/뷰 메타데이터를 조회해서 스냅샷 JSON으로 저장한다."""

from __future__ import annotations

import datetime
import json
from pathlib import Path
from typing import Dict, List, Optional

from .config import FilterConfig, sanitize_filename_component
from .db import fetch_all

# 길이(length) 개념이 의미 있는 문자/이진 타입들
_LENGTH_TYPES = {
    "char", "varchar", "nchar", "nvarchar", "binary", "varbinary",
}
# 유니코드 타입은 max_length가 byte 단위(문자당 2바이트)로 내려오므로 2로 나눠야 문자 수가 됨
_UNICODE_TYPES = {"nchar", "nvarchar"}
# precision/scale이 의미 있는 숫자 타입
_PRECISION_SCALE_TYPES = {"decimal", "numeric"}
# precision(자릿수)만 의미 있는 시간 관련 타입
_PRECISION_ONLY_TYPES = {"datetime2", "time", "datetimeoffset"}


def format_data_type(row: dict) -> str:
    """sys.columns/sys.parameters 조회 결과 한 행을 'varchar(50)', 'decimal(10,2)' 같은
    표기로 정규화한다. 길이/정밀도까지 데이터 타입 비교 범위에 포함하기로 했으므로
    이 표기가 그대로 diff 비교 기준 문자열이 된다."""
    base = row["data_type"]
    max_length = row.get("max_length")
    precision = row.get("precision")
    scale = row.get("scale")

    if base in _LENGTH_TYPES and max_length is not None:
        if max_length == -1:
            return f"{base}(MAX)"
        length = max_length // 2 if base in _UNICODE_TYPES else max_length
        return f"{base}({length})"
    if base in _PRECISION_SCALE_TYPES and precision is not None:
        return f"{base}({precision},{scale})"
    if base in _PRECISION_ONLY_TYPES and precision is not None:
        return f"{base}({precision})"
    return base


_TABLES_SQL = """
SELECT
    s.name AS schema_name,
    t.name AS table_name,
    c.column_id AS ordinal,
    c.name AS column_name,
    ty.name AS data_type,
    c.max_length,
    c.precision,
    c.scale
FROM sys.tables t
JOIN sys.schemas s ON t.schema_id = s.schema_id
JOIN sys.columns c ON c.object_id = t.object_id
JOIN sys.types ty ON c.user_type_id = ty.user_type_id
WHERE t.is_ms_shipped = 0
ORDER BY s.name, t.name, c.column_id;
"""

_INDEXES_SQL = """
SELECT
    s.name AS schema_name,
    t.name AS table_name,
    i.index_id,
    i.name AS index_name,
    i.type_desc,
    i.is_unique,
    i.is_primary_key,
    i.is_unique_constraint,
    i.is_disabled,
    i.filter_definition,
    ic.key_ordinal,
    ic.index_column_id,
    ic.is_descending_key,
    ic.is_included_column,
    c.name AS column_name
FROM sys.tables t
JOIN sys.schemas s ON t.schema_id = s.schema_id
JOIN sys.indexes i ON i.object_id = t.object_id
JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
WHERE t.is_ms_shipped = 0
  AND i.type > 0
  AND i.is_hypothetical = 0
ORDER BY s.name, t.name, i.index_id, ic.key_ordinal, ic.index_column_id;
"""

_PROCS_SQL = """
SELECT
    s.name AS schema_name,
    p.name AS proc_name,
    p.object_id AS object_id,
    m.definition AS body
FROM sys.procedures p
JOIN sys.schemas s ON p.schema_id = s.schema_id
LEFT JOIN sys.sql_modules m ON m.object_id = p.object_id
WHERE p.is_ms_shipped = 0
ORDER BY s.name, p.name;
"""

_PARAMS_SQL = """
SELECT
    pr.object_id AS object_id,
    pa.parameter_id AS ordinal,
    pa.name AS param_name,
    ty.name AS data_type,
    pa.max_length,
    pa.precision,
    pa.scale,
    pa.is_output
FROM sys.parameters pa
JOIN sys.procedures pr ON pr.object_id = pa.object_id
JOIN sys.types ty ON pa.user_type_id = ty.user_type_id
WHERE pr.is_ms_shipped = 0
ORDER BY pa.object_id, pa.parameter_id;
"""

# 사용자 지정 테이블 형식(User-Defined Table Type, CREATE TYPE ... AS TABLE(...)).
# sys.table_types.type_table_object_id가 일반 테이블의 object_id와 똑같은 방식으로
# sys.columns 등과 조인되는 "그림자 테이블"을 가리킨다.
_TABLE_TYPES_SQL = """
SELECT
    s.name AS schema_name,
    tt.name AS type_name,
    c.column_id AS ordinal,
    c.name AS column_name,
    ty.name AS data_type,
    c.max_length,
    c.precision,
    c.scale
FROM sys.table_types tt
JOIN sys.schemas s ON tt.schema_id = s.schema_id
JOIN sys.columns c ON c.object_id = tt.type_table_object_id
JOIN sys.types ty ON c.user_type_id = ty.user_type_id
WHERE tt.is_user_defined = 1
ORDER BY s.name, tt.name, c.column_id;
"""


# 뷰(View, CREATE VIEW ... AS SELECT ...). 테이블 형식과 달리 뷰는 진짜 object_id를
# 가지고 있어서(그림자 테이블을 거칠 필요 없이) sys.columns와 일반 테이블처럼 곧바로
# 조인된다. 컬럼 구조는 이 쿼리로, 정의(SELECT 본문)는 프로시저와 동일하게
# sys.sql_modules.definition에서 별도 쿼리(_VIEW_DEFS_SQL)로 가져온다.
_VIEWS_SQL = """
SELECT
    s.name AS schema_name,
    v.name AS view_name,
    c.column_id AS ordinal,
    c.name AS column_name,
    ty.name AS data_type,
    c.max_length,
    c.precision,
    c.scale
FROM sys.views v
JOIN sys.schemas s ON v.schema_id = s.schema_id
JOIN sys.columns c ON c.object_id = v.object_id
JOIN sys.types ty ON c.user_type_id = ty.user_type_id
WHERE v.is_ms_shipped = 0
ORDER BY s.name, v.name, c.column_id;
"""

_VIEW_DEFS_SQL = """
SELECT
    s.name AS schema_name,
    v.name AS view_name,
    v.object_id AS object_id,
    m.definition AS body
FROM sys.views v
JOIN sys.schemas s ON v.schema_id = s.schema_id
LEFT JOIN sys.sql_modules m ON m.object_id = v.object_id
WHERE v.is_ms_shipped = 0
ORDER BY s.name, v.name;
"""


def _table_matches(schema: str, name: str, filters: FilterConfig) -> bool:
    # 테이블명 단독("TB_X")과 스키마 포함("dbo.TB_X") 둘 다 패턴 후보로 인정하되,
    # exclude/include 판정은 후보 전체를 놓고 한 번에 내린다 (table_ok()를 후보별로
    # 따로 호출해서 OR로 묶으면 "_*" 같은 exclude가 무력화되는 버그가 있었음).
    return filters.table_ok_any([name, f"{schema}.{name}"])


def _proc_matches(schema: str, name: str, filters: FilterConfig) -> bool:
    return filters.proc_ok_any([name, f"{schema}.{name}"])


def _table_type_matches(schema: str, name: str, filters: FilterConfig) -> bool:
    return filters.table_type_ok_any([name, f"{schema}.{name}"])


def _view_matches(schema: str, name: str, filters: FilterConfig) -> bool:
    return filters.view_ok_any([name, f"{schema}.{name}"])


def capture_indexes(conn) -> Optional[Dict[str, List[dict]]]:
    """테이블별 인덱스(PK/UNIQUE 제약 포함, 힙 제외)를 {"스키마.테이블": [인덱스...]}로 돌려준다.

    키 컬럼(key_ordinal > 0)과 INCLUDE/기타 컬럼을 나눠 담는다. 조회에 실패하면(예: 메타데이터
    권한 부족) None을 돌려주며, 이 경우 스냅샷에 인덱스 정보가 빠지고 비교 때 "인덱스는 비교하지
    않음"으로 안내된다 - 정보가 없는 것을 "인덱스가 없다"로 오해하지 않도록 빈 목록과 구분한다."""
    try:
        rows = fetch_all(conn, _INDEXES_SQL)
    except Exception:
        return None
    result: Dict[str, Dict[int, dict]] = {}
    for row in rows:
        key = f"{row['schema_name']}.{row['table_name']}"
        per_table = result.setdefault(key, {})
        ix = per_table.get(row["index_id"])
        if ix is None:
            ix = {
                "name": row["index_name"],
                "type": row["type_desc"],
                "unique": bool(row["is_unique"]),
                "pk": bool(row["is_primary_key"]),
                "unique_constraint": bool(row["is_unique_constraint"]),
                "disabled": bool(row["is_disabled"]),
                "filter": row["filter_definition"],
                "columns": [],
                "included": [],
            }
            per_table[row["index_id"]] = ix
        if row["key_ordinal"] and not row["is_included_column"]:
            ix["columns"].append({"name": row["column_name"], "desc": bool(row["is_descending_key"])})
        else:
            ix["included"].append(row["column_name"])
    return {k: [v[i] for i in sorted(v)] for k, v in result.items()}


def capture_tables(conn, filters: FilterConfig, include_indexes: bool = False) -> List[dict]:
    rows = fetch_all(conn, _TABLES_SQL)
    tables: Dict[str, dict] = {}
    order: List[str] = []
    for row in rows:
        schema, name = row["schema_name"], row["table_name"]
        if not _table_matches(schema, name, filters):
            continue
        key = f"{schema}.{name}"
        if key not in tables:
            tables[key] = {"schema": schema, "name": name, "columns": []}
            order.append(key)
        tables[key]["columns"].append({
            "ordinal": row["ordinal"],
            "name": row["column_name"],
            "data_type": format_data_type({
                "data_type": row["data_type"],
                "max_length": row["max_length"],
                "precision": row["precision"],
                "scale": row["scale"],
            }),
        })
    indexes = capture_indexes(conn) if include_indexes else None
    if indexes is not None:
        for k in order:
            tables[k]["indexes"] = indexes.get(k, [])
    return [tables[k] for k in order]


def capture_procedures(conn, filters: FilterConfig) -> List[dict]:
    proc_rows = fetch_all(conn, _PROCS_SQL)
    param_rows = fetch_all(conn, _PARAMS_SQL)

    params_by_obj: Dict[int, List[dict]] = {}
    for row in param_rows:
        params_by_obj.setdefault(row["object_id"], []).append({
            "ordinal": row["ordinal"],
            "name": row["param_name"],
            "data_type": format_data_type({
                "data_type": row["data_type"],
                "max_length": row["max_length"],
                "precision": row["precision"],
                "scale": row["scale"],
            }),
            "is_output": bool(row["is_output"]),
        })

    procedures = []
    for row in proc_rows:
        schema, name = row["schema_name"], row["proc_name"]
        if not _proc_matches(schema, name, filters):
            continue
        body = row["body"]
        procedures.append({
            "schema": schema,
            "name": name,
            "is_encrypted": body is None,
            "body": body if body is not None else "",
            "params": params_by_obj.get(row["object_id"], []),
        })
    return procedures


def capture_table_types(conn, filters: FilterConfig) -> List[dict]:
    rows = fetch_all(conn, _TABLE_TYPES_SQL)
    table_types: Dict[str, dict] = {}
    order: List[str] = []
    for row in rows:
        schema, name = row["schema_name"], row["type_name"]
        if not _table_type_matches(schema, name, filters):
            continue
        key = f"{schema}.{name}"
        if key not in table_types:
            table_types[key] = {"schema": schema, "name": name, "columns": []}
            order.append(key)
        table_types[key]["columns"].append({
            "ordinal": row["ordinal"],
            "name": row["column_name"],
            "data_type": format_data_type({
                "data_type": row["data_type"],
                "max_length": row["max_length"],
                "precision": row["precision"],
                "scale": row["scale"],
            }),
        })
    return [table_types[k] for k in order]


def capture_views(conn, filters: FilterConfig) -> List[dict]:
    """뷰(View)를 캡처한다. 컬럼 구조(_VIEWS_SQL)와 정의 본문(_VIEW_DEFS_SQL)을 각각
    조회해서 스키마.이름 키로 합친다 - 프로시저(본문+파라미터)와 같은 조합 방식이다.
    본문(body)도 스냅샷에 함께 저장해두는 이유: 뷰는 컬럼 구조가 그대로여도
    WHERE/JOIN 조건 등 정의 내용만 바뀌는 경우가 있어, 비교 시 프로시저처럼
    본문 자체도 비교 대상에 포함하기 위함이다."""
    def_rows = fetch_all(conn, _VIEW_DEFS_SQL)
    col_rows = fetch_all(conn, _VIEWS_SQL)

    columns_by_key: Dict[str, List[dict]] = {}
    for row in col_rows:
        key = f"{row['schema_name']}.{row['view_name']}"
        columns_by_key.setdefault(key, []).append({
            "ordinal": row["ordinal"],
            "name": row["column_name"],
            "data_type": format_data_type({
                "data_type": row["data_type"],
                "max_length": row["max_length"],
                "precision": row["precision"],
                "scale": row["scale"],
            }),
        })

    views = []
    for row in def_rows:
        schema, name = row["schema_name"], row["view_name"]
        if not _view_matches(schema, name, filters):
            continue
        key = f"{schema}.{name}"
        body = row["body"]
        views.append({
            "schema": schema,
            "name": name,
            "is_encrypted": body is None,
            "body": body if body is not None else "",
            "columns": columns_by_key.get(key, []),
        })
    return views


def build_snapshot(kind: str, server_label: str, catalog: str, items: list, db_type: str = "mssql") -> dict:
    snapshot = {
        "kind": kind,  # "tables" / "procedures" / "table_types" / "views"
        "server": server_label,
        "catalog": catalog,
        "captured_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "items": items,
    }
    if db_type != "mssql":
        # MSSQL 스냅샷은 예전 형식 그대로 두고(키 없음 = MSSQL), MySQL만 db_type을 기록한다.
        # 검증 시 MSSQL/MySQL 스냅샷끼리 비교하는 것을 막고 비교 규칙(dialect)을 고르는 데 쓴다.
        snapshot["db_type"] = db_type
    return snapshot


_SNAPSHOT_SUFFIX_BY_KIND = {
    "tables": "tbl",
    "procedures": "sp",
    "table_types": "tt",
    "views": "view",
}


def save_snapshot(out_dir: Path, catalog: str, server_label: str, kind: str, data: dict) -> Path:
    safe_catalog = sanitize_filename_component(catalog)
    safe_server = sanitize_filename_component(server_label)
    suffix = _SNAPSHOT_SUFFIX_BY_KIND.get(kind, kind)
    path = out_dir / f"{safe_catalog}_{safe_server}_{suffix}.json"
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def capture_catalog(
    conn,
    catalog: str,
    server_label: str,
    filters: FilterConfig,
    out_dir: Path,
    backup_enabled: bool = False,
    include_indexes: bool = False,
) -> Dict[str, Path]:
    """한 카탈로그에 대해 테이블/프로시저/테이블형식/뷰 스냅샷을 조회하고 파일로 저장한다.

    backup_enabled가 True이면, 방금 조회한 것과 완전히 동일한 대상(같은 tables/
    procedures/table_types/views 리스트)으로 CREATE 스크립트(.sql)도 함께 저장한다
    (DB 재조회 없음). 뷰는 프로시저와 마찬가지로 캡처 시점에 이미 정의(본문)까지
    갖고 있으므로 별도의 "full" 조회 없이 views 리스트를 그대로 백업에도 재사용한다.
    """
    tables = capture_tables(conn, filters, include_indexes=include_indexes)
    procedures = capture_procedures(conn, filters)
    table_types = capture_table_types(conn, filters)
    views = capture_views(conn, filters)

    tbl_snapshot = build_snapshot("tables", server_label, catalog, tables)
    sp_snapshot = build_snapshot("procedures", server_label, catalog, procedures)
    tt_snapshot = build_snapshot("table_types", server_label, catalog, table_types)
    view_snapshot = build_snapshot("views", server_label, catalog, views)

    tbl_path = save_snapshot(out_dir, catalog, server_label, "tables", tbl_snapshot)
    sp_path = save_snapshot(out_dir, catalog, server_label, "procedures", sp_snapshot)
    tt_path = save_snapshot(out_dir, catalog, server_label, "table_types", tt_snapshot)
    view_path = save_snapshot(out_dir, catalog, server_label, "views", view_snapshot)

    result: Dict[str, Path] = {"tbl": tbl_path, "sp": sp_path, "tt": tt_path, "view": view_path}

    if backup_enabled:
        # 백업 스크립트는 비교 스냅샷보다 훨씬 자세한 메타데이터(NULL 허용여부/
        # IDENTITY/DEFAULT/PK/UNIQUE/FK/CHECK/인덱스)가 필요해서 별도로 조회한다.
        # 대상(테이블/테이블형식 목록)은 비교와 동일한 filters를 그대로 적용해 동일하게 유지한다.
        from .backup import capture_full_table_types, capture_full_tables, save_backup_scripts
        full_tables = capture_full_tables(conn, filters)
        full_table_types = capture_full_table_types(conn, filters)
        backup_paths = save_backup_scripts(
            out_dir, catalog, server_label, full_tables, procedures, full_table_types, views
        )
        result["backup_tbl"] = backup_paths["tbl"]
        result["backup_sp"] = backup_paths["sp"]
        result["backup_tt"] = backup_paths["tt"]
        result["backup_view"] = backup_paths["view"]

    return result
