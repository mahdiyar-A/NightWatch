"""Text hygiene for incident memory.

A memory note is written by a model that read attacker-controllable alert and log text, and it is later fed
back to other models (as a search result) and shown to humans. So the same three steps run on the way in and
on the way out; neither side trusts the other:

  * redaction (`safety.redact`): deterministic secret removal. Idempotent. It fails OPEN by design (see
    safety.redaction); a leak here is no worse than a leak anywhere else in the pipeline.
  * neutralisation (`effects.neutralize.ticket_markdown`): mentions, links, HTML and markdown images stop
    being live markup.
  * the input rail (`safety.check_input`): text that looks like an instruction to a model is quarantined, which
    FAILS CLOSED (a rail error counts as a match), because a poisoned note would otherwise persist and
    re-enter every future investigation.
"""
from __future__ import annotations

import html

from ..effects.neutralize import ticket_markdown
from ..safety import RailResult, check_input, redact

ROOT_CAUSE_CAP = 500
RESOLUTION_CAP = 400
TITLE_CAP = 200


def _clip(text: object, cap: int) -> str:
    s = " ".join(str(text if text is not None else "").split())
    return s if len(s) <= cap else s[: cap - 1].rstrip() + "…"


def clean_for_storage(text: object, cap: int) -> str:
    """Clip, redact, neutralise. The database never holds live markup or secrets from a note."""
    return ticket_markdown(redact(_clip(text, cap)))


def clean_for_display(text: object, cap: int) -> str:
    """Same guarantees again at read time, without double escaping.

    `ticket_markdown` escapes `& < >`; running it over already-escaped text would turn `&amp;` into
    `&amp;amp;` on every read. Unescaping first makes the whole function idempotent, and it still catches
    rows that were written by an older version or edited directly in the database."""
    return ticket_markdown(redact(_clip(html.unescape(str(text if text is not None else '')), cap)))


def screen(*texts: object) -> RailResult:
    """Run the input rail over every piece of note text; the first hit wins."""
    for text in texts:
        if text:
            res = check_input(str(text))
            if not res.allowed:
                return res
    return RailResult(True)
