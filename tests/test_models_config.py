import textwrap

import pytest

from nightwatch.config import load_dotenv
from nightwatch.llm.router import Tier, load_router


def test_dotenv_does_not_override_real_env(tmp_path, monkeypatch):
    f = tmp_path / ".env"
    f.write_text("A_KEY=from_file\nB_KEY='quoted' # c\n#c\n")
    monkeypatch.setenv("A_KEY", "from_env")
    monkeypatch.delenv("B_KEY", raising=False)
    load_dotenv(str(f))
    import os
    assert os.environ["A_KEY"] == "from_env" and os.environ["B_KEY"] == "quoted"


def test_router_skips_models_without_keys(tmp_path, monkeypatch):
    f = tmp_path / "m.yaml"
    f.write_text(textwrap.dedent("""
        models:
          - {name: a, base_url: http://x/v1, model: m1, tier: light}
          - {name: b, base_url: http://y/v1, api_key_env: NW_TEST_KEY_B, model: m2, tier: standard}
    """))
    monkeypatch.delenv("NW_TEST_KEY_B", raising=False)
    r = load_router(str(f))
    assert [p.name for p in r.profiles] == ["a"] and r.profiles[0].tier == Tier.LIGHT
    monkeypatch.setenv("NW_TEST_KEY_B", "k")
    assert [p.name for p in load_router(str(f)).profiles] == ["a", "b"]
    f.write_text("models: []")
    with pytest.raises(ValueError):
        load_router(str(f))
