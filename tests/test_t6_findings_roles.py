"""T6: findings contract (every failure mode), stub validity, and the markdown role registry."""
import logging

import pytest
import yaml

from nightwatch.agents.findings import (FINDINGS_TEMPLATE, REQUIRED_KEYS, REQUIRED_SECTIONS, FindingsError,
                                        finalize_document, make_stub, one_line, storage_uri, validate_findings)
from nightwatch.agents.roles import FileRoleRegistry, default_registry, parse_role
from nightwatch.providers.fixtures import FIXTURE_TOOLS

GOOD_META = {
    "agent_id": "sa_1", "purpose": "why oom", "status": "succeeded", "tools_used": ["logs_query"],
    "citations": ["log-002"], "self_assessed_strength": "strong", "follow_ups_suggested": ["check limits"],
}
GOOD_BODY = ("## Summary\nOOMKilled.\n## Evidence\nlog-002 says so.\n## Reasoning\nExit 137.\n"
             "## What I ruled out\nDeploy.\n")


def doc(meta=None, body=GOOD_BODY, drop=(), **over):
    m = {**GOOD_META, **(meta or {}), **over}
    for k in drop:
        m.pop(k, None)
    return "---\n" + yaml.safe_dump(m, sort_keys=False) + "---\n" + body


def test_good_document_validates():
    p = validate_findings(doc())
    assert p.status == "succeeded" and p.strength == "strong" and p.citations == ["log-002"]


@pytest.mark.parametrize("key", REQUIRED_KEYS)
def test_every_missing_key_is_reported(key):
    with pytest.raises(FindingsError, match=f"`{key}`"):
        validate_findings(doc(drop=[key]))


@pytest.mark.parametrize("over,needle", [
    ({"status": "done"}, "status"),
    ({"status": None}, "`status`"),
    ({"self_assessed_strength": "very"}, "self_assessed_strength"),
    ({"self_assessed_strength": "moderate", "citations": []}, "requires at least one citation"),
    ({"self_assessed_strength": "strong", "citations": ["", "  "]}, "requires at least one citation"),
    ({"tools_used": "logs_query"}, "`tools_used` must be a YAML list"),
    ({"citations": "log-002"}, "`citations` must be a YAML list"),
    ({"follow_ups_suggested": {"a": 1}}, "`follow_ups_suggested` must be a YAML list"),
    ({"citations": [{"id": "x"}]}, "plain strings"),
    ({"agent_id": ""}, "agent_id"),
])
def test_bad_values(over, needle):
    with pytest.raises(FindingsError, match=needle):
        validate_findings(doc(over))


@pytest.mark.parametrize("title", REQUIRED_SECTIONS)
def test_every_missing_section_is_reported(title):
    body = GOOD_BODY.replace(f"## {title}\n", "")
    with pytest.raises(FindingsError, match=f"## {title}"):
        validate_findings(doc(body=body))


@pytest.mark.parametrize("text,needle", [
    ("", "empty"),
    ("just prose", "frontmatter"),
    ("---\nnever closed\n", "frontmatter"),
    ("---\n: : [unclosed\n  - {\n---\n" + GOOD_BODY, "not valid YAML"),
    ("---\n- a\n- b\n---\n" + GOOD_BODY, "mapping"),
    ("---\n---\n" + GOOD_BODY, "mapping"),
])
def test_garbage_input(text, needle):
    with pytest.raises(FindingsError, match=needle):
        validate_findings(text)


def test_non_string_input_does_not_crash():
    with pytest.raises(FindingsError):
        validate_findings(None)  # type: ignore[arg-type]


def test_all_problems_listed_at_once():
    with pytest.raises(FindingsError) as e:
        validate_findings(doc(drop=["citations", "purpose"], status="bogus", body="## Summary\nx\n"))
    msg = str(e.value)
    assert "citations" in msg and "purpose" in msg and "status" in msg and "## Evidence" in msg


def test_windows_newlines_and_code_fence_tolerated():
    validate_findings(doc().replace("\n", "\r\n"))
    validate_findings("```markdown\n" + doc() + "```")


def test_fabricated_ids_are_ignored_and_replaced():
    d = doc({"incident_id": 999, "run_id": 888, "agent_id": "someone_else"})
    parsed = validate_findings(d)
    assert "incident_id" not in parsed.meta and "run_id" not in parsed.meta
    stored = finalize_document(parsed, run_id=7, incident_id=3, agent_id="sa_1", tools_used=["k8s_get"])
    meta = yaml.safe_load(stored.split("---\n")[1])
    assert (meta["run_id"], meta["incident_id"], meta["agent_id"]) == (7, 3, "sa_1")
    assert meta["tools_used"] == ["k8s_get"]
    assert validate_findings(stored).citations == ["log-002"]        # finalized docs stay valid


