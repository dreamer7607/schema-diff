"""테이블/프로시저/테이블형식/뷰 구조 비교 엔진.

텍스트(raw) diff가 아니라 이름을 키로 한 매칭 방식을 사용한다:
1) 이름 집합 비교로 추가(added)/삭제(removed) 먼저 분리
2) 공통 항목은 속성(데이터 타입 등)을 비교해서 변경(changed) 분리
3) 이름/속성이 완전히 같은 항목들만 모아 순서(위치) 비교 -> 순서만 다른 경우(reordered) 분리

컬럼/파라미터명은 대소문자 구분 없이 매칭한다 (서버 collation 차이 대응).
"""

from __future__ import annotations

import re
from typing import Iterable, List, Tuple

_WS_RE = re.compile(r"\s+")
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"--.*$")
# CREATE/ALTER PROCEDURE 선언 줄: 줄 전체를 비교에서 제외한다.
# 키워드 뒤 공백 유무("CREATE procedure[dbo].[x]"처럼 붙여 쓴 것), 대소문자,
# 대괄호/스키마 표기, CREATE/ALTER/CREATE OR ALTER 차이는 모두 순수 스타일 차이이고
# 객체명은 리포트에 이미 따로 표시되며 파라미터는 별도로 비교되므로 무시한다.
# (\s+ 대신 \b로 키워드 경계만 확인 - 공백 없이 붙여 쓴 경우도 잡기 위함)
_PROC_HEADER_RE = re.compile(
    r"^(create(\s+or\s+alter)?|alter)\s+(procedure|proc)\b", re.IGNORECASE
)
# CREATE/ALTER VIEW 선언부(키워드 + 객체명)만 제거한다 - 줄 전체가 아니라 앞부분만.
# 뷰는 마지막으로 ALTER VIEW로 수정되면 sys.sql_modules.definition에 "ALTER VIEW"
# 텍스트가 그대로 저장되므로, 한쪽은 CREATE VIEW 다른 쪽은 ALTER VIEW인 경우 키워드
# 차이만으로 "본문이 다름"이 오탐될 수 있어 무시한다.
# 줄 전체를 지우지 않는 이유: "CREATE VIEW x AS SELECT ..."처럼 짧은 뷰는 선언부와
# 실제 쿼리가 한 줄에 같이 있는 경우가 흔해서, 줄 전체를 지우면 WHERE 조건 같은
# 진짜 변경을 놓친다. 객체명은 [a].[b] / "a"."b" / a.b 형태를 모두 허용하고,
# 키워드 뒤 공백이 없어도("CREATE VIEW[dbo].[v]") 인식한다.
_NAME_PART = r"(?:\[[^\]]*\]|\"[^\"]*\"|[\w#@$]+)"
_VIEW_HEADER_PREFIX_RE = re.compile(
    r"^(create(\s+or\s+alter)?|alter)\s+view\b\s*(?:" + _NAME_PART + r"(?:\s*\.\s*" + _NAME_PART + r")*)?\s*",
    re.IGNORECASE,
)
# MySQL 프로시저의 로그용 변수 선언 "declare v_proc_name varchar(100) default '프로시저명';"
# - 다른 프로시저를 복사해 만들면서 문자열(자기 이름)만 안 고친 경우가 많고, 로직과 무관해서
# 이 줄만 비교에서 제외한다. 변수명이 v_proc_name이고 default가 문자열 리터럴인 선언 한 줄에만
# 적용되며(MySQL 전용, MSSQL 비교에는 영향 없음), 다른 변수/다른 형태의 줄은 그대로 비교한다.
_MYSQL_PROC_NAME_DECL_RE = re.compile(
    r"^declare\s+v_proc_name\s+\w+(\s*\(\s*\d+\s*\))?\s+default\s+'(?:[^']|'')*'\s*;?\s*$",
    re.IGNORECASE,
)
_END_SEMICOLON_RE = re.compile(r"\bend\s*;")
# SSMS가 자동으로 붙이는 보일러플레이트 - 로직에 영향 없는 스타일 차이로 취급
_SET_BOILERPLATE_RE = re.compile(r"^\s*set\s+(ansi_nulls|quoted_identifier)\s+(on|off)\s*;?\s*$", re.IGNORECASE)


