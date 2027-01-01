"""공통 설정, 필터 패턴 매칭, 파일명 정규화 유틸리티."""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass, field
from typing import List

DEFAULT_CATALOG = "GOLFZON_DB"

# Windows 파일시스템에서 사용할 수 없는 문자 (콜론, 백슬래시, 슬래시, 별표, 물음표,
# 큰따옴표, 부등호, 파이프) + 공백은 파일명 조합 시 언더스코어로 치환한다.
_INVALID_FILENAME_CHARS = re.compile(r'[:\\/*?"<>|\s]+')


def sanitize_filename_component(value: str) -> str:
    """서버 주소(IP:포트 등)나 카탈로그명을 안전한 파일명 조각으로 변환한다."""
    value = value.strip()
    value = _INVALID_FILENAME_CHARS.sub("_", value)
    return value.strip("_") or "unknown"


def parse_pattern_list(raw: str) -> List[str]:
    """콤마로 구분된 패턴 문자열을 리스트로 변환한다. 빈 문자열/공백은 제거."""
    if not raw:
        return []
    return [p.strip() for p in raw.split(",") if p.strip()]


def match_any_pattern(name: str, patterns: List[str]) -> bool:
    """이름이 패턴 목록 중 하나라도 매칭되면 True. 대소문자 무시, '*'/'?' 와일드카드 지원."""
    if not patterns:
        return False
    lname = name.lower()
    return any(fnmatch.fnmatch(lname, p.lower()) for p in patterns)


def is_object_included(name: str, include_patterns: List[str], exclude_patterns: List[str]) -> bool:
    """포함/불포함 필터를 적용한다.

    규칙:
    - exclude 패턴에 매칭되면 무조건 제외.
    - include 패턴이 하나라도 지정되어 있으면, 그 중 하나에 매칭되어야만 포함.
    - include 패턴이 비어있으면 (exclude에 안 걸리는 한) 전부 포함.
    """
    if match_any_pattern(name, exclude_patterns):
        return False
    if include_patterns:
        return match_any_pattern(name, include_patterns)
    return True


def is_object_included_any(names: List[str], include_patterns: List[str], exclude_patterns: List[str]) -> bool:
    """이름 후보가 여러 개(예: 테이블명 단독 "TB_X"와 스키마 포함 "dbo.TB_X")일 때
    쓰는 버전. is_object_included()를 후보 하나씩 따로 호출해서 OR로 묶으면 안
    된다 - 예를 들어 exclude로 "_*"를 넣었을 때 "_LOG"(테이블명만)는 매칭되어
    제외되지만 "dbo._LOG"(스키마 포함)는 "_"로 시작하지 않아 매칭이 안 되고,
    그 결과가 그대로 "포함"으로 판정되어버려 exclude가 무력화된다. 그래서
    exclude/include 판정 자체를 후보 전체에 대해 한 번에 내린다:
    - 후보 중 하나라도 exclude 패턴에 매칭되면 무조건 제외.
    - include 패턴이 지정되어 있으면, 후보 중 하나라도 매칭되어야 포함.
    """
    if any(match_any_pattern(n, exclude_patterns) for n in names):
        return False
    if include_patterns:
        return any(match_any_pattern(n, include_patterns) for n in names)
    return True


@dataclass
class FilterConfig:
    table_include: List[str] = field(default_factory=list)
    table_exclude: List[str] = field(default_factory=list)
    proc_include: List[str] = field(default_factory=list)
    proc_exclude: List[str] = field(default_factory=list)
    # 사용자 지정 테이블 형식(User-Defined Table Type, sys.table_types) 필터.
    # 기본값(포함=모두, 불포함=없음)은 다른 세 쌍과 동일하게 빈 리스트다.
    table_type_include: List[str] = field(default_factory=list)
    table_type_exclude: List[str] = field(default_factory=list)
    # 뷰(View, sys.views) 필터. 다른 네 쌍과 완전히 동일한 규칙(기본값: 포함=모두,
    # 불포함=없음).
    view_include: List[str] = field(default_factory=list)
    view_exclude: List[str] = field(default_factory=list)

    def table_ok(self, name: str) -> bool:
        return is_object_included(name, self.table_include, self.table_exclude)

    def proc_ok(self, name: str) -> bool:
        return is_object_included(name, self.proc_include, self.proc_exclude)

    def table_type_ok(self, name: str) -> bool:
        return is_object_included(name, self.table_type_include, self.table_type_exclude)

    def view_ok(self, name: str) -> bool:
        return is_object_included(name, self.view_include, self.view_exclude)

    def table_ok_any(self, names: List[str]) -> bool:
        """테이블명 단독/스키마 포함 등 여러 후보 문자열 중 하나라도 대상이면 포함
        (단, exclude는 후보 중 하나만 걸려도 제외 - is_object_included_any 참고)."""
        return is_object_included_any(names, self.table_include, self.table_exclude)

    def proc_ok_any(self, names: List[str]) -> bool:
        return is_object_included_any(names, self.proc_include, self.proc_exclude)

    def table_type_ok_any(self, names: List[str]) -> bool:
        return is_object_included_any(names, self.table_type_include, self.table_type_exclude)

    def view_ok_any(self, names: List[str]) -> bool:
        return is_object_included_any(names, self.view_include, self.view_exclude)

    def to_dict(self) -> dict:
        return {
            "table_include": self.table_include,
            "table_exclude": self.table_exclude,
            "proc_include": self.proc_include,
            "proc_exclude": self.proc_exclude,
            "table_type_include": self.table_type_include,
            "table_type_exclude": self.table_type_exclude,
            "view_include": self.view_include,
            "view_exclude": self.view_exclude,
        }

    @staticmethod
    def from_dict(d: dict) -> "FilterConfig":
        return FilterConfig(
            table_include=list(d.get("table_include", [])),
            table_exclude=list(d.get("table_exclude", [])),
            proc_include=list(d.get("proc_include", [])),
            proc_exclude=list(d.get("proc_exclude", [])),
            table_type_include=list(d.get("table_type_include", [])),
            table_type_exclude=list(d.get("table_type_exclude", [])),
            view_include=list(d.get("view_include", [])),
            view_exclude=list(d.get("view_exclude", [])),
        )


@dataclass
class ServerConnectionInfo:
    """SQL Server 접속 정보 (AD/Windows 통합 인증, ID/PW 인증 둘 다 공통으로 쓴다 -
    실제 인증 방식/자격증명은 별도로 cli.py의 _prompt_auth()에서 받는다)."""
    server: str  # 예: "192.168.0.10" 또는 "192.168.0.10,1433" 또는 "MYSERVER\\INSTANCE"
    label: str = ""  # 파일명에 쓸 서버 식별자 (생략 시 server 값 사용)

    def file_label(self) -> str:
        return sanitize_filename_component(self.label or self.server)
