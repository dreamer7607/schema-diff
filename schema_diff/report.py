"""카탈로그별 diff 결과 JSON 저장 + 비교쌍(A vs B)별 diff.xlsx 리포트 생성.

리포트는 엑셀 표 형식이다 (기존 Word/docx 리포트는 가독성 문제로 완전히
대체됨). 한 스펙(패치, YYMM) 폴더 안에서 비교를 여러 번 실행할 수 있으므로
(예: DEV-QA, QA-LIVE_전, QA-LIVE_후), diff.xlsx는 스펙 폴더당 하나만 두고
비교쌍 1개당 시트(탭) 1개씩 순서대로 쌓이게 한다. 시트 하나의 구성:
  - 위쪽: 카탈로그별 테이블/테이블형식/프로시저 개수 요약 (전체/공통/서버별/차이)
  - 아래쪽: 차이 항목 1개당 1행. 컬럼: DB 카탈로그 | 구분1(테이블/프로시저) |
            개체명 | 구분2(차이유형) | 위치 | 비고

"위치"를 "A서버 구분2"/"B서버 구분2"로 나누지 않고 구분2(차이유형) + 위치 두
컬럼으로 합친 이유: 데이터 타입/본문 내용이 다른 경우는 A/B 양쪽 모두에 객체가
존재하면서 "다르다"는 것이라 어느 한쪽 컬럼에만 넣기 애매하기 때문 (사용자와 논의 후 결정).

"위치" 칸에는 "A만 있음" 같은 익명 표기 대신, 검증 시 사용자가 고른 서버 폴더
이름(예: "QA", "LIVE_전")을 그대로 사용한다 (예: "QA에만 있음"). 어느 서버
얘기인지 바로 알아볼 수 있게 하기 위함 - 사용자 요청으로 반영."""

from __future__ import annotations

import datetime
import difflib
import json
import re
from pathlib import Path
from typing import List

# 모듈 최상단에서 import 해야 PyInstaller가 정적 분석으로 확실히 번들링한다.
# (함수 안에서 지연 import하면 빌드 환경에 따라 누락되어 실행 시점에
# "ModuleNotFoundError: No module named 'openpyxl'"이 날 수 있다.)
try:
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter
except ImportError:
    Workbook = load_workbook = None
    Alignment = Font = PatternFill = None
    get_column_letter = None

from .config import sanitize_filename_component
from .diff_engine import _index_kind, meaningful_body_lines

_DETAIL_HEADERS = ["DB 카탈로그", "구분1", "개체명", "구분2", "위치", "비고"]

# 엑셀(xlsx)이 셀에 못 쓰는 XML 1.0 제어문자. 프로시저 본문처럼 자유 텍스트를 그대로
# 셀에 넣다 보면, 복사/붙여넣기 과정 등에서 섞여 들어간 이런 문자 하나 때문에
# openpyxl이 IllegalCharacterError를 던져서 카탈로그 전체 리포트 생성이 실패하는
# 문제가 있었다 - 셀에 쓰기 전에 미리 제거한다. (tab/개행/캐리지리턴은 허용되므로 제외)
_ILLEGAL_XLSX_CHARS_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")

# 엑셀 한 셀이 담을 수 있는 최대 글자 수. 이보다 길면 openpyxl/엑셀이 에러 없이
# 조용히 잘라버리므로(잘렸다는 표시도 없음), 직접 감지해서 생략 안내를 붙인다.
_XLSX_CELL_CHAR_LIMIT = 32767
_TRUNCATION_NOTICE = (
    "\n...(이하 생략 - 엑셀 한 셀당 글자수 제한 32,767자를 넘어서 자름. "
    "전체 내용은 같은 폴더의 diff_{A}_{B}_{카탈로그}_sp.json 파일에서 확인하세요)"
)


def _xlsx_safe(value):
    """엑셀 셀에 못 쓰는 제어문자를 제거한다 (문자열이 아니면 그대로 반환)."""
    if isinstance(value, str) and _ILLEGAL_XLSX_CHARS_RE.search(value):
        return _ILLEGAL_XLSX_CHARS_RE.sub("", value)
    return value

