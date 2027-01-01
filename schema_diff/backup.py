"""테이블/프로시저 CREATE 스크립트 백업.

프로시저는 sys.sql_modules의 실제 정의(body)를 그대로 쓰므로 이미 완전한 스크립트다.

테이블은 다르다. 비교(diff)에는 테이블명/컬럼명/데이터타입만 쓰지만, 백업 스크립트는
"실제 SSMS에서 CREATE로 스크립트했을 때와 동일한 수준"이어야 하므로 비교 때보다 훨씬
많은 메타데이터(NULL 허용 여부, IDENTITY, DEFAULT 제약, PRIMARY KEY/UNIQUE 제약,
FOREIGN KEY, CHECK 제약, 인덱스)를 별도로 조회해서 채운다. 대상(어떤 테이블을 백업할지)은
비교와 동일하게 필터를 그대로 적용한다 - 즉 "대상"은 비교와 같고 "내용"은 비교보다 훨씬
자세하다.

완전히 SSMS 출력과 바이트 단위로 동일하지는 않다 (예: 인덱스 저장옵션 WITH(...),
파일그룹 배치 등 스토리지 관련 옵션은 생략) - 하지만 구조적으로 의미있는 요소
(컬럼/타입/NULL여부/식별자/기본값/기본키/유니크/외래키/체크제약/인덱스)는 전부 포함한다.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional

from .config import FilterConfig, sanitize_filename_component
from .db import fetch_all


def _q(identifier: str) -> str:
    return f"[{identifier}]"


# ---------------------------------------------------------------------------
# 테이블 전체 메타데이터 조회 (비교용 capture_tables보다 훨씬 자세함)
# ---------------------------------------------------------------------------

# 주의: sys.identity_columns.seed_value/increment_value는 sql_variant 타입이라
# pyodbc가 그대로 디코딩하지 못하고 "ODBC SQL type -16 is not yet supported"
# 오류로 죽는다. SQL에서 NVARCHAR로 캐스팅해서 문자열로 받아온다 (IDENTITY(seed,
# increment) 스크립트 생성에는 문자열이든 숫자든 상관없이 그대로 쓸 수 있음).
_FULL_COLUMNS_SQL = """
SELECT
    s.name AS schema_name,
    t.name AS table_name,
    c.column_id AS ordinal,
    c.name AS column_name,
    ty.name AS data_type,
    c.max_length,
    c.precision,
    c.scale,
    c.is_nullable,
    c.is_identity,
    CAST(ic.seed_value AS NVARCHAR(50)) AS seed_value,
    CAST(ic.increment_value AS NVARCHAR(50)) AS increment_value,
    c.is_computed,
    cc.definition AS computed_definition
FROM sys.tables t
JOIN sys.schemas s ON t.schema_id = s.schema_id
JOIN sys.columns c ON c.object_id = t.object_id
JOIN sys.types ty ON c.user_type_id = ty.user_type_id
LEFT JOIN sys.identity_columns ic ON ic.object_id = c.object_id AND ic.column_id = c.column_id
LEFT JOIN sys.computed_columns cc ON cc.object_id = c.object_id AND cc.column_id = c.column_id
WHERE t.is_ms_shipped = 0
ORDER BY s.name, t.name, c.column_id;
"""

_DEFAULT_CONSTRAINTS_SQL = """
SELECT
    dc.parent_object_id AS object_id,
    dc.parent_column_id AS column_id,
    dc.name AS constraint_name,
    dc.definition AS definition
FROM sys.default_constraints dc
JOIN sys.tables t ON t.object_id = dc.parent_object_id
WHERE t.is_ms_shipped = 0;
"""

_KEY_CONSTRAINTS_SQL = """
SELECT
    kc.parent_object_id AS object_id,
    kc.name AS constraint_name,
    kc.type AS constraint_type,
    i.type_desc AS index_type_desc,
    ic.key_ordinal,
    ic.is_descending_key,
    c.name AS column_name
FROM sys.key_constraints kc
JOIN sys.tables t ON t.object_id = kc.parent_object_id
JOIN sys.indexes i ON i.object_id = kc.parent_object_id AND i.index_id = kc.unique_index_id
JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
WHERE t.is_ms_shipped = 0
ORDER BY kc.parent_object_id, kc.name, ic.key_ordinal;
"""

_CHECK_CONSTRAINTS_SQL = """
SELECT
    cc.parent_object_id AS object_id,
    cc.name AS constraint_name,
    cc.definition AS definition