def meaningful_body_lines(text: str, dialect: str = "mssql", schema: str = "") -> List[Tuple[str, str]]:
    """프로시저(또는 뷰) 본문에서 비교에 의미 없는 부분을 제거하고, 실제로 비교
    대상이 되는 줄만 (원본 줄, 정규화된 줄) 쌍의 리스트로 반환한다.

    제거 대상: 빈 줄, 줄/블록 주석, SET ANSI_NULLS/QUOTED_IDENTIFIER 보일러플레이트,
    CREATE/ALTER PROCEDURE(또는 VIEW) 선언부(키워드+객체명만 - 같은 줄에 실제 쿼리가
    이어지면 그 부분은 그대로 남겨서 비교한다). 정규화는 대괄호(식별자 표기용)
    제거 + 공백 연속 축약 + 대소문자 무시로 한다.

    dialect="mysql_view_strict"는 mysql_view와 같지만 괄호를 남긴다(괄호만 다른 뷰 집계용).
    dialect="mysql_view"는 "mysql" 규칙에 더해 MySQL 뷰 정의의 버전별 재작성 차이를 흡수하는
    공통 형태 변환(_canonical_mysql_view_line)을 쓴다 - schema는 그 변환에서 database명
    접두어를 지우는 데 쓴다.
    dialect="mysql"이면 MySQL 규칙을 쓴다: 줄 주석은 `-- `와 `#` 둘 다(따옴표 안의
    문자열은 건드리지 않음 - MSSQL에서는 `#`이 임시 테이블 접두어라 이 규칙을 쓰면
    안 된다), 식별자 표기는 대괄호 대신 백틱(`)을 제거한다."""
    if not text:
        return []
    if dialect.startswith("mysql"):
        without_block_comments = _strip_mysql_block_comments(text)
    else:
        without_block_comments = _BLOCK_COMMENT_RE.sub("", text)
    result: List[Tuple[str, str]] = []
    for raw_line in without_block_comments.splitlines():
        if dialect.startswith("mysql"):
            line = _strip_mysql_line_comment(raw_line)
        else:
            line = _LINE_COMMENT_RE.sub("", raw_line)
        stripped = line.strip()
        if not stripped:
            continue
        if _SET_BOILERPLATE_RE.match(stripped):
            continue
        if _PROC_HEADER_RE.match(stripped):
            continue
        header_match = _VIEW_HEADER_PREFIX_RE.match(stripped)
        if header_match:
            stripped = stripped[header_match.end():].strip()
            if not stripped:
                continue
        if dialect == "mysql" and _MYSQL_PROC_NAME_DECL_RE.match(stripped):
            continue
        if dialect.startswith("mysql"):
            normalized = " ".join(stripped.replace("`", "").split()).lower()
            if dialect in ("mysql_view", "mysql_view_strict"):
                normalized = _canonical_mysql_view_line(normalized, schema, keep_parens=dialect == "mysql_view_strict")
        else:
            normalized = " ".join(stripped.replace("[", "").replace("]", "").split()).lower()
        # 블록 끝의 "end;"와 "end"는 기능이 같다(MSSQL은 ';'가 선택, 마지막 END 뒤 ';'는 표기 차이).
        # 이 경우만 맞춘다 - 다른 곳의 ';'는 놓치면 안 되는 차이일 수 있어 그대로 비교한다
        # ("end if;"/"end while;"처럼 end 뒤에 다른 단어가 오는 것도 건드리지 않는다).
        normalized = _END_SEMICOLON_RE.sub("end", normalized)
        if not normalized:
            continue
        result.append((raw_line, normalized))
    return result


