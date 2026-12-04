"""Markdown runbook ingestion and search."""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from rank_bm25 import BM25Okapi

from nightwatch.providers.base import ToolResult
from nightwatch.providers.fixtures import FIXTURE_TOOLS
from nightwatch.util import split_frontmatter

_TOKEN = re.compile(r"[\w]+", re.UNICODE)
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def _values(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value] if isinstance(value, list) else []


def _reviewed(value: Any) -> tuple[str | None, bool]:
    try:
        parsed = value.date() if isinstance(value, datetime) else value if isinstance(value, date) else date.fromisoformat(str(value))
        return parsed.isoformat(), parsed < date.today() - timedelta(days=180)
    except (TypeError, ValueError):
        return None, True


@dataclass
class _Chunk:
    id: str
    title: str
    snippet: str
    services: list[str]
    tags: list[str]
    last_reviewed: str | None
    stale: bool


def _sections(body: str):
    headings: list[str] = []
    lines: list[str] = []
    for line in body.splitlines():
        match = _HEADING.match(line)
        if match:
            if lines and any(line.strip() for line in lines):
                yield headings[:], '\n'.join(lines).strip()
            lines = []
            level = len(match.group(1))
            headings = headings[:level - 1]
            headings.append(match.group(2))
        else:
            lines.append(line)
    if lines and any(line.strip() for line in lines):
        yield headings, '\n'.join(lines).strip()
    elif headings:
        yield headings, ''


class RunbookStore:
    def __init__(self, directory: str | Path):
        self.chunks: list[_Chunk] = []
        root = Path(directory)
        for path in sorted(root.rglob('*.md')) if root.is_dir() else []:
            if '.git' in path.relative_to(root).parts:
                continue
            text = path.read_text(encoding='utf-8')
            split = split_frontmatter(text)
            metadata: dict[str, Any] = {}
            body = text
            if split:
                header, body = split
                try:
                    parsed = yaml.safe_load(header)
                    metadata = parsed if isinstance(parsed, dict) else {}
                except yaml.YAMLError:
                    metadata = {}
            title = str(metadata.get('title') or path.stem)
            reviewed, stale = _reviewed(metadata.get('last_reviewed'))
            number = 0
            for headings, content in _sections(body):
                prefix = ' > '.join(headings)[:1000]
                prefix = prefix + '\n' if prefix else ''
                size = 1200 - len(prefix)
                for offset in range(0, max(len(content), 1), size):
                    number += 1
                    self.chunks.append(_Chunk(f'{path.stem}#{number}', title,
                        prefix + content[offset:offset + size], _values(metadata.get('services')),
                        _values(metadata.get('tags')), reviewed, stale))
        self._documents = [_tokens(f'{c.title} {c.snippet}') for c in self.chunks]
        self._index = BM25Okapi(self._documents) if self._documents and any(self._documents) else None

    def search(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        terms = _tokens(query)
        if not terms or self._index is None or limit <= 0:
            return []
        scores = self._index.get_scores(terms)
        hits = []
        for chunk, document, score in zip(self.chunks, self._documents, scores):
            metadata_tokens = set(_tokens(' '.join(chunk.services + chunk.tags)))
            overlap = set(terms) & (set(document) | metadata_tokens)
            if not overlap:
                continue
            boost = len(set(terms) & metadata_tokens)
            hits.append({'id': chunk.id, 'title': chunk.title, 'snippet': chunk.snippet,
                         'score': float(score) + boost, 'last_reviewed': chunk.last_reviewed,
                         'stale': chunk.stale})
        hits.sort(key=lambda hit: -hit['score'])
        return hits[:limit]


class RunbookProvider:
    name = 'runbooks'
    tools = [spec for spec in FIXTURE_TOOLS if spec.name == 'runbook_search']

    def __init__(self, store: RunbookStore):
        self.store = store

    async def call(self, tool: str, args: dict[str, Any], ctx: Any) -> ToolResult:
        if tool != 'runbook_search':
            return ToolResult(json.dumps({'success': False, 'error': f'unknown tool {tool!r}'}), is_error=True)
        results = self.store.search(args.get('query') or '')
        return ToolResult(json.dumps({'count': len(results), 'results': results}))
