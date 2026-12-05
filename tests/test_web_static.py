"""Static checks on the web console (nightwatch/web): safe DOM use, no external resources, keys kept out of
long-lived storage, small readable files, valid UTF-8, JS that parses, readable contrast, and a legend whose
every state word is handled in the code."""
from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

import pytest

WEB = Path(__file__).resolve().parents[1] / 'nightwatch' / 'web'
FILES = sorted(p for p in WEB.rglob('*') if p.is_file() and '__pycache__' not in p.parts)
JS = [p for p in FILES if p.suffix == '.js']
TEXT_SUFFIXES = {'.html', '.css', '.js'}
SVG_NAMESPACE = 'http' + '://www.w3.org/2000/svg'   # an XML namespace name, never fetched


def _text(path: Path) -> str:
    return path.read_text(encoding='utf-8')


def test_layout_is_index_css_and_js_modules():
    names = {p.relative_to(WEB).as_posix() for p in FILES}
    assert 'index.html' in names and 'css/app.css' in names and 'js/main.js' in names
    assert all(p.suffix in TEXT_SUFFIXES for p in FILES), names


def test_every_file_is_valid_utf8_without_bom():
    for path in FILES:
        raw = path.read_bytes()
        raw.decode('utf-8')                      # raises on invalid UTF-8
        assert not raw.startswith(b'\xef\xbb\xbf'), f'{path.name} has a BOM'


def test_source_is_plain_ascii():
    # Non-ASCII glyphs are written as \u escapes so no editor or shell can mangle them.
    for path in FILES:
        bad = [(i + 1, line) for i, line in enumerate(_text(path).splitlines()) if not line.isascii()]
        assert not bad, f'{path.name}: non-ASCII on lines {[n for n, _ in bad][:5]}'


def test_file_sizes_stay_readable():
    total = 0
    for path in FILES:
        lines = _text(path).splitlines()
        total += len(lines)
        assert len(lines) < 450, f'{path.name} has {len(lines)} lines'
        assert max((len(line) for line in lines), default=0) <= 200, f'{path.name} has a line over 200 characters'
        assert path.stat().st_size < 40_000, path.name
    assert total < 1900, f'{total} lines in total'


def test_no_html_injection_sinks_or_eval():
    forbidden = ['inner' + 'HTML', 'outer' + 'HTML', 'insertAdjacent' + 'HTML', 'document.' + 'write',
                 'ev' + 'al(', 'new ' + 'Function', 'DOMParser', 'createContextualFragment']
    for path in FILES:
        text = _text(path)
        for word in forbidden:
            assert word not in text, f'{word} in {path.name}'


def test_no_external_urls():
    for path in FILES:
        text = _text(path).replace(SVG_NAMESPACE, '')
        assert not re.search(r'(?i)\b(?:https?|wss?|ftp):|//[a-z0-9.-]+\.[a-z]{2,}/', text), path.name
        assert '@import' not in text and 'url(' not in text, path.name


def test_api_key_is_never_in_long_lived_storage_or_urls():
    for path in FILES:
        text = _text(path)
        assert 'local' + 'Storage' not in text, path.name
        assert 'document.cookie' not in text, path.name
    api = _text(WEB / 'js' / 'api.js')
    assert 'sessionStorage' in api and "'X-API-Key'" in api
    for path in JS:   # the key never goes into a query string
        assert not re.search(r'[?&](api_?key|key|token)=', _text(path), re.I), path.name


def _parse_check(node: str, source: str) -> subprocess.CompletedProcess:
    # `node --check file.js` can miss errors in a file detected as an ES module; checking the source from stdin
    # with an explicit module input type always parses it as the browser will.
    return subprocess.run([node, '--check', '--input-type=module'], input=source, capture_output=True,
                          text=True, encoding='utf-8', timeout=60)


@pytest.mark.skipif(shutil.which('node') is None, reason='node is not installed')
def test_javascript_parses():
    node = shutil.which('node')
    assert _parse_check(node, 'export const f = () => g(1, (2);').returncode != 0   # the checker does catch errors
    for path in JS:
        result = _parse_check(node, _text(path))
        assert result.returncode == 0, f'{path.name}: {result.stderr[:500]}'


def _luminance(color: str) -> float:
    channels = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def _contrast(a: str, b: str) -> float:
    hi, lo = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def test_palette_pairs_meet_wcag_aa():
    palette = dict(re.findall(r'--([\w-]+):\s*(#[0-9A-Fa-f]{6})', _text(WEB / 'css' / 'app.css')))
    # Every text colour on every background it is used on: 4.5:1 (normal text).
    for fg in ('ink', 'ink-soft', 'amber-text', 'brick', 'slate'):
        for bg in ('paper', 'paper-deep'):
            ratio = _contrast(palette[fg], palette[bg])
            assert ratio >= 4.5, f'{fg} on {bg}: {ratio:.2f}'
    assert _contrast(palette['paper'], palette['ink']) >= 4.5          # paper text on ink (ticked step numbers)
    # Non-text marks that carry meaning (flame, unknown dashed border) need 3:1 against the page.
    assert _contrast(palette['slate'], palette['paper']) >= 3


def test_every_legend_word_is_handled_in_code():
    html = _text(WEB / 'index.html')
    code = '\n'.join(_text(p) for p in JS)
    words = re.findall(r'data-(?:word|lantern)="([a-z_]+)"', html)
    assert len(words) >= 25, words
    for word in words:
        assert re.search(rf"['\"]{word}['\"]|\b{word}:", code), f'legend word {word!r} is not handled in the JS'
    # The three-pin vocabulary from the backend must all be in the legend.
    for word in ('pending', 'authorized', 'expired', 'revoked', 'not_started', 'started', 'completed',
                 'unobserved', 'accepted', 'succeeded', 'rejected', 'unknown'):
        assert word in words


def test_honesty_sentences_are_present():
    code = '\n'.join(_text(p) for p in JS)
    assert 'may or may not have landed; the system will look before it acts' in code
    assert 'no finding, stub recorded' in code
    assert 'treated as untrusted' in code
    assert 'scripted demo model' in code.lower() or 'Scripted demo model' in code
