"""Org-scoped intake suppression. Invalid matchers never suppress an alert."""
from __future__ import annotations

import logging
from typing import Any

import regex

from ..safety.policy import MATCH_TIMEOUT_S, backtracking_risk

log = logging.getLogger(__name__)
_KEYS = {'service', 'title_regex', 'severity_in', 'label'}


def validate_matcher(matcher: dict[str, Any]) -> None:
    if not isinstance(matcher, dict) or not matcher or set(matcher) - _KEYS:
        raise ValueError('matcher must contain only supported fields')
    if 'service' in matcher and not isinstance(matcher['service'], str):
        raise ValueError('service must be a string')
    if 'severity_in' in matcher and (not isinstance(matcher['severity_in'], list) or
                                      not all(isinstance(v, str) for v in matcher['severity_in'])):
        raise ValueError('severity_in must be a list of strings')
    if 'label' in matcher and (not isinstance(matcher['label'], dict) or
                               not all(isinstance(k, str) and isinstance(v, str) for k, v in matcher['label'].items())):
        raise ValueError('label must map strings to strings')
    if 'title_regex' in matcher:
        pattern = matcher['title_regex']
        if not isinstance(pattern, str) or backtracking_risk(pattern):
            raise ValueError('unsafe title_regex')
        try:
            regex.compile(pattern)
        except regex.error as exc:
            raise ValueError('invalid title_regex') from exc


def matches(matcher: dict[str, Any], alert) -> bool:
    validate_matcher(matcher)
    if 'service' in matcher and matcher['service'].lower() != (alert.service or '').lower():
        return False
    if 'severity_in' in matcher and alert.severity not in matcher['severity_in']:
        return False
    labels = alert.payload.get('labels')
    if 'label' in matcher and (not isinstance(labels, dict) or any(labels.get(k) != v for k, v in matcher['label'].items())):
        return False
    if 'title_regex' in matcher:
        try:
            if not regex.search(matcher['title_regex'], alert.title, timeout=MATCH_TIMEOUT_S):
                return False
        except TimeoutError:
            return False  # uncertain matches must not suppress investigations
    return True


async def decide(conn, org: str, alert, now) -> str | None:
    for table, kind in (('silences', 'silence'), ('maintenance_windows', 'maintenance')):
        rows = await conn.fetch(f'SELECT id, matcher FROM {table} WHERE org=$1 AND starts_at <= $2 AND ends_at > $2 ORDER BY id', org, now)
        for row in rows:
            try:
                if matches(row['matcher'], alert):
                    return f'{kind}:{row["id"]}'
            except ValueError:
                log.warning('Invalid %s matcher %s; not suppressing', kind, row['id'])
    return None