FROM sys.check_constraints cc
JOIN sys.tables t ON t.object_id = cc.parent_object_id
WHERE t.is_ms_shipped = 0;
"""

_FOREIGN_KEYS_SQL = """
SELECT
    fk.object_id AS fk_object_id,
    fk.name AS fk_name,
    fk.parent_object_id AS object_id,
    fk.delete_referential_action_desc AS delete_action,
    fk.update_referential_action_desc AS update_action,
    OBJECT_SCHEMA_NAME(fk.referenced_object_id) AS ref_schema,
    OBJECT_NAME(fk.referenced_object_id) AS ref_table,
    fkc.constraint_column_id AS ordinal,
    pc.name AS parent_column,
    rc.name AS ref_column
FROM sys.foreign_keys fk
JOIN sys.tables t ON t.object_id = fk.parent_object_id
JOIN sys.foreign_key_columns fkc ON fkc.constraint_object_id = fk.object_id
JOIN sys.columns pc ON pc.object_id = fkc.parent_object_id AND pc.column_id = fkc.parent_column_id
JOIN sys.columns rc ON rc.object_id = fkc.referenced_object_id AND rc.column_id = fkc.referenced_column_id
WHERE t.is_ms_shipped = 0
ORDER BY fk.object_id, fkc.constraint_column_id;
"""

_INDEXES_SQL = """
SELECT
    i.object_id AS object_id,
    i.name AS index_name,
    i.type_desc AS type_desc,
    i.is_unique AS is_unique,
    ic.key_ordinal,
    ic.index_column_id,
    ic.is_descending_key,
    ic.is_included_column,
    c.name AS column_name
FROM sys.indexes i
JOIN sys.tables t ON t.object_id = i.object_id
JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
WHERE t.is_ms_shipped = 0
  AND i.is_primary_key = 0
  AND i.is_unique_constraint = 0
  AND i.type_desc <> 'HEAP'
-- key_ordinal은 키 컬럼(1,2,3...)에만 의미가 있고 INCLUDE 컬럼은 전부 0으로
-- 내려오므로, key_ordinal만으로 정렬하면 INCLUDE(...) 컬럼 여러 개의 상대
-- 순서가 서버가 반환하는 임의 순서에 맡겨진다. index_column_id는 INCLUDE
-- 컬럼을 포함해 실제 정의 순서를 항상 반영하므로 tie-breaker로 추가한다.
ORDER BY i.object_id, i.index_id, ic.key_ordinal, ic.index_column_id;
"""


# ---------------------------------------------------------------------------
# 사용자 지정 테이블 형식(User-Defined Table Type) 전체 메타데이터 조회
#
# sys.table_types.type_table_object_id가 일반 테이블의 object_id와 같은 방식으로
# sys.columns/sys.default_constraints/sys.key_constraints/sys.check_constraints와
# 조인되는 "그림자 테이블"을 가리킨다. 다만 테이블 형식은:
#   - FOREIGN KEY를 지원하지 않는다 (그래서 FK 조회가 아예 없음).
#   - 생성 후 ALTER TYPE으로 제약을 추가할 수 없다 - PRIMARY KEY/UNIQUE/CHECK가
#     전부 CREATE TYPE ... AS TABLE(...) 본문 안에 인라인으로만 존재할 수 있다.
#     그래서 build_table_type_ddl_script()는 tables와 달리 ALTER 문을 전혀
#     만들지 않고 전부 CREATE TYPE 본문 안에 넣는다.
# ---------------------------------------------------------------------------

_FULL_TABLE_TYPE_COLUMNS_SQL = """
SELECT
    s.name AS schema_name,
    tt.name AS type_name,
    c.column_id AS ordinal,
    c.name AS column_name,
    ty.name AS data_type,
    c.max_length,
    c.precision,
    c.scale,
    c.is_nullable,
    c.is_identity,
    CAST(ic.seed_value AS NVARCHAR(50)) AS seed_value,
    CAST(ic.increment_value AS NVARCHAR(50)) AS increment_value
FROM sys.table_types tt
JOIN sys.schemas s ON tt.schema_id = s.schema_id
JOIN sys.columns c ON c.object_id = tt.type_table_object_id
JOIN sys.types ty ON c.user_type_id = ty.user_type_id
LEFT JOIN sys.identity_columns ic ON ic.object_id = c.object_id AND ic.column_id = c.column_id
WHERE tt.is_user_defined = 1
ORDER BY s.name, tt.name, c.column_id;
"""

_TABLE_TYPE_DEFAULT_CONSTRAINTS_SQL = """
SELECT
    dc.parent_object_id AS object_id,
    dc.parent_column_id AS column_id,
    dc.name AS constraint_name,
    dc.definition AS definition
