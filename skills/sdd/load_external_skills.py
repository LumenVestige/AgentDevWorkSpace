#!/usr/bin/env python3
"""独立 SessionStart hook：按 agent-workspace/skills/custom/package.json5 自动装载外部自定义 skill。"""
import json
import os
from pathlib import Path
import sys

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
WS = HERE.parents[2]
sys.path.insert(0, str(WS / "skills/common"))
from _custom_skills import format_context, sync_external_skills


def main():
    root = WS.parent
    skills = sync_external_skills(root)
    context = format_context(skills, client=os.environ.get("AGENTDEV_CLIENT"))
    print(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": context,
        }
    }, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError) as error:
        print(f"外部 skill 加载失败，请修正 agent-workspace/skills/custom/package.json5 后重试：{error}", file=sys.stderr)
        sys.exit(1)