# "위치" 칸 색칠은 실제 서버 식별자 문자열이 아니라 역할(role)로 구분한다
# (캡처 때 입력한 서버 식별자는 매번 달라지므로 문자열 매칭이 아니라 role 기준).
_ROLE_A_ONLY = "a_only"
_ROLE_B_ONLY = "b_only"
_ROLE_BOTH_DIFF = "both_diff"

_FILL_BY_ROLE = {
    _ROLE_A_ONLY: "FFE3E3",
    _ROLE_B_ONLY: "E1EBFF",
    _ROLE_BOTH_DIFF: "FFF6D0",
}


def _location_text(role: str, server_a: str, server_b: str) -> str:
    """"위치" 칸에 표시할 문구. 익명 A/B 대신 캡처 시 입력한 서버 식별자(파일명에
    쓰인 것과 동일한 값)를 그대로 쓴다 - 어느 서버 얘기인지 바로 알 수 있게."""
    if role == _ROLE_A_ONLY:
        return f"{server_a}에만 있음"
    if role == _ROLE_B_ONLY:
        return f"{server_b}에만 있음"
    return f"{server_a}/{server_b} 공통 (내용 다름)"


def _body_line_diff(body_a: str, body_b: str, dialect: str = "mssql", schema: str = ""):
    """본문을 줄 단위로 비교해서 실제로 다른 줄만 뽑아낸다.

    diff_engine.meaningful_body_lines()로 정규화하므로, body_changed 판정에 쓴 것과
    똑같은 기준(주석/빈 줄/CREATE 선언부/SET 보일러플레이트 제외, 대괄호·공백·
    대소문자 무시)이 여기 표시에도 그대로 적용된다 - 판정과 화면 표시가 어긋나지
    않도록 하기 위함."""
    pairs_a = meaningful_body_lines(body_a, dialect, schema)
    pairs_b = meaningful_body_lines(body_b, dialect, schema)
    raw_a, norm_a = [p[0] for p in pairs_a], [p[1] for p in pairs_a]
    raw_b, norm_b = [p[0] for p in pairs_b], [p[1] for p in pairs_b]

    sm = difflib.SequenceMatcher(None, norm_a, norm_b, autojunk=False)
    out = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            continue
        for line in raw_a[i1:i2]:
            out.append(("-", line))
        for line in raw_b[j1:j2]:
            out.append(("+", line))
    return out


def _format_body_diff_text(body_a: str, body_b: str, dialect: str = "mssql", schema: str = "") -> str:
    """비고 칸에 넣을 본문 line diff 전체 텍스트 (요청에 따라 원칙적으로 잘라내지
    않고 전부 포함하되, 엑셀 셀 자체의 글자수 한계(32,767자)만큼은 넘길 수 없어
    그 경우에 한해 생략 안내와 함께 자른다)."""
    diff_lines = _body_line_diff(body_a, body_b, dialect, schema)
    if not diff_lines:
        # normalize_body 기준으로는 달랐지만 줄 단위 비교에서는 못 찾은 극단적인 경우
        return "본문 내용이 다름 (구체적으로 다른 줄을 찾지 못함 - json에서 원문 확인 필요)"
    text = _xlsx_safe("\n".join(f"{sign} {line}" for sign, line in diff_lines))
    if len(text) > _XLSX_CELL_CHAR_LIMIT:
        keep = _XLSX_CELL_CHAR_LIMIT - len(_TRUNCATION_NOTICE)
        text = text[:keep] + _TRUNCATION_NOTICE
    return text