# --- MySQL 뷰 정의 정규화 (dialect="mysql_view") --------------------------------
# MySQL은 뷰를 만들 때 쓴 원문을 보관하지 않고 자기 방식으로 다시 쓴 정의를 저장하며,
# 그 재작성 방식이 5.7(Aurora MySQL 2 포함)과 8.0이 서로 다르다. 그래서 같은 뷰도 두
# 버전에서 표기가 달라 "본문이 다름"으로 오탐된다. 이를 막으려고 버전마다 달라질 수
# 있는 표기를 지워 공통 형태로 맞춘 뒤 비교한다(프로시저는 원문 그대로 저장되므로
# 이 규칙을 쓰지 않는다).
# - 문자셋 접두어: 8.0은 문자열을 _utf8mb4'abc'로, 5.7은 'abc'(또는 _utf8'abc')로 쓴다.
_MYSQL_INTRODUCER_RE = re.compile(r"(?<![\w])_[a-z][a-z0-9]*(?=\x00)")  # 리터럴 자리표시자 바로 앞
# - cast(.. as char charset utf8mb4), convert(.. using utf8) 같은 문자셋 지정
_MYSQL_CHARSET_RE = re.compile(
    r"\b(?:character\s+set|charset)\s+\w+|\busing\s+(?:utf8mb4|utf8mb3|utf8|latin1|ascii|binary)\b"
)
# - 연산자 표기: != 는 <> 로 통일하고 연산자 주변 공백을 통일
_MYSQL_NEQ_RE = re.compile(r"!=")
_MYSQL_OPERATOR_SPACE_RE = re.compile(r"\s*(<=>|<=|>=|<>|=|<|>|,)\s*")
# - 괄호: 5.7/8.0이 조건식/JOIN에 붙이는 괄호의 양이 다르다. 괄호는 전부 공백으로 바꿔
#   비교에서 뺀다(조건 우선순위만 바뀐 변경은 놓칠 수 있다는 한계를 받아들인 선택).
_MYSQL_PAREN_RE = re.compile(r"[()]")


_LITERAL_RESTORE_RE = re.compile(r"\x00(\d+)\x00")