def test_template_has_no_ids_and_is_complete():
    assert "run_id" not in FINDINGS_TEMPLATE and "incident_id" not in FINDINGS_TEMPLATE
    for k in REQUIRED_KEYS:
        assert f"{k}:" in FINDINGS_TEMPLATE
    for s in REQUIRED_SECTIONS:
        assert f"## {s}" in FINDINGS_TEMPLATE


@pytest.mark.parametrize("status", ["failed", "timeout", "inconclusive", "cancelled"])
def test_stub_passes_the_same_validator(status):
    nasty = "boom: {bad yaml} \n--- \n## Summary\r\n" + "x" * 2000 + ": 'quote\""
    s = make_stub(run_id=1, incident_id=2, agent_id="sa_x", purpose="why: it \"broke\"\nline2",
                  status=status, error=nasty, tools_used=["logs_query"])
    p = validate_findings(s)
    assert p.status == status and p.strength == "inconclusive" and p.citations == []
    assert "\n" not in one_line(nasty) and len(one_line(nasty)) <= 500


def test_one_line_truncates():
    assert len(one_line("a\nb " * 400)) == 500
    assert one_line("a\n  b") == "a b"


def test_storage_uri():
    assert storage_uri(4, 1, "sa_9") == "db://findings/4/1/sa_9"


# ---------------- roles ----------------

CAPS = {s.capability for s in FIXTURE_TOOLS if not s.mutates} | {"history"}   # `history` comes from the incident-memory tool
SIX = {"error_signal", "recent_change", "runtime_state", "runbook_lookup", "ticket_history", "general"}


def test_six_roles_load_and_tags_match_tool_tags():
    reg = default_registry()
    assert reg.names() == SIX
    for name in SIX:
        r = reg.get(name)
        assert r.tools and set(r.tools) <= CAPS, name
        assert r.max_turns > 0 and r.max_seconds > 0
        body = r.body.lower()
        assert "you must not" in body and "citation" in body and "strong" in body and "inconclusive" in body
        assert "follow-up" in body
    assert "merged is not deployed" in reg.get("recent_change").body.lower()
    assert reg.get("nope") is None


def test_available_roles_filter_by_tags_and_general_always_offered():
    reg = default_registry()
    only_logs = {r.name for r in reg.list_available_roles({"logs"})}
    assert only_logs == {"general"}
    assert {r.name for r in reg.list_available_roles({"logs", "metrics", "tickets", "history"})} == {
        "error_signal", "ticket_history", "general"}
    assert {r.name for r in reg.list_available_roles(CAPS)} == SIX
    assert reg.list_available_roles(set()) == []
    prios = [r.rca_priority for r in reg.list_available_roles(CAPS)]
    assert prios == sorted(prios)


GOOD_ROLE = "---\nname: {name}\ndescription: d\ntools: [logs]\nmax_turns: 5\nmax_seconds: 30\nrca_priority: 1\n---\nBody"


@pytest.mark.parametrize("text", [
    "no frontmatter",
    "---\nname: x\n---\nbody",
    GOOD_ROLE.format(name="x").replace("tools: [logs]", "tools: logs"),
    GOOD_ROLE.format(name="x").replace("max_turns: 5", "max_turns: many"),
    GOOD_ROLE.format(name="x").replace("max_seconds: 30", "max_seconds: 0"),
    GOOD_ROLE.format(name="x").replace("rca_priority: 1", "rca_priority: high"),
    GOOD_ROLE.format(name="x").replace("name: x", "name: [a"),
    "---\n- a\n---\nb",
])
def test_bad_role_files_are_rejected(text):
    with pytest.raises(ValueError):
        parse_role(text)


def test_bad_files_skipped_with_warning_never_taking_registry_down(tmp_path, caplog):
    (tmp_path / "ok.md").write_text(GOOD_ROLE.format(name="ok"), encoding="utf-8")
    (tmp_path / "broken.md").write_text("---\nname: broken\n---\nx", encoding="utf-8")
    (tmp_path / "garbage.md").write_bytes(b"\xff\xfe\x00 not utf8")
    (tmp_path / "dup.md").write_text(GOOD_ROLE.format(name="ok"), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="nightwatch.roles"):
        reg = FileRoleRegistry.from_dir(tmp_path)
    assert reg.names() == {"ok"}
    assert "skipping role file broken.md" in caplog.text
    assert FileRoleRegistry.from_dir(tmp_path / "missing").names() == set()


def test_role_limits_are_clamped():
    r = parse_role(GOOD_ROLE.format(name="big").replace("max_turns: 5", "max_turns: 99999")
                   .replace("max_seconds: 30", "max_seconds: 999999"))
    assert (r.max_turns, r.max_seconds) == (100, 3600)
