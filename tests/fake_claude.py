"""假的 `claude`：记下收到的参数、环境变量与 `--settings` 文件的内容，然后以 0 退出。

由夹具 `fake_claude`（见 `conftest.py`）包成一个可执行的脚本，经 `CLAUDEX_CLAUDE_BIN`
交给 claudex。每次运行在 `FAKE_CLAUDE_RECORD` 所指的文件里追加一行 JSON：`argv`
（不含程序名）、`env`（完整的环境）、`cwd` 与 `settings`（`--settings` 所指文件的内容，
没有这个参数时为 None）。
"""

import json
import os
import sys
from pathlib import Path

RECORD_ENV = "FAKE_CLAUDE_RECORD"


def main() -> None:
    """记下这一次运行。"""
    argv = sys.argv[1:]
    settings: object = None
    if "--settings" in argv:
        settings_file = Path(argv[argv.index("--settings") + 1])
        settings = json.loads(settings_file.read_text(encoding="utf-8"))
    entry = {
        "argv": argv,
        "env": dict(os.environ),
        "cwd": str(Path.cwd()),
        "settings": settings,
    }
    with Path(os.environ[RECORD_ENV]).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