def _protect_literals(text: str):
    """작은따옴표/큰따옴표 문자열 리터럴을 자리표시자(\\x00N\\x00)로 바꿔 뒤로 뺀다. 아래의
    공통 형태 변환이 리터럴 안의 내용('_old', '%_log', 'a,b', 'shop.x' 등)까지 건드려서
    실제 문자열 상수 변경을 놓치는 일을 막기 위함이다. (text, 리터럴 목록)을 반환."""
    out: List[str] = []
    literals: List[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch in ("'", '"'):
            j = i + 1
            while j < n:
                if text[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if text[j] == ch:
                    break
                j += 1
            out.append(f"\x00{len(literals)}\x00")
            literals.append(text[i:j + 1])
            i = j + 1
        else:
            out.append(ch)
            i += 1
    return "".join(out), literals


def _canonical_mysql_view_line(normalized: str, schema: str, keep_parens: bool = False) -> str:
    """이미 백틱 제거/소문자/공백 정리가 끝난 줄을 MySQL 뷰 공통 형태로 바꾼다.
    schema(= database명)는 `db`.`t`.`col` / `db`.`t`처럼 붙는 접두어를 제거하는 데 쓴다
    (버전/상황에 따라 붙기도 하고 안 붙기도 해서 항상 제거한다). 문자열 리터럴 안의
    내용은 건드리지 않는다(문자셋 접두어만 제거). keep_parens=True이면 괄호를 남긴다
    ("괄호만 다른 뷰"를 따로 집계하기 위한 엄격 비교용)."""
    text, literals = _protect_literals(normalized)
    text = _MYSQL_INTRODUCER_RE.sub("", text)
    text = _MYSQL_CHARSET_RE.sub(" ", text)
    if schema:
        text = re.sub(rf"(?<![\w.]){re.escape(schema.lower())}\.", "", text)
    text = _MYSQL_NEQ_RE.sub("<>", text)
    if not keep_parens:
        text = _MYSQL_PAREN_RE.sub(" ", text)
    text = _MYSQL_OPERATOR_SPACE_RE.sub(r" \1 ", text)
    text = " ".join(text.split())
    return _LITERAL_RESTORE_RE.sub(lambda m: literals[int(m.group(1))], text)


def _strip_mysql_block_comments(text: str) -> str:
    """MySQL 본문에서 /* ... */ 블록 주석만 제거한다. 따옴표 문자열과 `#`/`-- ` 줄 주석 안의
    `/*`는 주석 시작이 아니므로 건드리지 않는다(`# note /* x` 같은 줄 때문에 그 뒤의
    실제 코드가 통째로 지워지는 것을 막기 위함). 줄 주석 자체는 남겨둔다(줄 단위
    처리에서 따로 제거)."""
    out: List[str] = []
    i, n = 0, len(text)
    quote = ""
    while i < n:
        ch = text[i]
        if quote:
            out.append(ch)
            if ch == "\\" and quote != "`" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
        elif ch == "#" or (ch == "-" and text.startswith("--", i) and (i + 2 >= n or text[i + 2] in " \t\r\n")):
            j = text.find("\n", i)
            j = n if j == -1 else j
            out.append(text[i:j])
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j == -1:
                break  # 닫히지 않은 블록 주석 - 나머지는 주석으로 본다
            out.append(" ")
            i = j + 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _strip_mysql_line_comment(line: str) -> str:
    """MySQL 줄 주석(`#...`, `-- ...`)을 제거한다. 작은따옴표/큰따옴표/백틱 안의
    `#`나 `--`(예: '#FF0000')는 주석이 아니므로 건드리지 않는다. `--`는 MySQL
    규칙대로 뒤에 공백(또는 줄 끝)이 올 때만 주석으로 본다."""
    quote = ""
    i = 0
    n = len(line)
    while i < n:
        ch = line[i]
        if quote:
            if ch == "\\" and quote != "`":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in ("'", '"', "`"):
            quote = ch
        elif ch == "#":
            return line[:i]
        elif ch == "-" and line.startswith("--", i) and (i + 2 >= n or line[i + 2] in " \t"):
            return line[:i]
        i += 1
    return line


def normalize_body(text: str, dialect: str = "mssql", schema: str = "") -> str:
    """프로시저 본문 비교용 정규화: 주석/빈 줄/CREATE 선언부/SET 보일러플레이트를 뺀
    실제 내용만, 대괄호 무시 + 공백/탭/개행/대소문자 무시로 합쳐서 비교한다.
    줄바꿈 위치 자체는 무시한다 (한 줄로 쓴 것과 여러 줄로 나눠 쓴 것을 같다고 봄)."""
    lines = meaningful_body_lines(text, dialect, schema)
    return " ".join(norm for _raw, norm in lines)


def _keyfn(name: str) -> str:
    return name.strip().lower()


def diff_named_list(
    list_a: List[dict], list_b: List[dict], attr_fields: Iterable[str], case_sensitive_quoted: bool = False
) -> dict:
    """컬럼 리스트 또는 파라미터 리스트를 이름 키 기준으로 비교한다.

    case_sensitive_quoted=True(MySQL 전용)이면 enum('Y','N') 같이 따옴표가 들어간 값 목록은
    대소문자까지 구분한다. 기본값(False, MSSQL)은 예전과 완전히 동일하게 모든 문자열을 대소문자
    무시로 비교한다."""
    attr_fields = tuple(attr_fields)

    a_map = {_keyfn(i["name"]): i for i in list_a}
    b_map = {_keyfn(i["name"]): i for i in list_b}
    a_keys = list(a_map.keys())
    b_keys = list(b_map.keys())

    removed = [{"name": a_map[k]["name"]} for k in a_keys if k not in b_map]
    added = [{"name": b_map[k]["name"]} for k in b_keys if k not in a_map]

    common_keys = [k for k in a_keys if k in b_map]

    changed = []
    unchanged_keys = []
    for k in common_keys:
        ia, ib = a_map[k], b_map[k]
        attr_diffs = {}
        for f in attr_fields:
            va, vb = ia.get(f), ib.get(f)
            if isinstance(va, str) and isinstance(vb, str):
                if case_sensitive_quoted and ("'" in va or "'" in vb):
                    # enum('Y','N') 같은 값 목록은 대소문자도 의미가 있다
                    different = va != vb
                else:
                    different = va.lower() != vb.lower()
            else:
                different = va != vb
            if different:
                attr_diffs[f] = {"a": va, "b": vb}
        if attr_diffs:
            changed.append({"name": ia["name"], "diffs": attr_diffs})
        else:
            unchanged_keys.append(k)

    # 이름/속성이 완전히 동일한 항목들 사이에서만 순서 비교
    order_a = [k for k in a_keys if k in unchanged_keys]
    order_b = [k for k in b_keys if k in unchanged_keys]
    reordered = []
    if order_a != order_b:
        pos_a = {k: i + 1 for i, k in enumerate(order_a)}
        pos_b = {k: i + 1 for i, k in enumerate(order_b)}
        for k in order_a:
            if pos_a[k] != pos_b[k]:
                reordered.append({
                    "name": a_map[k]["name"],
                    "position_a": pos_a[k],
                    "position_b": pos_b[k],
                })

    return {
        "added": added,
        "removed": removed,
        "changed": changed,
        "reordered": reordered,
        "identical": not (added or removed or changed or reordered),
    }


def _obj_key(schema: str, name: str) -> str:
    return f"{schema}.{name}".lower()


# --- 인덱스 비교 -------------------------------------------------------------------
# 인덱스는 "이름"이 아니라 "구성"으로 비교한다. 이름은 PK__xxx처럼 서버가 자동으로 붙이는 경우가
# 많아 환경마다 달라지기 때문이다. 구성의 기준은 키 컬럼 목록(순서 + ASC/DESC, MySQL은 접두어
# 길이/함수 식 포함)이며, 키 컬럼 구성이 같은 인덱스끼리 짝지어서 나머지 속성(종류: PK/UNIQUE/
# 일반, 형식: CLUSTERED 등, INCLUDE 컬럼, 필터 조건, 사용 안 함 여부)을 비교한다. 짝이 없는 쪽은
# "인덱스 없음"이다. 키 컬럼이 한 개라도 다르면 서로 다른 인덱스(한쪽에만 있음 x 2)로 보고하므로
# 구성이 다른 인덱스를 놓치지 않는다.

def _index_sig(ix: dict) -> tuple:
    sig = []
    for c in ix.get("columns") or []:
        expr = "".join((c.get("expr") or "").split()).lower()
        sig.append(((c.get("name") or "").lower(), bool(c.get("desc")), c.get("prefix"), expr))
    return tuple(sig)


def _index_kind(ix: dict) -> str:
    if ix.get("pk"):
        return "PRIMARY KEY"
    if ix.get("unique") and ix.get("unique_constraint"):
        return "UNIQUE 제약"
    if ix.get("unique"):
        return "UNIQUE"
    return "일반"


def _index_attrs(ix: dict) -> dict:
    flt = re.sub(r"[\[\]\s]", "", ix.get("filter") or "").lower()
    return {
        "종류": _index_kind(ix),
        "형식": (ix.get("type") or "").upper(),
        "INCLUDE": sorted((n or "").lower() for n in (ix.get("included") or [])),
        "필터": flt,
        "사용안함": bool(ix.get("disabled")),
    }


def diff_indexes(list_a: List[dict], list_b: List[dict]) -> dict:
    """한 테이블의 인덱스 목록 두 개를 구성 기준(키 컬럼)으로 비교한다."""
    groups_a: dict = {}
    groups_b: dict = {}
    order: List[tuple] = []
    for ix in list_a:
        sig = _index_sig(ix)
        if sig not in groups_a and sig not in groups_b:
            order.append(sig)
        groups_a.setdefault(sig, []).append(ix)
    for ix in list_b:
        sig = _index_sig(ix)
        if sig not in groups_a and sig not in groups_b:
            order.append(sig)
        groups_b.setdefault(sig, []).append(ix)

    removed, added, changed = [], [], []
    for sig in order:
        la = list(groups_a.get(sig, []))
        lb = list(groups_b.get(sig, []))
        # 속성까지 똑같은 것끼리 먼저 짝짓는다 (이름만 다른 동일 구성은 같은 인덱스)
        for ia in list(la):
            for ib in lb:
                if _index_attrs(ia) == _index_attrs(ib):
                    la.remove(ia)
                    lb.remove(ib)
                    break
        # 남은 것끼리는 키 컬럼은 같고 속성이 다른 짝
        while la and lb:
            ia, ib = la.pop(0), lb.pop(0)
            aa, ab = _index_attrs(ia), _index_attrs(ib)
            diffs = {k: {"a": aa[k], "b": ab[k]} for k in aa if aa[k] != ab[k]}
            changed.append({"a": ia, "b": ib, "diffs": diffs})
        removed.extend(la)
        added.extend(lb)
    return {"removed": removed, "added": added, "changed": changed}


def _diff_columned_objects(items_a: List[dict], items_b: List[dict], dialect: str = "mssql") -> dict:
    """이름 + 컬럼 목록(컬럼명 + 데이터 타입)을 갖는 객체 리스트를 구조적으로
    비교하는 공통 로직. 테이블(diff_tables)과 사용자 지정 테이블 형식
    (diff_table_types)이 완전히 동일한 비교 방식을 쓰므로 여기로 뽑아냈다.

    반환값의 키는 "objects_*"로 중립적으로 두고, 호출부에서 각자의 이름
    (tables_*, table_types_*)으로 다시 매핑해서 쓴다."""
    a_map = {_obj_key(t["schema"], t["name"]): t for t in items_a}
    b_map = {_obj_key(t["schema"], t["name"]): t for t in items_b}

    objects_added = [{"schema": b_map[k]["schema"], "name": b_map[k]["name"]}
                      for k in b_map if k not in a_map]
    objects_removed = [{"schema": a_map[k]["schema"], "name": a_map[k]["name"]}
                        for k in a_map if k not in b_map]

    objects_changed = []
    for k in a_map:
        if k not in b_map:
            continue
        ta, tb = a_map[k], b_map[k]
        col_diff = diff_named_list(
            ta["columns"], tb["columns"], attr_fields=("data_type",), case_sensitive_quoted=dialect == "mysql"
        )
        # 인덱스 정보가 양쪽 스냅샷에 모두 있을 때만 비교한다 (인덱스 비교 기능 이전 버전으로
        # 캡처한 스냅샷에는 정보가 없으므로 그 경우 기존 결과와 완전히 같게 동작한다).
        idx_diff = None
        if isinstance(ta.get("indexes"), list) and isinstance(tb.get("indexes"), list):
            idx_diff = diff_indexes(ta["indexes"], tb["indexes"])
        has_idx_diff = bool(idx_diff and (idx_diff["removed"] or idx_diff["added"] or idx_diff["changed"]))
        if col_diff["identical"] and not has_idx_diff:
            continue
        entry = {
            "schema": ta["schema"],
            "name": ta["name"],
            "columns_added": col_diff["added"],
            "columns_removed": col_diff["removed"],
            "columns_changed": col_diff["changed"],
            "columns_reordered": col_diff["reordered"],
        }
        # 컬럼 순서만 다른 경우는 정보성(낮은 심각도)으로 표시 - 리포트에서는 아예 무시한다
        if idx_diff is not None:
            entry["indexes_removed"] = idx_diff["removed"]
            entry["indexes_added"] = idx_diff["added"]
            entry["indexes_changed"] = idx_diff["changed"]
        entry["has_structural_diff"] = bool(
            col_diff["added"] or col_diff["removed"] or col_diff["changed"] or has_idx_diff
        )
        entry["order_only_diff"] = bool(col_diff["reordered"]) and not entry["has_structural_diff"]
        objects_changed.append(entry)

    structural_changed = [t for t in objects_changed if t["has_structural_diff"]]

    return {
        "objects_added": objects_added,
        "objects_removed": objects_removed,
        "objects_changed": objects_changed,
        "summary": {
            "total_a": len(a_map),
            "total_b": len(b_map),
            "common": len(a_map) - len(objects_removed),
            "added": len(objects_added),
            "removed": len(objects_removed),
            # 순서만 다른 건 리포트에서 무시하므로, "구조가 실제로 다른" 개수를 별도로 센다
            "changed_structural": len(structural_changed),
        },
    }


def diff_tables(tables_a: List[dict], tables_b: List[dict], dialect: str = "mssql") -> dict:
    result = _diff_columned_objects(tables_a, tables_b, dialect)
    return {
        "tables_added": result["objects_added"],
        "tables_removed": result["objects_removed"],
        "tables_changed": result["objects_changed"],
        "summary": result["summary"],
    }


def diff_table_types(table_types_a: List[dict], table_types_b: List[dict]) -> dict:
    """사용자 지정 테이블 형식 비교. diff_tables()와 완전히 같은 방식
    (이름 + 컬럼명 + 데이터 타입)으로 구조적 차이만 본다."""
    result = _diff_columned_objects(table_types_a, table_types_b)
    return {
        "table_types_added": result["objects_added"],
        "table_types_removed": result["objects_removed"],
        "table_types_changed": result["objects_changed"],
        "summary": result["summary"],
    }


def diff_views(views_a: List[dict], views_b: List[dict], dialect: str = "mssql") -> dict:
    """뷰(View) 비교. 사용자 지정 테이블 형식처럼 컬럼 구조(이름+데이터타입)를 보는
    동시에, 프로시저처럼 정의(SELECT 본문) 자체와 암호화 상태도 비교 대상에
    포함한다 - 뷰는 출력 컬럼이 그대로여도 WHERE/JOIN 조건 등 본문 내용만 바뀌는
    경우가 있어 컬럼 비교만으로는 그런 변경을 잡아내지 못하기 때문이다(사용자
    요청에 따른 설계: 컬럼 구조 + 본문 둘 다 비교)."""
    a_map = {_obj_key(v["schema"], v["name"]): v for v in views_a}
    b_map = {_obj_key(v["schema"], v["name"]): v for v in views_b}

    views_added = [{"schema": b_map[k]["schema"], "name": b_map[k]["name"]}
                   for k in b_map if k not in a_map]
    views_removed = [{"schema": a_map[k]["schema"], "name": a_map[k]["name"]}
                      for k in a_map if k not in b_map]

    views_changed = []
    paren_only_views = []  # MySQL 전용: 괄호 표기만 달라서 "같음"으로 처리된 뷰 (참고용 집계)
    for k in a_map:
        if k not in b_map:
            continue
        va, vb = a_map[k], b_map[k]
        col_diff = diff_named_list(
            va["columns"], vb["columns"], attr_fields=("data_type",), case_sensitive_quoted=dialect == "mysql"
        )

        entry = {
            "schema": va["schema"],
            "name": va["name"],
            "columns_added": col_diff["added"],
            "columns_removed": col_diff["removed"],
            "columns_changed": col_diff["changed"],
            "columns_reordered": col_diff["reordered"],
            "encryption_changed": None,
            "body_changed": None,
            "body_comparable": True,
        }
        # 컬럼 구조 변경(추가/삭제/데이터타입 변경)이 "구조가 실제로 다름"의 기준
        entry["has_structural_diff"] = bool(
            col_diff["added"] or col_diff["removed"] or col_diff["changed"]
        )
        entry["order_only_diff"] = bool(col_diff["reordered"]) and not entry["has_structural_diff"]

        if va["is_encrypted"] != vb["is_encrypted"]:
            entry["encryption_changed"] = {"a": va["is_encrypted"], "b": vb["is_encrypted"]}
        elif va["is_encrypted"]:
            entry["body_comparable"] = False  # 암호화된 뷰 -> 정의 비교 불가, 존재/컬럼만 비교
        else:
            view_dialect = "mysql_view" if dialect == "mysql" else dialect  # MySQL 뷰는 버전 간 재작성 차이를 흡수
            entry["body_changed"] = (
                normalize_body(va["body"], view_dialect, va["schema"])
                != normalize_body(vb["body"], view_dialect, vb["schema"])
            )
            if entry["body_changed"]:
                entry["body_a"] = va["body"]
                entry["body_b"] = vb["body"]
                if dialect != "mssql":  # MSSQL은 예전 JSON 그대로 (키 추가 없음)
                    entry["dialect"] = view_dialect  # 리포트가 같은 규칙으로 다른 줄을 뽑도록
            elif dialect == "mysql" and (
                normalize_body(va["body"], "mysql_view_strict", va["schema"])
                != normalize_body(vb["body"], "mysql_view_strict", vb["schema"])
            ):
                paren_only_views.append({"schema": va["schema"], "name": va["name"]})

        # 컬럼 구조 변경, 본문 변경, 암호화 상태 변경 중 하나라도 있으면 "내용이 실제로 다름"
        entry["has_content_diff"] = bool(
            entry["has_structural_diff"]
            or entry["encryption_changed"] is not None
            or entry["body_changed"] is True
        )

        # 컬럼 순서만 다른 경우는 리포트에서 무시하므로 별도로 구분해둔다
        has_diff = entry["has_content_diff"] or bool(col_diff["reordered"])
        if has_diff:
            views_changed.append(entry)

    content_changed = [v for v in views_changed if v["has_content_diff"]]

    result = {
        "views_added": views_added,
        "views_removed": views_removed,
        "views_changed": views_changed,
        "summary": {
            "total_a": len(a_map),
            "total_b": len(b_map),
            "common": len(a_map) - len(views_removed),
            "added": len(views_added),
            "removed": len(views_removed),
            "changed_content": len(content_changed),
        },
    }
    if dialect == "mysql":
        # 괄호를 비교에서 빼는 규칙 때문에 "같음"으로 처리된 뷰 목록 (5.7<->8.0 정상 차이일 수
        # 있으나, 괄호로만 우선순위를 바꾼 변경일 가능성도 있어 눈으로 확인할 수 있게 남긴다)
        result["views_paren_only_diff"] = paren_only_views
    return result


def diff_procedures(procs_a: List[dict], procs_b: List[dict], dialect: str = "mssql") -> dict:
    a_map = {_obj_key(p["schema"], p["name"]): p for p in procs_a}
    b_map = {_obj_key(p["schema"], p["name"]): p for p in procs_b}

    procs_added = [{"schema": b_map[k]["schema"], "name": b_map[k]["name"]}
                    for k in b_map if k not in a_map]
    procs_removed = [{"schema": a_map[k]["schema"], "name": a_map[k]["name"]}
                      for k in a_map if k not in b_map]

    procs_changed = []
    for k in a_map:
        if k not in b_map:
            continue
        pa, pb = a_map[k], b_map[k]
        param_fields = ("data_type", "is_output", "param_mode") if dialect == "mysql" else ("data_type", "is_output")
        param_diff = diff_named_list(pa["params"], pb["params"], attr_fields=param_fields, case_sensitive_quoted=dialect == "mysql")

        entry = {
            "schema": pa["schema"],
            "name": pa["name"],
            "params_added": param_diff["added"],
            "params_removed": param_diff["removed"],
            "params_changed": param_diff["changed"],
            # 프로시저 파라미터 순서 변경은 호출 오류로 이어질 수 있어 낮춰 잡지 않고 그대로 노출
            "params_reordered": param_diff["reordered"],
            "encryption_changed": None,
            "body_changed": None,
            "body_comparable": True,
        }

        if pa["is_encrypted"] != pb["is_encrypted"]:
            entry["encryption_changed"] = {"a": pa["is_encrypted"], "b": pb["is_encrypted"]}
        elif pa["is_encrypted"]:
            entry["body_comparable"] = False  # 암호화된 프로시저 -> 본문 비교 불가, 존재/파라미터만 비교
        else:
            entry["body_changed"] = normalize_body(pa["body"], dialect) != normalize_body(pb["body"], dialect)
            if entry["body_changed"]:
                # 리포트에서 "다른 부분"을 실제로 보여주려면 원본 본문이 필요하다
                entry["body_a"] = pa["body"]
                entry["body_b"] = pb["body"]
                if dialect != "mssql":  # MSSQL은 예전 JSON 그대로 (키 추가 없음)
                    entry["dialect"] = dialect  # 리포트가 같은 규칙으로 다른 줄을 뽑도록

        # 파라미터 순서만 다른 경우는 리포트에서 무시하므로 별도로 구분해둔다
        entry["has_content_diff"] = bool(
            param_diff["added"] or param_diff["removed"] or param_diff["changed"]
            or entry["encryption_changed"] is not None
            or entry["body_changed"] is True
        )

        has_diff = entry["has_content_diff"] or bool(param_diff["reordered"])
        if has_diff:
            procs_changed.append(entry)

    content_changed = [p for p in procs_changed if p["has_content_diff"]]

    return {
        "procs_added": procs_added,
        "procs_removed": procs_removed,
        "procs_changed": procs_changed,
        "summary": {
            "total_a": len(a_map),
            "total_b": len(b_map),
            "common": len(a_map) - len(procs_removed),
            "added": len(procs_added),
            "removed": len(procs_removed),
            # 파라미터 순서만 다른 건 리포트에서 무시하므로, "내용이 실제로 다른" 개수를 별도로 센다
            "changed_content": len(content_changed),
        },
    }
