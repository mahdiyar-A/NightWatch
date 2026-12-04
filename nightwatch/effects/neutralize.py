"""Neutralise model-written text before it leaves the system (Slack message, ticket comment).

The report summary is model output written after reading attacker-controllable alert titles and log
lines, so it is treated as untrusted text, never as markup:
  * Slack: `&`, `<`, `>` are escaped exactly as Slack documents, which turns every control sequence
    (`<!channel>`, `<!here>`, `<@U123>`, `<#C1>`, `<!subteam^S1>`, `<https://x|label>`) into literal text;
    bare `@channel`/`@here`/`@everyone` get a zero-width space so they cannot notify.
  * Ticket markdown (GitHub): `@user` / `@org/team` mentions are broken with a zero-width space, HTML
    is escaped, and markdown links/images are flattened to "label (url)".
  * Both: URLs whose host is not trusted are defanged (`hxxps://host[.]tld`) so they are neither
    auto-linked nor clickable; trusted hosts come from NIGHTWATCH_TRUSTED_LINK_HOSTS (comma list,
    a host also trusts its subdomains). Default: none trusted (fail closed on outward links).
"""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit

ZWSP = "​"
_URL = re.compile(r"\b(?:https?|ftp)://[^\s<>()\[\]\"'`]+", re.IGNORECASE)
_SLACK_BROADCAST = re.compile(r"@(channel|here|everyone)\b", re.IGNORECASE)
_MD_LINK = re.compile(r"!?\[([^\]\n]{0,500})\]\(\s*([^)\s]{0,2000})(?:\s+\"[^\"\n]*\")?\s*\)")
_MENTION = re.compile(r"(?<![\w`])@(?=[A-Za-z0-9])")


def trusted_hosts() -> set[str]:
    return {h.strip().lower() for h in os.getenv("NIGHTWATCH_TRUSTED_LINK_HOSTS", "").split(",") if h.strip()}


def _is_trusted(url: str, trusted: set[str]) -> bool:
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:
        return False
    return bool(host) and any(host == t or host.endswith("." + t) for t in trusted)


def defang_url(url: str) -> str:
    scheme, sep, rest = url.partition("://")
    host, slash, path = rest.partition("/")
    return scheme.lower().replace("t", "x", 2) + "[:]//" + host.replace(".", "[.]") + slash + path


def _defang_untrusted(text: str, trusted: set[str]) -> str:
    return _URL.sub(lambda m: m.group(0) if _is_trusted(m.group(0), trusted) else defang_url(m.group(0)), text)


def slack_text(text: object) -> str:
    """Safe for Slack `text` and `mrkdwn` fields."""
    s = str(text if text is not None else "")
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    s = _SLACK_BROADCAST.sub(lambda m: "@" + ZWSP + m.group(1), s)
    return _defang_untrusted(s, trusted_hosts())


def ticket_markdown(text: object) -> str:
    """Safe for a GitHub issue/PR comment body."""
    trusted = trusted_hosts()
    s = str(text if text is not None else "")
    s = _MD_LINK.sub(lambda m: f"{m.group(1)} ({m.group(2)})", s)
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    s = _MENTION.sub("@" + ZWSP, s)
    return _defang_untrusted(s, trusted)
