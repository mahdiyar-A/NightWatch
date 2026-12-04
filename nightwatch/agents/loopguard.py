"""Loop guard: stops an investigator from hammering a tool that keeps returning nothing.

Pure code. It wraps a COPY of the tool output (the stored/audited result is untouched) and only ever
APPENDS text, so the model still sees the real result. It never wraps the terminal tool.
Escalation per tool, counted over consecutive empty/error results:
    >= SOFT_AT : soft "pivot or submit_findings" nudge
    >= HARD_AT : hard "your next call MUST be submit_findings"; the runner also narrows the tool list
A good result resets that tool's counter.
"""
from __future__ import annotations

import json
from typing import Any

SOFT_AT = 3
HARD_AT = 5

SOFT_WARNING = ("[NIGHTWATCH-GUARD] This tool has now returned nothing useful {n} times in a row. Change approach: "
                "use a different tool, widen or correct the arguments, or call submit_findings with what you have.")
HARD_WARNING = ("[NIGHTWATCH-GUARD] STOP: {n} consecutive empty or failed results from this tool. "
                "Your next call MUST be submit_findings (use status inconclusive if you have no evidence).")


def is_empty_result(content: str, is_error: bool = False) -> bool:
    """Empty = blank, success false, error set, count 0, or an empty results/series list.
    Output that fails to parse is NOT empty (free text may be a perfectly good answer)."""
    if is_error:
        return True
    if not content or not content.strip():
        return True
    try:
        data: Any = json.loads(content)
    except (ValueError, TypeError):
        return False
    if isinstance(data, list):
        return len(data) == 0
    if not isinstance(data, dict):
        return False
    if data.get("success") is False or data.get("error"):
        return True
    count = data.get("count")
    if isinstance(count, int) and not isinstance(count, bool) and count == 0:
        return True
    for key in ("results", "series"):
        if isinstance(data.get(key), list) and len(data[key]) == 0:
            return True
    return False


class LoopGuard:
    def __init__(self, soft_at: int = SOFT_AT, hard_at: int = HARD_AT):
        self.soft_at, self.hard_at = soft_at, hard_at
        self._streak: dict[str, int] = {}
        self.hard_triggered = False

    def observe(self, tool: str, content: str, is_error: bool = False) -> tuple[str, str | None]:
        """Return (text to show the model, warning level None|'soft'|'hard')."""
        if is_empty_result(content, is_error):
            n = self._streak.get(tool, 0) + 1
            self._streak[tool] = n
        else:
            self._streak[tool] = 0
            return content, None
        if n >= self.hard_at:
            self.hard_triggered = True
            return f"{content}\n\n{HARD_WARNING.format(n=n)}", "hard"
        if n >= self.soft_at:
            return f"{content}\n\n{SOFT_WARNING.format(n=n)}", "soft"
        return content, None
