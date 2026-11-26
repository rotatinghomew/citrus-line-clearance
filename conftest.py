"""让 pytest 与 unittest 都能从仓库根导入 backend 包。

`python3 -m unittest discover -s tests` 会自动把 cwd 放入 sys.path；
根级 conftest 则保证直接运行 `pytest` 时同样可导入。
"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