def save_diff_json(out_dir: Path, a_label: str, b_label: str, catalog: str, kind: str, diff_data: dict) -> Path:
    """kind: 'tbl' / 'sp' / 'tt' / 'view'.

    한 스펙(패치) 폴더 안에 여러 비교(A-B 조합)가 쌓일 수 있으므로, 파일명에
    비교 식별자(a_label/b_label)까지 넣어 서로 다른 비교 결과끼리 덮어쓰지
    않게 한다: diff_{A}_{B}_{카탈로그}_{종류}.json"""
    safe_a = sanitize_filename_component(a_label)
    safe_b = sanitize_filename_component(b_label)
    safe_catalog = sanitize_filename_component(catalog)
    path = out_dir / f"diff_{safe_a}_{safe_b}_{safe_catalog}_{kind}.json"
    payload = {
        "catalog": catalog,
        "server_a": a_label,
        "server_b": b_label,
        "generated_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "diff": diff_data,
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _row(catalog, kind1, obj, kind2, role, remark, server_a, server_b) -> tuple:
    """(엑셀에 실제로 쓰일 6개 컬럼 값..., 색칠용 role) 튜플을 만든다.

    모든 텍스트 필드를 _xlsx_safe()로 한 번 더 걸러서, 개체명 등 DB에서 온 값에
    혹시라도 제어문자가 섞여 있어도 안전하게 만든다 (본문 diff 텍스트는
    _format_body_diff_text에서 이미 처리했지만 이중으로 걸어도 무해함)."""
    location = _location_text(role, server_a, server_b)
    return (
        _xlsx_safe(catalog), _xlsx_safe(kind1), _xlsx_safe(obj), _xlsx_safe(kind2),
        _xlsx_safe(location), _xlsx_safe(remark), role,
    )


def _index_text(ix: dict) -> str:
    """인덱스를 사람이 읽는 한 줄로: (키컬럼...) 종류/형식 [INCLUDE(...)] [WHERE ...] [사용안함] (이름: ...)"""
    cols = []
    for c in ix.get("columns") or []:
        label = c.get("name") if c.get("name") is not None else f"식:{c.get('expr', '')}"
        if c.get("prefix") is not None:
            label += f"({c['prefix']})"
        if c.get("desc"):
            label += " DESC"
        cols.append(label)
    tags = []
    kind = _index_kind(ix)
    if kind != "일반":
        tags.append(kind)
    if ix.get("type"):
        tags.append(str(ix["type"]))
    text = f"({', '.join(cols)}) [{', '.join(tags)}]" if tags else f"({', '.join(cols)})"
    if ix.get("included"):
        text += f" INCLUDE({', '.join(ix['included'])})"
    if ix.get("filter"):
        text += f" WHERE {ix['filter']}"
    if ix.get("disabled"):
        text += " 사용안함"
    if ix.get("name"):
        text += f" (이름: {ix['name']})"
    return text


def _table_diff_rows(catalog: str, table_diff: dict, server_a: str, server_b: str) -> List[tuple]:
    """리포트에는 아래 세 가지만 표시한다 (컬럼 순서만 다른 경우는 무시):
    테이블 단위로 한쪽에만 있는 것 / 컬럼 자체가 한쪽에만 있는 것 / 컬럼 데이터 타입이 다른 것
    """
    rows = []
    for t in table_diff.get("tables_removed", []):
        rows.append(_row(catalog, "테이블", f"{t['schema']}.{t['name']}", "테이블없음", _ROLE_A_ONLY, "", server_a, server_b))
    for t in table_diff.get("tables_added", []):
        rows.append(_row(catalog, "테이블", f"{t['schema']}.{t['name']}", "테이블없음", _ROLE_B_ONLY, "", server_a, server_b))

    for t in table_diff.get("tables_changed", []):
        if not t.get("has_structural_diff"):
            continue  # 순서만 다른 테이블은 제외
        obj = f"{t['schema']}.{t['name']}"
        for c in t.get("columns_removed", []):
            rows.append(_row(catalog, "테이블", obj, "컬럼없음", _ROLE_A_ONLY, f"컬럼: {c['name']}", server_a, server_b))
        for c in t.get("columns_added", []):
            rows.append(_row(catalog, "테이블", obj, "컬럼없음", _ROLE_B_ONLY, f"컬럼: {c['name']}", server_a, server_b))
        for c in t.get("columns_changed", []):
            diffs = ", ".join(f"{k} {v['a']} -> {v['b']}" for k, v in c["diffs"].items())
            rows.append(_row(catalog, "테이블", obj, "데이터형다름", _ROLE_BOTH_DIFF, f"컬럼: {c['name']} ({diffs})", server_a, server_b))
        # 인덱스: 이름이 아니라 구성(키 컬럼)으로 비교한 결과
        for ix in t.get("indexes_removed", []):
            rows.append(_row(catalog, "테이블", obj, "인덱스없음", _ROLE_A_ONLY, f"인덱스: {_index_text(ix)}", server_a, server_b))
        for ix in t.get("indexes_added", []):
            rows.append(_row(catalog, "테이블", obj, "인덱스없음", _ROLE_B_ONLY, f"인덱스: {_index_text(ix)}", server_a, server_b))
        for ch in t.get("indexes_changed", []):
            diffs = ", ".join(f"{k} {_fmt_index_value(v['a'])} -> {_fmt_index_value(v['b'])}" for k, v in ch["diffs"].items())
            rows.append(_row(catalog, "테이블", obj, "인덱스다름", _ROLE_BOTH_DIFF,
                             f"인덱스: {_index_text(ch['b'])} ({diffs})", server_a, server_b))
    return rows


def _fmt_index_value(v) -> str:
    if isinstance(v, list):
        return ",".join(v) if v else "(없음)"
    if isinstance(v, bool):
        return "예" if v else "아니오"
    return str(v) if v not in ("", None) else "(없음)"


def _table_type_diff_rows(catalog: str, table_type_diff: dict, server_a: str, server_b: str) -> List[tuple]:
    """테이블과 동일한 규칙으로 사용자 지정 테이블 형식의 차이를 표시한다
    (컬럼 순서만 다른 경우는 무시)."""
    rows = []
    for t in table_type_diff.get("table_types_removed", []):
        rows.append(_row(catalog, "테이블형식", f"{t['schema']}.{t['name']}", "테이블형식없음", _ROLE_A_ONLY, "", server_a, server_b))
    for t in table_type_diff.get("table_types_added", []):
        rows.append(_row(catalog, "테이블형식", f"{t['schema']}.{t['name']}", "테이블형식없음", _ROLE_B_ONLY, "", server_a, server_b))

    for t in table_type_diff.get("table_types_changed", []):
        if not t.get("has_structural_diff"):
            continue  # 순서만 다른 테이블 형식은 제외
        obj = f"{t['schema']}.{t['name']}"
        for c in t.get("columns_removed", []):
            rows.append(_row(catalog, "테이블형식", obj, "컬럼없음", _ROLE_A_ONLY, f"컬럼: {c['name']}", server_a, server_b))
        for c in t.get("columns_added", []):
            rows.append(_row(catalog, "테이블형식", obj, "컬럼없음", _ROLE_B_ONLY, f"컬럼: {c['name']}", server_a, server_b))
        for c in t.get("columns_changed", []):
            diffs = ", ".join(f"{k} {v['a']} -> {v['b']}" for k, v in c["diffs"].items())
            rows.append(_row(catalog, "테이블형식", obj, "데이터형다름", _ROLE_BOTH_DIFF, f"컬럼: {c['name']} ({diffs})", server_a, server_b))
    return rows


def _view_diff_rows(catalog: str, view_diff: dict, server_a: str, server_b: str) -> List[tuple]:
    """뷰는 컬럼 구조와 정의(본문) 둘 다 비교 대상이므로, 테이블의 컬럼 비교 규칙과
    프로시저의 본문/암호화 비교 규칙을 모두 적용한다 (컬럼 순서만 다른 경우는 제외)."""
    rows = []
    for v in view_diff.get("views_removed", []):
        rows.append(_row(catalog, "뷰", f"{v['schema']}.{v['name']}", "뷰없음", _ROLE_A_ONLY, "", server_a, server_b))
    for v in view_diff.get("views_added", []):
        rows.append(_row(catalog, "뷰", f"{v['schema']}.{v['name']}", "뷰없음", _ROLE_B_ONLY, "", server_a, server_b))

    for v in view_diff.get("views_changed", []):
        if not v.get("has_content_diff"):
            continue  # 컬럼 순서만 다른 뷰는 제외
        obj = f"{v['schema']}.{v['name']}"
        for c in v.get("columns_removed", []):
            rows.append(_row(catalog, "뷰", obj, "컬럼없음", _ROLE_A_ONLY, f"컬럼: {c['name']}", server_a, server_b))
        for c in v.get("columns_added", []):
            rows.append(_row(catalog, "뷰", obj, "컬럼없음", _ROLE_B_ONLY, f"컬럼: {c['name']}", server_a, server_b))
        for c in v.get("columns_changed", []):
            diffs = ", ".join(f"{k} {vv['a']} -> {vv['b']}" for k, vv in c["diffs"].items())
            rows.append(_row(catalog, "뷰", obj, "데이터형다름", _ROLE_BOTH_DIFF, f"컬럼: {c['name']} ({diffs})", server_a, server_b))
        if v.get("encryption_changed") is not None:
            enc = v["encryption_changed"]
            rows.append(_row(catalog, "뷰", obj, "암호화상태변경", _ROLE_BOTH_DIFF,
                              f"암호화 여부: {enc['a']} -> {enc['b']}", server_a, server_b))
        if v.get("body_comparable") is False:
            rows.append(_row(catalog, "뷰", obj, "본문비교불가", _ROLE_BOTH_DIFF,
                              "암호화되어 있어 정의(SELECT 본문) 내용은 비교하지 못함 (존재/컬럼만 비교)", server_a, server_b))
        elif v.get("body_changed") is True:
            note = _format_body_diff_text(v.get("body_a", ""), v.get("body_b", ""), v.get("dialect", "mssql"), v.get("schema", ""))
            rows.append(_row(catalog, "뷰", obj, "내용다름", _ROLE_BOTH_DIFF, note, server_a, server_b))
    return rows


def _proc_diff_rows(catalog: str, proc_diff: dict, server_a: str, server_b: str) -> List[tuple]:
    """리포트에는 아래 두 가지만 표시한다 (파라미터 순서만 다른 경우는 무시):
    프로시저가 한쪽에만 있는 것 / 내용이 다른 것 (실제로 다른 내용만 표시)
    """
    rows = []
    for p in proc_diff.get("procs_removed", []):
        rows.append(_row(catalog, "프로시저", f"{p['schema']}.{p['name']}", "프로시저없음", _ROLE_A_ONLY, "", server_a, server_b))
    for p in proc_diff.get("procs_added", []):
        rows.append(_row(catalog, "프로시저", f"{p['schema']}.{p['name']}", "프로시저없음", _ROLE_B_ONLY, "", server_a, server_b))

    for p in proc_diff.get("procs_changed", []):
        if not p.get("has_content_diff"):
            continue  # 파라미터 순서만 다른 프로시저는 제외
        obj = f"{p['schema']}.{p['name']}"
        for pr in p.get("params_removed", []):
            rows.append(_row(catalog, "프로시저", obj, "입출력값다름", _ROLE_A_ONLY,
                              f"파라미터: {pr['name']} ({server_b}에 없음)", server_a, server_b))
        for pr in p.get("params_added", []):
            rows.append(_row(catalog, "프로시저", obj, "입출력값다름", _ROLE_B_ONLY,
                              f"파라미터: {pr['name']} ({server_a}에 없음)", server_a, server_b))
        for pr in p.get("params_changed", []):
            diffs = ", ".join(f"{k} {v['a']} -> {v['b']}" for k, v in pr["diffs"].items())
            rows.append(_row(catalog, "프로시저", obj, "입출력값다름", _ROLE_BOTH_DIFF,
                              f"파라미터: {pr['name']} ({diffs})", server_a, server_b))
        if p.get("encryption_changed") is not None:
            enc = p["encryption_changed"]
            rows.append(_row(catalog, "프로시저", obj, "암호화상태변경", _ROLE_BOTH_DIFF,
                              f"암호화 여부: {enc['a']} -> {enc['b']}", server_a, server_b))
        if p.get("body_comparable") is False:
            rows.append(_row(catalog, "프로시저", obj, "본문비교불가", _ROLE_BOTH_DIFF,
                              "암호화되어 있어 본문 내용은 비교하지 못함 (존재/파라미터만 비교)", server_a, server_b))
        elif p.get("body_changed") is True:
            note = _format_body_diff_text(p.get("body_a", ""), p.get("body_b", ""), p.get("dialect", "mssql"), p.get("schema", ""))
            rows.append(_row(catalog, "프로시저", obj, "내용다름", _ROLE_BOTH_DIFF, note, server_a, server_b))
    return rows


def _style_header_row(ws, row_idx: int, ncols: int) -> None:
    header_fill = PatternFill(start_color="D9D9D9", end_color="D9D9D9", fill_type="solid")
    for col_idx in range(1, ncols + 1):
        cell = ws.cell(row=row_idx, column=col_idx)
        cell.font = Font(bold=True)
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal="center", vertical="center")