FROM sys.default_constraints dc
JOIN sys.table_types tt ON tt.type_table_object_id = dc.parent_object_id
WHERE tt.is_user_defined = 1;
"""

_TABLE_TYPE_KEY_CONSTRAINTS_SQL = """
SELECT
    kc.parent_object_id AS object_id,
    kc.name AS constraint_name,
    kc.type AS constraint_type,
    i.type_desc AS index_type_desc,
    ic.key_ordinal,
    ic.is_descending_key,
    c.name AS column_name
FROM sys.key_constraints kc
JOIN sys.table_types tt ON tt.type_table_object_id = kc.parent_object_id
JOIN sys.indexes i ON i.object_id = kc.parent_object_id AND i.index_id = kc.unique_index_id
JOIN sys.index_columns ic ON ic.object_id = i.object_id AND ic.index_id = i.index_id
JOIN sys.columns c ON c.object_id = ic.object_id AND c.column_id = ic.column_id
WHERE tt.is_user_defined = 1
ORDER BY kc.parent_object_id, kc.name, ic.key_ordinal;
"""

_TABLE_TYPE_CHECK_CONSTRAINTS_SQL = """
SELECT
    cc.parent_object_id AS object_id,
    cc.name AS constraint_name,
    cc.definition AS definition
FROM sys.check_constraints cc
JOIN sys.table_types tt ON tt.type_table_object_id = cc.parent_object_id
WHERE tt.is_user_defined = 1;
"""


def _table_matches(schema: str, name: str, filters: FilterConfig) -> bool:
    # capture.py의 _table_matches와 동일한 이유로 table_ok_any()를 쓴다 (후보별로
    # table_ok()를 따로 호출해서 OR로 묶으면 "_*" 같은 exclude 패턴이 무력화됨).
    return filters.table_ok_any([name, f"{schema}.{name}"])


def _table_type_matches(schema: str, name: str, filters: FilterConfig) -> bool:
    return filters.table_type_ok_any([name, f"{schema}.{name}"])


def capture_full_tables(conn, filters: FilterConfig) -> List[dict]:
    """비교 대상과 동일한 필터를 적용해서, SSMS 수준으로 CREATE TABLE 스크립트를
    만들 수 있을 만큼 자세한 테이블 메타데이터를 조회한다."""
    from .capture import format_data_type  # 지연 import (순환참조 방지)

    col_rows = fetch_all(conn, _FULL_COLUMNS_SQL)
    default_rows = fetch_all(conn, _DEFAULT_CONSTRAINTS_SQL)
    key_rows = fetch_all(conn, _KEY_CONSTRAINTS_SQL)
    check_rows = fetch_all(conn, _CHECK_CONSTRAINTS_SQL)
    fk_rows = fetch_all(conn, _FOREIGN_KEYS_SQL)
    index_rows = fetch_all(conn, _INDEXES_SQL)

    # object_id -> table dict 를 만들기 위해 우선 스키마/이름을 알아야 함
    tables: Dict[int, dict] = {}
    order: List[int] = []
    obj_ids_by_key: Dict[str, int] = {}

    # 컬럼 조회 결과에는 object_id가 없으므로(스키마/테이블명만 있음), 우선
    # object_id를 얻기 위한 보조 조회를 한 번 더 한다.
    obj_id_rows = fetch_all(conn, """
        SELECT t.object_id, s.name AS schema_name, t.name AS table_name
        FROM sys.tables t JOIN sys.schemas s ON t.schema_id = s.schema_id
        WHERE t.is_ms_shipped = 0;
    """)
    schema_name_by_obj: Dict[int, tuple] = {}
    for r in obj_id_rows:
        key = f"{r['schema_name']}.{r['table_name']}".lower()
        obj_ids_by_key[key] = r["object_id"]
        schema_name_by_obj[r["object_id"]] = (r["schema_name"], r["table_name"])

    default_by_col: Dict[tuple, dict] = {
        (d["object_id"], d["column_id"]): d for d in default_rows
    }

    for row in col_rows:
        schema, name = row["schema_name"], row["table_name"]
        if not _table_matches(schema, name, filters):
            continue
        key = f"{schema}.{name}".lower()
        object_id = obj_ids_by_key.get(key)
        if object_id is None:
            continue
        if object_id not in tables:
            tables[object_id] = {
                "schema": schema, "name": name, "columns": [],
                "primary_key": None, "unique_constraints": [],
                "check_constraints": [], "foreign_keys": [], "indexes": [],
            }
            order.append(object_id)

        default = default_by_col.get((object_id, row["ordinal"]))
        tables[object_id]["columns"].append({
            "ordinal": row["ordinal"],
            "name": row["column_name"],
            "data_type": format_data_type({
                "data_type": row["data_type"],
                "max_length": row["max_length"],
                "precision": row["precision"],
                "scale": row["scale"],
            }),
            "is_nullable": bool(row["is_nullable"]),
            "is_identity": bool(row["is_identity"]),
            "identity_seed": row["seed_value"],
            "identity_increment": row["increment_value"],
            "is_computed": bool(row["is_computed"]),
            "computed_definition": row["computed_definition"],
            "default_name": default["constraint_name"] if default else None,
            "default_definition": default["definition"] if default else None,
        })

    # PK/UNIQUE
    key_groups: Dict[tuple, dict] = {}
    for row in key_rows:
        object_id = row["object_id"]
        if object_id not in tables:
            continue
        gkey = (object_id, row["constraint_name"])
        if gkey not in key_groups:
            key_groups[gkey] = {
                "name": row["constraint_name"],
                "type": row["constraint_type"].strip(),  # 'PK' or 'UQ'
                "index_type_desc": row["index_type_desc"],
                "columns": [],
            }
        key_groups[gkey]["columns"].append({
            "name": row["column_name"], "descending": bool(row["is_descending_key"]),
        })
    for (object_id, _name), group in key_groups.items():
        if group["type"] == "PK":
            tables[object_id]["primary_key"] = group
        else:
            tables[object_id]["unique_constraints"].append(group)

    # CHECK
    for row in check_rows:
        object_id = row["object_id"]
        if object_id not in tables:
            continue
        tables[object_id]["check_constraints"].append({
            "name": row["constraint_name"], "definition": row["definition"],
        })

    # FOREIGN KEY
    fk_groups: Dict[tuple, dict] = {}
    for row in fk_rows:
        object_id = row["object_id"]
        if object_id not in tables:
            continue
        gkey = (object_id, row["fk_name"])
        if gkey not in fk_groups:
            fk_groups[gkey] = {
                "name": row["fk_name"],
                "ref_schema": row["ref_schema"], "ref_table": row["ref_table"],
                "delete_action": row["delete_action"], "update_action": row["update_action"],
                "columns": [], "ref_columns": [],
            }
        fk_groups[gkey]["columns"].append(row["parent_column"])
        fk_groups[gkey]["ref_columns"].append(row["ref_column"])
    for (object_id, _name), group in fk_groups.items():
        tables[object_id]["foreign_keys"].append(group)

    # 인덱스 (PK/UNIQUE 제약과 겹치지 않는 것만)
    idx_groups: Dict[tuple, dict] = {}
    for row in index_rows:
        object_id = row["object_id"]
        if object_id not in tables:
            continue
        gkey = (object_id, row["index_name"])
        if gkey not in idx_groups:
            idx_groups[gkey] = {
                "name": row["index_name"], "type_desc": row["type_desc"],
                "is_unique": bool(row["is_unique"]), "columns": [], "included": [],
            }
        if row["is_included_column"]:
            idx_groups[gkey]["included"].append(row["column_name"])
        else:
            idx_groups[gkey]["columns"].append({
                "name": row["column_name"], "descending": bool(row["is_descending_key"]),
            })
    for (object_id, _name), group in idx_groups.items():
        tables[object_id]["indexes"].append(group)

    return [tables[oid] for oid in order]


def capture_full_table_types(conn, filters: FilterConfig) -> List[dict]:
    """비교 대상과 동일한 필터를 적용해서, CREATE TYPE ... AS TABLE(...) 스크립트를
    만들 수 있을 만큼 자세한 테이블 형식 메타데이터를 조회한다. FK/인덱스(별도)는
    테이블 형식에 존재하지 않으므로 조회하지 않는다."""
    from .capture import format_data_type  # 지연 import (순환참조 방지)

    col_rows = fetch_all(conn, _FULL_TABLE_TYPE_COLUMNS_SQL)
    default_rows = fetch_all(conn, _TABLE_TYPE_DEFAULT_CONSTRAINTS_SQL)
    key_rows = fetch_all(conn, _TABLE_TYPE_KEY_CONSTRAINTS_SQL)
    check_rows = fetch_all(conn, _TABLE_TYPE_CHECK_CONSTRAINTS_SQL)

    table_types: Dict[int, dict] = {}
    order: List[int] = []
    obj_ids_by_key: Dict[str, int] = {}

    obj_id_rows = fetch_all(conn, """
        SELECT tt.type_table_object_id AS object_id, s.name AS schema_name, tt.name AS type_name
        FROM sys.table_types tt JOIN sys.schemas s ON tt.schema_id = s.schema_id
        WHERE tt.is_user_defined = 1;
    """)
    for r in obj_id_rows:
        key = f"{r['schema_name']}.{r['type_name']}".lower()
        obj_ids_by_key[key] = r["object_id"]

    default_by_col: Dict[tuple, dict] = {
        (d["object_id"], d["column_id"]): d for d in default_rows
    }

    for row in col_rows:
        schema, name = row["schema_name"], row["type_name"]
        if not _table_type_matches(schema, name, filters):
            continue
        key = f"{schema}.{name}".lower()
        object_id = obj_ids_by_key.get(key)
        if object_id is None:
            continue
        if object_id not in table_types:
            table_types[object_id] = {
                "schema": schema, "name": name, "columns": [],
                "primary_key": None, "unique_constraints": [],
                "check_constraints": [],
            }
            order.append(object_id)

        default = default_by_col.get((object_id, row["ordinal"]))
        table_types[object_id]["columns"].append({
            "ordinal": row["ordinal"],
            "name": row["column_name"],
            "data_type": format_data_type({
                "data_type": row["data_type"],
                "max_length": row["max_length"],
                "precision": row["precision"],
                "scale": row["scale"],
            }),
            "is_nullable": bool(row["is_nullable"]),
            "is_identity": bool(row["is_identity"]),
            "identity_seed": row["seed_value"],
            "identity_increment": row["increment_value"],
            "default_name": default["constraint_name"] if default else None,
            "default_definition": default["definition"] if default else None,
        })

    # PK/UNIQUE
    key_groups: Dict[tuple, dict] = {}
    for row in key_rows:
        object_id = row["object_id"]
        if object_id not in table_types:
            continue
        gkey = (object_id, row["constraint_name"])
        if gkey not in key_groups:
            key_groups[gkey] = {
                "name": row["constraint_name"],
                "type": row["constraint_type"].strip(),  # 'PK' or 'UQ'
                "index_type_desc": row["index_type_desc"],
                "columns": [],
            }
        key_groups[gkey]["columns"].append({
            "name": row["column_name"], "descending": bool(row["is_descending_key"]),
        })
    for (object_id, _name), group in key_groups.items():
        if group["type"] == "PK":
            table_types[object_id]["primary_key"] = group
        else:
            table_types[object_id]["unique_constraints"].append(group)

    # CHECK
    for row in check_rows:
        object_id = row["object_id"]
        if object_id not in table_types:
            continue
        table_types[object_id]["check_constraints"].append({
            "name": row["constraint_name"], "definition": row["definition"],
        })

    return [table_types[oid] for oid in order]


# ---------------------------------------------------------------------------
# DDL 스크립트 조립
# ---------------------------------------------------------------------------

def _col_def_line(c: dict) -> str:
    # 테이블 형식 컬럼에는 계산 열(computed column) 개념이 없어 이 키가 아예
    # 없을 수 있으므로 .get()으로 안전하게 조회한다.
    if c.get("is_computed"):
        return f"    {_q(c['name'])} AS {c['computed_definition']}"

    parts = [f"    {_q(c['name'])} {c['data_type']}"]
    if c["is_identity"]:
        seed = c["identity_seed"] if c["identity_seed"] is not None else 1
        incr = c["identity_increment"] if c["identity_increment"] is not None else 1
        parts.append(f"IDENTITY({seed},{incr})")
    parts.append("NULL" if c["is_nullable"] else "NOT NULL")
    if c["default_definition"] is not None:
        dname = f" {_q(c['default_name'])}" if c["default_name"] else ""
        parts.append(f"CONSTRAINT{dname} DEFAULT {c['default_definition']}")
    return " ".join(parts)


def _key_constraint_line(constraint: dict, kind: str) -> str:
    cols = ", ".join(f"{_q(c['name'])} {'DESC' if c['descending'] else 'ASC'}" for c in constraint["columns"])
    keyword = "PRIMARY KEY" if kind == "PK" else "UNIQUE"
    return f" CONSTRAINT {_q(constraint['name'])} {keyword} {constraint['index_type_desc']} ({cols})"


def build_table_ddl_script(catalog: str, tables: List[dict]) -> str:
    """실제 SSMS의 'CREATE To' 스크립트에 준하는 수준으로 컬럼/NULL여부/IDENTITY/
    DEFAULT/PRIMARY KEY/UNIQUE/CHECK/FOREIGN KEY/인덱스를 포함한다. 인덱스 저장옵션
    (WITH(...)), 파일그룹 배치 등 스토리지 전용 옵션은 생략한다."""
    lines = [
        f"-- Schema Diff 백업 스크립트 (테이블) - 카탈로그: {catalog}",
        "-- 비교 대상과 동일한 테이블 목록에 대해, SSMS 'CREATE To' 수준의 전체 구조를 담습니다.",
        "-- (인덱스 저장옵션 WITH(...), 파일그룹 배치 등 스토리지 전용 옵션은 생략)",
        "",
    ]

    check_stmts: List[str] = []
    fk_stmts: List[str] = []
    index_stmts: List[str] = []

    for t in sorted(tables, key=lambda x: (x["schema"], x["name"])):
        full_name = f"{_q(t['schema'])}.{_q(t['name'])}"
        lines.append(f"-- {t['schema']}.{t['name']}")
        cols = sorted(t["columns"], key=lambda c: c["ordinal"])
        body_lines = [_col_def_line(c) for c in cols]
        if t["primary_key"]:
            body_lines.append(_key_constraint_line(t["primary_key"], "PK"))
        for uq in t["unique_constraints"]:
            body_lines.append(_key_constraint_line(uq, "UQ"))

        lines.append(f"CREATE TABLE {full_name} (")
        lines.append(",\n".join(body_lines))
        lines.append(");")
        lines.append("GO")
        lines.append("")

        for ck in t["check_constraints"]:
            check_stmts.append(
                f"ALTER TABLE {full_name} ADD CONSTRAINT {_q(ck['name'])} CHECK {ck['definition']};\nGO\n"
            )

        for idx in t["indexes"]:
            unique_kw = "UNIQUE " if idx["is_unique"] else ""
            cols_sql = ", ".join(f"{_q(c['name'])} {'DESC' if c['descending'] else 'ASC'}" for c in idx["columns"])
            include_sql = ""
            if idx["included"]:
                include_sql = " INCLUDE (" + ", ".join(_q(c) for c in idx["included"]) + ")"
            index_stmts.append(
                f"CREATE {unique_kw}{idx['type_desc']} INDEX {_q(idx['name'])} "
                f"ON {full_name} ({cols_sql}){include_sql};\nGO\n"
            )

        for fk in t["foreign_keys"]:
            cols_sql = ", ".join(_q(c) for c in fk["columns"])
            ref_cols_sql = ", ".join(_q(c) for c in fk["ref_columns"])
            ref_full = f"{_q(fk['ref_schema'])}.{_q(fk['ref_table'])}"
            on_delete = f" ON DELETE {fk['delete_action'].replace('_', ' ')}" if fk["delete_action"] != "NO_ACTION" else ""
            on_update = f" ON UPDATE {fk['update_action'].replace('_', ' ')}" if fk["update_action"] != "NO_ACTION" else ""
            fk_stmts.append(
                f"ALTER TABLE {full_name} ADD CONSTRAINT {_q(fk['name'])} "
                f"FOREIGN KEY ({cols_sql}) REFERENCES {ref_full} ({ref_cols_sql}){on_delete}{on_update};\nGO\n"
            )

    if check_stmts:
        lines.append("-- CHECK 제약")
        lines.extend(check_stmts)
    if index_stmts:
        lines.append("-- 인덱스")
        lines.extend(index_stmts)
    if fk_stmts:
        lines.append("-- FOREIGN KEY (모든 테이블 생성 후 마지막에 적용)")
        lines.extend(fk_stmts)

    return "\n".join(lines)


def build_table_type_ddl_script(catalog: str, table_types: List[dict]) -> str:
    """CREATE TYPE ... AS TABLE(...) 스크립트를 만든다. 테이블과 달리 PRIMARY KEY/
    UNIQUE/CHECK 제약을 전부 본문 안에 인라인으로 넣는다 - ALTER TYPE으로는
    생성 후 제약을 추가할 수 없기 때문이다 (FOREIGN KEY/인덱스는 테이블 형식이
    지원하지 않으므로 애초에 없음)."""
    lines = [
        f"-- Schema Diff 백업 스크립트 (사용자 지정 테이블 형식) - 카탈로그: {catalog}",
        "-- 테이블 형식은 생성 후 ALTER TYPE으로 제약을 추가할 수 없으므로,",
        "-- PRIMARY KEY/UNIQUE/CHECK 제약을 전부 CREATE TYPE 본문에 인라인으로 포함합니다.",
        "-- (FOREIGN KEY와 별도 인덱스는 테이블 형식이 지원하지 않아 생성하지 않습니다)",
        "",
    ]

    for t in sorted(table_types, key=lambda x: (x["schema"], x["name"])):
        full_name = f"{_q(t['schema'])}.{_q(t['name'])}"
        lines.append(f"-- {t['schema']}.{t['name']}")
        cols = sorted(t["columns"], key=lambda c: c["ordinal"])
        body_lines = [_col_def_line(c) for c in cols]
        if t["primary_key"]:
            body_lines.append(_key_constraint_line(t["primary_key"], "PK"))
        for uq in t["unique_constraints"]:
            body_lines.append(_key_constraint_line(uq, "UQ"))
        for ck in t["check_constraints"]:
            body_lines.append(f" CONSTRAINT {_q(ck['name'])} CHECK {ck['definition']}")

        lines.append(f"CREATE TYPE {full_name} AS TABLE (")
        lines.append(",\n".join(body_lines))
        lines.append(");")
        lines.append("GO")
        lines.append("")

    return "\n".join(lines)


_LEADING_SKIP_RE = re.compile(r"\A(?:\s|--[^\n]*|/\*.*?\*/)*", re.DOTALL)
_NAME_PART = r"(?:\[[^\]]*\]|\"[^\"]*\"|[\w#@$]+)"
_MODULE_HEADER_RE = re.compile(
    r"(?P<kw>create(?:\s+or\s+alter)?|alter)(?P<sp1>\s+)(?P<obj>procedure|proc|view)(?P<sp2>\s*)"
    r"(?P<name>" + _NAME_PART + r"(?:\s*\.\s*" + _NAME_PART + r")*)",
    re.IGNORECASE,
)


def _unquote_part(part: str) -> str:
    part = part.strip()
    if len(part) >= 2 and ((part[0] == "[" and part[-1] == "]") or (part[0] == '"' and part[-1] == '"')):
        return part[1:-1]
    return part


def _module_script_text(body: str, schema: str, name: str) -> str:
    """프로시저/뷰 정의(body)를 스크립트에 넣을 텍스트로 만든다.

    1) 줄바꿈을 \\n 하나로 통일한다. 정의에는 \\r\\n이 들어 있는데 그대로 문자열에 넣고
       텍스트 모드로 파일을 쓰면 Windows가 \\n을 다시 \\r\\n으로 바꿔 \\r\\r\\n(줄이 이중으로
       떨어지는 현상)이 된다.
    2) sp_rename으로 이름을 바꾼 개체는 sys.sql_modules 정의에 옛 이름이 그대로 남아 있어서
       (예: 개체는 sp_a_set인데 정의는 CREATE PROCEDURE sp_a_get) 그대로 실행하면 엉뚱한
       이름으로 만들어지거나 이미 있는 개체와 충돌한다. 선언부의 이름이 현재 이름과 다를
       때만 현재 이름([스키마].[이름])으로 바꾼다. 정의가 ALTER로 시작하는 경우(빈 DB에서
       실행하면 오류)도 CREATE로 바꾼다. 바꾼 경우에는 그 사실을 주석으로 남긴다.
       이름이 같고 CREATE인 일반적인 경우에는 줄바꿈 통일 외에 본문을 바꾸지 않는다."""
    text = body.replace("\r\n", "\n").replace("\r", "\n").rstrip()
    start = _LEADING_SKIP_RE.match(text).end()
    m = _MODULE_HEADER_RE.match(text, start)
    if not m:
        return text
    parts = re.findall(_NAME_PART, m.group("name"))
    declared_name = _unquote_part(parts[-1]) if parts else ""
    declared_schema = _unquote_part(parts[-2]) if len(parts) >= 2 else ""
    name_differs = declared_name.lower() != name.lower()
    schema_differs = bool(declared_schema) and declared_schema.lower() != schema.lower()
    is_alter = m.group("kw").lower() == "alter"
    if not (name_differs or schema_differs or is_alter):
        return text
    kw = m.group("kw")
    new_kw = "CREATE" if is_alter else kw
    new_name = f"[{schema}].[{name}]" if (name_differs or schema_differs) else m.group("name")
    notes = []
    if name_differs or schema_differs:
        notes.append(
            f"-- 주의: 원본 정의의 선언 이름({m.group('name')})이 현재 개체 이름({schema}.{name})과 달라 "
            "(sp_rename 이력) 현재 이름으로 바꿔 기록했습니다."
        )
    if is_alter:
        notes.append("-- 주의: 원본 정의가 ALTER로 시작해 빈 DB에서도 실행되도록 CREATE로 바꿔 기록했습니다.")
    rewritten = text[:m.start()] + new_kw + m.group("sp1") + m.group("obj") + m.group("sp2") + (
        " " if not m.group("sp2") else "") + new_name + text[m.end():]
    return "\n".join(notes + [rewritten])


def build_proc_ddl_script(catalog: str, procedures: List[dict]) -> str:
    lines = [
        f"-- Schema Diff 백업 스크립트 (프로시저) - 카탈로그: {catalog}",
        "",
    ]
    for p in sorted(procedures, key=lambda x: (x["schema"], x["name"])):
        lines.append(f"-- {p['schema']}.{p['name']}")
        if p.get("is_encrypted"):
            lines.append("-- 암호화(WITH ENCRYPTION)된 프로시저라 본문을 추출할 수 없습니다 (존재만 기록).")
        else:
            lines.append(_module_script_text(p["body"], p["schema"], p["name"]))
        lines.append("GO")
        lines.append("")
    return "\n".join(lines)


def build_view_ddl_script(catalog: str, views: List[dict]) -> str:
    """뷰(View)는 프로시저와 마찬가지로 sys.sql_modules의 실제 정의
    (CREATE VIEW ... AS ...)를 그대로 쓰므로 이미 완전한 스크립트다 - 테이블처럼
    별도 메타데이터를 조회해 재조립할 필요가 없다."""
    lines = [
        f"-- Schema Diff 백업 스크립트 (뷰) - 카탈로그: {catalog}",
        "",
    ]
    for v in sorted(views, key=lambda x: (x["schema"], x["name"])):
        lines.append(f"-- {v['schema']}.{v['name']}")
        if v.get("is_encrypted"):
            lines.append("-- 암호화(WITH ENCRYPTION)된 뷰라 정의를 추출할 수 없습니다 (존재만 기록).")
        else:
            lines.append(_module_script_text(v["body"], v["schema"], v["name"]))
        lines.append("GO")
        lines.append("")
    return "\n".join(lines)


def save_backup_scripts(
    out_dir: Path,
    catalog: str,
    server_label: str,
    full_tables: List[dict],
    procedures: List[dict],
    full_table_types: Optional[List[dict]] = None,
    views: Optional[List[dict]] = None,
) -> Dict[str, Path]:
    # 파일명에 날짜를 넣지 않는다: 같은 서버 폴더에서 재캡처할 때마다 예전 백업이
    # 쌓이지 않고 항상 최신 것 하나로 덮어써지도록 하기 위함 (스냅샷 JSON과 동일한
    # 정책 - 사용자는 어차피 비교가 끝나면 스펙 폴더 전체를 zip으로 따로 보관함).
    safe_catalog = sanitize_filename_component(catalog)
    safe_server = sanitize_filename_component(server_label)

    tbl_path = out_dir / f"bak_{safe_server}_{safe_catalog}_tbl.sql"
    sp_path = out_dir / f"bak_{safe_server}_{safe_catalog}_sp.sql"
    tt_path = out_dir / f"bak_{safe_server}_{safe_catalog}_tt.sql"
    view_path = out_dir / f"bak_{safe_server}_{safe_catalog}_view.sql"

    tbl_path.write_text(build_table_ddl_script(catalog, full_tables), encoding="utf-8")
    sp_path.write_text(build_proc_ddl_script(catalog, procedures), encoding="utf-8")
    tt_path.write_text(build_table_type_ddl_script(catalog, full_table_types or []), encoding="utf-8")
    view_path.write_text(build_view_ddl_script(catalog, views or []), encoding="utf-8")

    return {"tbl": tbl_path, "sp": sp_path, "tt": tt_path, "view": view_path}
