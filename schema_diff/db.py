"""SQL Server 접속 (서버별로 AD/Windows 통합 인증 또는 SQL ID/PW 인증 선택 가능).

MySQL 접속(connect_mysql)도 이 모듈에 함께 있다 - pymysql(순수 파이썬)을 쓰므로
ODBC 드라이버 설치가 필요 없고, 인증은 ID/PW만 지원한다.

pyodbc는 이 저장소의 리눅스 개발 환경에는 설치되어 있지 않다 (실행은 사용자의
Windows PC/VDI에서만 이루어짐). 그래서 import를 지연시켜서, 이 모듈을 참조만
하고 실제 연결을 시도하지 않는 한(예: 단위 테스트) ImportError가 나지 않도록 한다.
"""

from __future__ import annotations

import re
from typing import List, Optional

# 흔히 설치되어 있는 순서대로 시도. 사용자가 --driver 옵션으로 강제 지정할 수도 있다.
KNOWN_DRIVERS: List[str] = [
    "ODBC Driver 18 for SQL Server",
    "ODBC Driver 17 for SQL Server",
    "ODBC Driver 13 for SQL Server",
    "SQL Server Native Client 11.0",
    "SQL Server",
]


class ConnectionError_(Exception):
    pass


def _escape_conn_value(value: str) -> str:
    """ODBC 연결 문자열 값에 세미콜론/중괄호 등 특수문자가 있어도 안전하도록
    중괄호로 감싼다 (내부 '}'는 두 번 써서 이스케이프)."""
    return "{" + value.replace("}", "}}") + "}"


def _build_conn_str(
    server: str,
    catalog: str,
    driver: str,
    username: Optional[str] = None,
    password: Optional[str] = None,
) -> str:
    # username이 주어지면 SQL 인증(ID/PW), 없으면 Trusted_Connection(AD/Windows 통합 인증).
    if username:
        auth_part = (
            f"UID={_escape_conn_value(username)};"
            f"PWD={_escape_conn_value(password or '')};"
        )
    else:
        auth_part = "Trusted_Connection=yes;"
    # TrustServerCertificate=yes -> 사내망 자체서명 인증서 등으로 인한 encrypt 협상 실패 방지.
    return (
        f"DRIVER={{{driver}}};SERVER={server};DATABASE={catalog};"
        f"{auth_part}TrustServerCertificate=yes;"
    )


def connect(
    server: str,
    catalog: str,
    driver: Optional[str] = None,
    timeout: int = 10,
    username: Optional[str] = None,
    password: Optional[str] = None,
):
    """지정한 서버/카탈로그로 커넥션을 연다.

    username을 지정하면 SQL 인증(ID/PW), 지정하지 않으면 AD/Windows 통합 인증
    (Trusted_Connection)을 사용한다. driver를 명시하지 않으면 KNOWN_DRIVERS를
    순서대로 시도한다.
    """
    try:
        import pyodbc  # 지연 import
    except ImportError as e:
        raise ConnectionError_(
            "pyodbc가 설치되어 있지 않습니다. Windows PC에서 "
            "'pip install pyodbc' 후 실행해주세요."
        ) from e

    candidates = [driver] if driver else KNOWN_DRIVERS
    last_err = None
    for drv in candidates:
        conn_str = _build_conn_str(server, catalog, drv, username=username, password=password)
        try:
            return pyodbc.connect(conn_str, timeout=timeout)
        except pyodbc.Error as e:  # noqa: PERF203 - 드라이버별 순차 시도가 목적
            last_err = e
            continue

    auth_desc = f"SQL 인증(ID={username})" if username else "AD/Windows 통합 인증"
    raise ConnectionError_(
        f"[{server}] {catalog} 접속 실패 ({auth_desc}). 시도한 드라이버: {candidates}. "
        f"마지막 오류: {last_err}\n"
        "설치된 ODBC 드라이버 이름이 다르면 --driver 옵션으로 정확한 이름을 지정하세요 "
        "(ODBC 데이터 원본 관리자에서 확인 가능). ID/PW 인증이라면 계정 정보가 맞는지도 "
        "확인하세요."
    )


def fetch_all(conn, sql: str, params: tuple = ()) -> List[dict]:
    """쿼리를 실행하고 컬럼명을 key로 하는 dict 리스트로 반환."""
    cursor = conn.cursor()
    cursor.execute(sql, params) if params else cursor.execute(sql)
    columns = [col[0] for col in cursor.description]
    rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    cursor.close()
    return rows


DEFAULT_MYSQL_PORT = 3306


def parse_mysql_server(server: str) -> tuple:
    """"host", "host:3306", "host,3306"(MSSQL 방식으로 입력해도 허용), "[::1]:3306"(IPv6)를
    (host, port)로 나눈다. 포트가 없거나 숫자가 아니면 기본 포트(3306)를 쓴다."""
    server = server.strip()
    bracketed = re.match(r"^\[(.+)\](?::(\d+))?$", server)
    if bracketed:
        return bracketed.group(1), int(bracketed.group(2)) if bracketed.group(2) else DEFAULT_MYSQL_PORT
    if "," not in server and server.count(":") > 1:
        return server, DEFAULT_MYSQL_PORT  # 대괄호 없는 IPv6 주소 - 전체를 호스트로 본다
    for sep in (",", ":"):
        if sep in server:
            host, _, port_text = server.rpartition(sep)
            host, port_text = host.strip(), port_text.strip()
            if host and port_text.isdigit():
                return host, int(port_text)
            if host and not port_text:
                return host, DEFAULT_MYSQL_PORT  # "host:" 처럼 포트만 빠진 경우
    return server, DEFAULT_MYSQL_PORT


_TLS_REQUIRED_HINTS = ("secure transport", "ssl connection", "insecure transport", "requires secure")


def connect_mysql(
    server: str,
    catalog: str,
    timeout: int = 10,
    username: Optional[str] = None,
    password: Optional[str] = None,
):
    """MySQL 서버의 지정한 database(=이 도구의 "카탈로그")로 접속한다.
    접속 시점에 database를 지정하므로 별도의 USE 문은 필요 없다."""
    try:
        import pymysql  # 지연 import
    except ImportError as e:
        raise ConnectionError_(
            "pymysql이 설치되어 있지 않습니다. Windows PC에서 "
            "'pip install pymysql' 후 실행해주세요."
        ) from e

    host, port = parse_mysql_server(server)

    def _open(ssl_context=None):
        kwargs = dict(
            host=host, port=port, user=username or "", password=password or "",
            database=catalog, charset="utf8mb4", connect_timeout=timeout, autocommit=True,
        )
        if ssl_context is not None:
            kwargs["ssl"] = ssl_context
        return pymysql.connect(**kwargs)

    try:
        try:
            return _open()
        except Exception as first_error:  # noqa: BLE001 - pymysql은 여러 예외 타입을 던진다
            # 서버가 TLS 연결만 허용하는 경우(require_secure_transport=ON)에는 인증서 검증 없이
            # TLS로 다시 시도한다 - MSSQL 접속의 TrustServerCertificate=yes와 같은 취지(사내망
            # 자체서명 인증서 등).
            if not any(h in str(first_error).lower() for h in _TLS_REQUIRED_HINTS):
                raise
            import ssl
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            return _open(context)
    except Exception as e:  # noqa: BLE001
        raise ConnectionError_(
            f"[{host}:{port}] {catalog} MySQL 접속 실패 (ID={username}). 마지막 오류: {e}\n"
            "서버 주소/포트, 계정 정보, 해당 database에 대한 조회 권한을 확인하세요."
        ) from e