# 엑셀 시트 이름에 못 쓰는 문자(콜론/역슬래시/슬래시/물음표/별표/대괄호) + 31자 길이 제한.
_SHEET_NAME_INVALID_RE = re.compile(r'[:\\/?*\[\]]')
_SHEET_NAME_MAX_LEN = 31


def _sanitize_sheet_title(a_label: str, b_label: str) -> str:
    """비교 1쌍(A vs B)을 나타내는 시트 이름을 만든다. 한 스펙(패치) 폴더 안에서
    여러 비교(DEV-QA, QA-LIVE_전, QA-LIVE_후 등)를 같은 diff.xlsx 하나에 탭으로
    쌓아나가는 구조라, 시트 이름 자체가 "어떤 비교인지"를 나타내는 유일한 단서다."""
    raw = f"{a_label} vs {b_label}"
    cleaned = _SHEET_NAME_INVALID_RE.sub("_", raw).strip()
    cleaned = cleaned[:_SHEET_NAME_MAX_LEN]
    return cleaned or "Sheet"


def _write_comparison_sheet(ws, a_label: str, b_label: str, catalog_results: List[dict]) -> None:
    """비교 1쌍(A vs B)에 대한 결과를 시트 하나에 담는다 - 위쪽에 카탈로그별
    요약(개수) 표, 그 아래에 차이 내역 표를 이어 붙인다 (예전에는 "요약"/"차이내역"
    시트 2개로 나눴었지만, 한 스펙 폴더 안에서 비교를 여러 번 실행할 때마다
    diff.xlsx에 비교쌍 1개당 탭 1개씩만 쌓이도록 하나의 시트로 합쳤다)."""
    ws.append([f"Schema Diff 비교 결과: {a_label} vs {b_label} - 생성 시각: {datetime.datetime.now().isoformat(timespec='seconds')}"])
    ws.append([f"대상 카탈로그 수: {len(catalog_results)}"])
    ws.append([])

    summary_header_row = ws.max_row + 1
    summary_headers = [
        "DB 카탈로그", "구분1", f"{a_label} 개수", f"{b_label} 개수", "공통",
        f"{a_label}만 존재", f"{b_label}만 존재", "차이있음(순서 제외)",
    ]
    ws.append(summary_headers)
    _style_header_row(ws, summary_header_row, len(summary_headers))

    for result in catalog_results:
        catalog = _xlsx_safe(result["catalog"])
        ts = result["table_diff"].get("summary")
        if ts:
            ws.append([catalog, "테이블", ts["total_a"], ts["total_b"], ts["common"], ts["removed"], ts["added"], ts["changed_structural"]])
        tts = result.get("table_type_diff", {}).get("summary")
        if tts:
            ws.append([catalog, "테이블형식", tts["total_a"], tts["total_b"], tts["common"], tts["removed"], tts["added"], tts["changed_structural"]])
        ps = result["proc_diff"].get("summary")
        if ps:
            ws.append([catalog, "프로시저", ps["total_a"], ps["total_b"], ps["common"], ps["removed"], ps["added"], ps["changed_content"]])
        vs = result.get("view_diff", {}).get("summary")
        if vs:
            ws.append([catalog, "뷰", vs["total_a"], vs["total_b"], vs["common"], vs["removed"], vs["added"], vs["changed_content"]])

    ws.append([])
    ws.append([])
    detail_header_row = ws.max_row + 1
    ws.append(_DETAIL_HEADERS)
    _style_header_row(ws, detail_header_row, len(_DETAIL_HEADERS))

    all_rows = []
    for result in catalog_results:
        server_a, server_b = result["server_a"], result["server_b"]
        all_rows.extend(_table_diff_rows(result["catalog"], result["table_diff"], server_a, server_b))
        all_rows.extend(_table_type_diff_rows(result["catalog"], result.get("table_type_diff", {}), server_a, server_b))
        all_rows.extend(_proc_diff_rows(result["catalog"], result["proc_diff"], server_a, server_b))
        all_rows.extend(_view_diff_rows(result["catalog"], result.get("view_diff", {}), server_a, server_b))

    remark_col = len(_DETAIL_HEADERS)
    for row in all_rows:
        visible_cols, role = row[:-1], row[-1]
        ws.append(list(visible_cols))
        row_idx = ws.max_row
        fill_color = _FILL_BY_ROLE.get(role)
        if fill_color:
            fill = PatternFill(start_color=fill_color, end_color=fill_color, fill_type="solid")
            for col_idx in range(1, len(_DETAIL_HEADERS) + 1):
                ws.cell(row=row_idx, column=col_idx).fill = fill

        remark_cell = ws.cell(row=row_idx, column=remark_col)
        remark_cell.alignment = Alignment(wrap_text=True, vertical="top")
        line_count = remark_cell.value.count("\n") + 1 if remark_cell.value else 1
        if line_count > 1:
            ws.row_dimensions[row_idx].height = min(400, 15 * line_count)

    if not all_rows:
        ws.append(["(차이 없음)"])

    # 요약 표(8컬럼)와 차이내역 표(6컬럼)가 같은 시트의 같은 열을 공유하다 보니
    # 컬럼 폭이 완벽히 맞아떨어지지는 않는다(예: F열이 요약에서는 "B만 존재"
    # 개수, 차이내역에서는 폭이 넓어야 하는 "비고"). 두 용도를 다 무난하게
    # 수용하도록 넉넉한 값으로 절충했다.
    widths = [20, 14, 34, 18, 20, 90, 14, 22]
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    # 차이 내역이 길어질 수 있으므로 차이내역 헤더 아래를 스크롤해도 그 헤더
    # 행은 계속 보이도록 고정한다 (요약 표는 어차피 몇 줄 안 되므로 위로 스크롤하면 됨).
    ws.freeze_panes = f"A{detail_header_row + 1}"
    ws.auto_filter.ref = f"A{detail_header_row}:{get_column_letter(len(_DETAIL_HEADERS))}{ws.max_row}"


