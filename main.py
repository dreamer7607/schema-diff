"""Schema Diff 실행 진입점.

exe 빌드:
    pyinstaller --onefile --console --collect-all openpyxl --hidden-import pymysql main.py --name SchemaDiff

빌드는 인터넷이 되는 PC(pip install 가능한 환경)에서 수행한 뒤,
생성된 dist/SchemaDiff.exe 파일만 VDI로 옮겨서 사용합니다.

콘솔 창이 오류로 인해 즉시 닫혀버리는 것을 막기 위해, main() 실행 전체를
감싸서 예상치 못한 예외가 나도 (1) 전체 traceback을 화면에 출력하고
(2) 실행 위치에 로그 파일로 남기고 (3) 엔터를 누르기 전까지 창이 닫히지
않도록 한다. exe를 더블클릭으로 실행했을 때도 오류 내용을 반드시 볼 수 있게
하기 위한 안전장치다.
"""

import datetime
import sys
import traceback
from pathlib import Path

from schema_diff.cli import main

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n사용자에 의해 중단되었습니다.")
        sys.exit(130)
    except SystemExit:
        raise
    except BaseException:
        err_text = traceback.format_exc()
        print("\n" + "=" * 60)
        print("예상치 못한 오류로 프로그램이 중단되었습니다. 아래 내용을 확인하세요.")
        print("=" * 60)
        print(err_text)
        try:
            ts = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
            log_path = Path.cwd() / f"schema_diff_crash_{ts}.log"
            log_path.write_text(err_text, encoding="utf-8")
            print(f"오류 내용을 다음 파일에도 저장했습니다: {log_path}")
        except Exception:
            print("(로그 파일 저장에도 실패했습니다 - 폴더 쓰기 권한을 확인하세요)")
        input("\n엔터를 누르면 창을 닫습니다...")
        sys.exit(1)
