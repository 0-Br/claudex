"""假的 `claude`：记下收到的参数、环境变量与 `--settings` 文件的内容，然后以 0 退出。

由夹具 `fake_claude`（见 `conftest.py`）包成一个可执行的脚本，经 `CLAUDEX_CLAUDE_BIN`
交给 claudex。每次运行在 `FAKE_CLAUDE_RECORD` 所指的文件里追加一行 JSON：`argv`
（不含程序名）、`env`（启动断言需要的非凭据变量）、`cleared_env_present`（应清除但
仍存在的变量名）、`custom_headers_preserved`（合成自定义头是否完整保留且没有其他头）、
`cwd` 与 `settings`（`--settings` 所指文件的内容，没有这个参数时为 None）。
"""

import json
import os
import sys
from pathlib import Path

from claudex.paths import ROOT_ENVS

RECORD_ENV = "FAKE_CLAUDE_RECORD"
RECORDED_ENV = (
    *ROOT_ENVS,
    "CLAUDE_CONFIG_DIR",
    "CLAUDE_CODE_AUTO_COMPACT_WINDOW",
    "CLAUDEX_SESSION_STARTED_AT",
)
CHECKED_ABSENT_ENV = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_BASE_URL",
    "CLAUDEX_SESSION_FILE",
)
SYNTHETIC_CUSTOM_HEADER = "X-Keep: 1"


def main() -> None:
    """记下这一次运行。"""
    argv = sys.argv[1:]
    if argv == ["--version"]:
        sys.stdout.write("0.0.1-test (Claude Code)\n")
        return
    settings: object = None
    if "--settings" in argv:
        settings_file = Path(argv[argv.index("--settings") + 1])
        settings = json.loads(settings_file.read_text(encoding="utf-8"))
    entry = {
        "argv": argv,
        "env": {name: os.environ[name] for name in RECORDED_ENV if name in os.environ},
        "cleared_env_present": [
            name for name in CHECKED_ABSENT_ENV if name in os.environ
        ],
        "custom_headers_preserved": (
            os.environ.get("ANTHROPIC_CUSTOM_HEADERS") == SYNTHETIC_CUSTOM_HEADER
        ),
        "cwd": str(Path.cwd()),
        "settings": settings,
    }
    with Path(os.environ[RECORD_ENV]).open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry, ensure_ascii=False) + "\n")