def build_consolidated_report(out_path: Path, a_label: str, b_label: str, catalog_results: List[dict]) -> Path:
    """catalog_results: [{catalog, server_a, server_b, table_diff, proc_diff, table_type_diff}, ...]

    한 스펙(패치) 폴더 안에서 비교를 여러 번(예: DEV-QA, QA-LIVE_전, QA-LIVE_후)
    실행해도 diff.xlsx 파일 하나에 비교쌍마다 탭이 순서대로 쌓이도록,
    out_path가 이미 있으면 그 워크북을 열어서 시트를 추가(또는 같은 비교쌍을
    재실행한 경우 기존 동명 시트를 지우고 새로 추가)하고, 없으면 새로 만든다."""
    if Workbook is None:
        raise RuntimeError(
            "openpyxl이 이 exe에 포함되어 있지 않아 diff.xlsx를 만들 수 없습니다. "
            "빌드 PC에서 'pip install openpyxl' 후 pyinstaller로 다시 빌드해주세요."
        )
    sheet_title = _sanitize_sheet_title(a_label, b_label)

    if out_path.exists():
        wb = load_workbook(str(out_path))
        if sheet_title in wb.sheetnames:
            # 같은 비교쌍(A-B)을 재실행한 경우 - 최신 결과로 덮어쓴다 (탭 순서상
            # 맨 뒤로 이동하지만, "다시 실행한 게 최신"이라는 관점에서는 자연스럽다).
            del wb[sheet_title]
        ws = wb.create_sheet(title=sheet_title)
    else:
        wb = Workbook()
        ws = wb.active
        ws.title = sheet_title

    _write_comparison_sheet(ws, a_label, b_label, catalog_results)

    wb.save(str(out_path))
    return out_path
