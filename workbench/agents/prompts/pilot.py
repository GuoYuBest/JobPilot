"""加载主 Agent 的 Markdown 角色指令。"""

from pathlib import Path

PILOT_PROMPT = Path(__file__).with_suffix(".md").read_text(encoding="utf-8").removesuffix("\n")
