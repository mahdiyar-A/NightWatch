"""Validated, clamped runtime configuration.

Every limit is read from the environment, clamped to a sane range, and falls back to
its default (with a warning) when the value is missing or malformed. A typo must never
turn a cap into "unbounded", so there is deliberately no way to express "no limit".
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass

log = logging.getLogger("nightwatch.config")


def env_int(name: str, default: int, lo: int, hi: int) -> int:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        log.warning("config %s=%r is not an integer; using default %s", name, raw, default)
        return default
    clamped = max(lo, min(hi, value))
    if clamped != value:
        log.warning("config %s=%s outside [%s, %s]; clamped to %s", name, value, lo, hi, clamped)
    return clamped


def env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        log.warning("config %s=%r is not a number; using default %s", name, raw, default)
        return default
    return max(lo, min(hi, value))


def env_str(name: str, default: str) -> str:
    raw = (os.getenv(name) or "").strip()
    return raw or default


def load_dotenv(path: str = ".env") -> None:
    """Minimal .env reader (KEY=VALUE, # comments). Real environment variables always win; secrets stay in the
    git-ignored file and are never logged."""
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.split(" #")[0].strip().strip('"').strip("'"))
    except FileNotFoundError:
        pass


def serverless() -> bool:
    """NIGHTWATCH_SERVERLESS=1: no background loops; work runs inside requests and /api/tick (cron)."""
    return os.getenv("NIGHTWATCH_SERVERLESS") == "1"


def request_budget_s() -> float:
    """How long one serverless invocation may keep waiting for the runs it started (below the platform limit)."""
    return env_float("NIGHTWATCH_REQUEST_BUDGET_S", 240.0, 1.0, 900.0)


@dataclass(frozen=True)
class Settings:
    # --- admission (P1) ---
    max_per_window: int = 5
    window_seconds: int = 300
    max_per_hour: int = 30
    max_concurrent: int = 6
    drain_interval_s: int = 15
    max_dispatches_per_pass: int = 10
    max_failed_per_pass: int = 25
    max_start_attempts: int = 3
    redispatch_guard_s: int = 120
    stale_dispatch_s: int = 1800          # dispatched, never picked up -> stale sweep owns it
    stale_running_s: int = 10800          # running longer than this is failed by the sweep

    # --- triage / dispatch (P3) ---
    max_subagents_per_wave: int = 6
    generalist_cap: int = 3

    # --- investigators (P4) ---
    role_max_seconds_default: int = 600
    role_max_turns_default: int = 26
    findings_corrections: int = 2

    # --- run lifecycle / liveness (P8) ---
    run_timeout_s: int = 3600
    cleanup_grace_s: int = 60
    heartbeat_s: int = 30
    stall_idle_s: int = 300
    bound_grace_s: int = 120
    cancel_grace_s: int = 60
    sweep_dead_after_s: int = 180
    sweep_interval_s: int = 30
    max_continuations: int = 3
    continue_report_cap: int = 8000

    # --- gateway (P7) ---
    tool_cache_ttl_s: int = 600
    output_pass_through: int = 40_000
    output_max_summary_input: int = 400_000

    # --- synthesis (P6) ---
    max_synthesis_waves: int = 2
    max_followups: int = 6
    findings_prompt_cap: int = 12_000

    # --- correlation (P2) ---
    corr_window_s: int = 300
    corr_threshold: float = 0.6
    corr_w_topology: float = 0.5
    corr_w_time: float = 0.3
    corr_w_similarity: float = 0.2
    corr_group_cap: int = 50
    corr_mode: str = "shadow"             # off | shadow | live
    recurrence_mode: str = "shadow"       # off | shadow | live

    # --- independent checks on the conclusion (analyzers, skeptic + timeline verifier) ---
    analyzer_mode: str = "live"           # off | shadow | live: code-detected signals cap confidence when ignored
    verify_mode: str = "shadow"           # off | shadow | live: verification may only LOWER confidence
    verify_max_seconds: int = 90

    # --- safety (P9) ---
    judge_timeout_s: int = 10
    org: str = "default"

    # --- models (ids live here, never in code paths) ---
    llm_provider: str = "fake"            # fake | anthropic | openai (any OpenAI-compatible endpoint)
    models_config: str = ""            # YAML fleet for the capability-aware router (see llm/models.example.yaml)
    llm_base_url: str = ""                # e.g. http://localhost:11434/v1 (Ollama), https://api.groq.com/openai/v1
    llm_api_key: str = ""                 # for openai-compatible endpoints (never logged)
    model_triage: str = "claude-sonnet-5-5"
    model_investigator: str = "claude-sonnet-5-5"
    model_synthesis: str = "claude-opus-5-5"
    model_cheap: str = "claude-haiku-5-5"

    database_url: str = ""
    fixtures_dir: str = "fixtures"

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        d = cls()
        mode = lambda n, dflt: (env_str(n, dflt).lower() if env_str(n, dflt).lower() in ("off", "shadow", "live") else dflt)  # noqa: E731
        return cls(
            max_per_window=env_int("MAX_PER_WINDOW", d.max_per_window, 1, 1000),
            window_seconds=env_int("WINDOW_SECONDS", d.window_seconds, 10, 3600),
            max_per_hour=env_int("MAX_PER_HOUR", d.max_per_hour, 1, 10_000),
            max_concurrent=env_int("MAX_CONCURRENT", d.max_concurrent, 1, 200),
            drain_interval_s=env_int("DRAIN_INTERVAL_S", d.drain_interval_s, 1, 600),
            max_dispatches_per_pass=env_int("MAX_DISPATCHES_PER_PASS", d.max_dispatches_per_pass, 1, 100),
            max_failed_per_pass=env_int("MAX_FAILED_PER_PASS", d.max_failed_per_pass, 1, 500),
            max_start_attempts=env_int("MAX_START_ATTEMPTS", d.max_start_attempts, 1, 10),
            redispatch_guard_s=env_int("REDISPATCH_GUARD_S", d.redispatch_guard_s, 1, 3600),
            stale_dispatch_s=env_int("STALE_DISPATCH_S", d.stale_dispatch_s, 60, 86_400),
            stale_running_s=env_int("STALE_RUNNING_S", d.stale_running_s, 600, 86_400),
            max_subagents_per_wave=env_int("MAX_SUBAGENTS_PER_WAVE", d.max_subagents_per_wave, 1, 12),
            generalist_cap=env_int("GENERALIST_CAP", d.generalist_cap, 1, 6),
            role_max_seconds_default=env_int("ROLE_MAX_SECONDS", d.role_max_seconds_default, 5, 3600),
            role_max_turns_default=env_int("ROLE_MAX_TURNS", d.role_max_turns_default, 2, 100),
            findings_corrections=env_int("FINDINGS_CORRECTIONS", d.findings_corrections, 0, 5),
            run_timeout_s=env_int("RUN_TIMEOUT_S", d.run_timeout_s, 120, 10_800),
            cleanup_grace_s=env_int("CLEANUP_GRACE_S", d.cleanup_grace_s, 1, 600),
            heartbeat_s=env_int("HEARTBEAT_S", d.heartbeat_s, 1, 300),
            stall_idle_s=env_int("STALL_IDLE_S", d.stall_idle_s, 5, 3600),
            bound_grace_s=env_int("BOUND_GRACE_S", d.bound_grace_s, 1, 1800),
            cancel_grace_s=env_int("CANCEL_GRACE_S", d.cancel_grace_s, 1, 600),
            sweep_dead_after_s=env_int("SWEEP_DEAD_AFTER_S", d.sweep_dead_after_s, 5, 3600),
            sweep_interval_s=env_int("SWEEP_INTERVAL_S", d.sweep_interval_s, 1, 600),
            max_continuations=env_int("MAX_CONTINUATIONS", d.max_continuations, 0, 10),
            continue_report_cap=env_int("CONTINUE_REPORT_CAP", d.continue_report_cap, 500, 50_000),
            tool_cache_ttl_s=env_int("TOOL_CACHE_TTL", d.tool_cache_ttl_s, 1, 86_400),
            output_pass_through=env_int("OUTPUT_PASS_THROUGH", d.output_pass_through, 1000, 400_000),
            output_max_summary_input=env_int("OUTPUT_MAX_SUMMARY_INPUT", d.output_max_summary_input, 10_000, 4_000_000),
            max_synthesis_waves=env_int("MAX_SYNTHESIS_WAVES", d.max_synthesis_waves, 1, 4),
            max_followups=env_int("MAX_FOLLOWUPS", d.max_followups, 1, 12),
            findings_prompt_cap=env_int("FINDINGS_PROMPT_CAP", d.findings_prompt_cap, 1000, 100_000),
            corr_window_s=env_int("CORR_WINDOW_S", d.corr_window_s, 10, 3600),
            corr_threshold=env_float("CORR_THRESHOLD", d.corr_threshold, 0.05, 1.0),
            corr_w_topology=env_float("CORR_W_TOPOLOGY", d.corr_w_topology, 0.0, 1.0),
            corr_w_time=env_float("CORR_W_TIME", d.corr_w_time, 0.0, 1.0),
            corr_w_similarity=env_float("CORR_W_SIMILARITY", d.corr_w_similarity, 0.0, 1.0),
            corr_group_cap=env_int("CORR_GROUP_CAP", d.corr_group_cap, 2, 500),
            corr_mode=mode("CORR_MODE", d.corr_mode),
            recurrence_mode=mode("RECURRENCE_MODE", d.recurrence_mode),
            analyzer_mode=mode("ANALYZER_MODE", d.analyzer_mode),
            verify_mode=mode("VERIFY_MODE", d.verify_mode),
            verify_max_seconds=env_int("VERIFY_MAX_SECONDS", d.verify_max_seconds, 10, 300),
            judge_timeout_s=env_int("JUDGE_TIMEOUT_S", d.judge_timeout_s, 5, 60),
            org=env_str("NIGHTWATCH_ORG", d.org),
            llm_provider=env_str("LLM_PROVIDER", d.llm_provider).lower(),
            models_config=env_str("MODELS_CONFIG", d.models_config),
            llm_base_url=env_str("LLM_BASE_URL", d.llm_base_url),
            llm_api_key=env_str("LLM_API_KEY", d.llm_api_key),
            model_triage=env_str("MODEL_TRIAGE", d.model_triage),
            model_investigator=env_str("MODEL_INVESTIGATOR", d.model_investigator),
            model_synthesis=env_str("MODEL_SYNTHESIS", d.model_synthesis),
            model_cheap=env_str("MODEL_CHEAP", d.model_cheap),
            database_url=env_str("DATABASE_URL", d.database_url),
            fixtures_dir=env_str("FIXTURES_DIR", d.fixtures_dir),
        )

    @property
    def scripted(self) -> bool:
        """True when no real model is configured: the scripted demo model runs (and is always labelled)."""
        return self.llm_provider == "fake" and not self.models_config

    def replace(self, **kw) -> "Settings":
        from dataclasses import replace
        return replace(self, **kw)


_settings: Settings | None = None


def get_settings() -> Settings:
    global _settings
    if _settings is None:
        _settings = Settings.from_env()
    return _settings


def set_settings(s: Settings | None) -> None:
    """Test hook: override (or reset with None) the process-wide settings."""
    global _settings
    _settings = s
