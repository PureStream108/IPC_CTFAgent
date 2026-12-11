from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

CATEGORIES: tuple[str, ...] = (
    "pwn", "reverse", "crypto", "web", "misc", "ai", "osint", "pentest", "web+pwn",
)

ApiFormat = Literal["openai", "anthropic", "deepseek", "pi", "mock"]
ApiSurface = Literal["auto", "chat_completions", "responses"]
ReasoningEffort = Literal["auto", "none", "minimal", "low", "medium", "high", "xhigh", "max"]
SelectedReasoningEffort = Literal["low", "medium", "high", "xhigh", "max"]

MEMBER_NAMES: tuple[str, ...] = (
    "amber", "agate", "topaz", "sugilite", "aventurine",
    "pearl", "sapphire", "jade", "obsidian", "opal",
)
MEMBER_NAME_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")

CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


class LLMConfig(BaseModel):
    """Per-agent LLM endpoint config (Diamond or a Member)."""

    model_config = ConfigDict(extra="forbid")

    api_format: ApiFormat = "openai"
    api_key: str = ""
    api_keys: list[str] = Field(default_factory=list)
    base_url: str = ""
    model: str = ""
    api_surface: ApiSurface = "auto"
    reasoning_effort: ReasoningEffort = "high"

    def key_pool(self) -> list[str]:
        """Ordered unique keys: the primary key first, then failover keys."""
        pool: list[str] = []
        for candidate in [self.api_key, *self.api_keys]:
            key = candidate.strip()
            if key and key not in pool:
                pool.append(key)
        return pool

    @property
    def configured(self) -> bool:
        """A mock agent needs no creds; everyone else needs key + base_url."""
        if self.api_format == "mock":
            return True
        return bool(self.key_pool()) and bool(self.base_url.strip())


class MemberConfig(LLMConfig):
    name: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        name = value.strip().lower()
        if name and not MEMBER_NAME_PATTERN.fullmatch(name):
            raise ValueError(
                "member name must start with a letter and contain only lowercase letters, "
                "numbers, underscores, or hyphens (max 32 characters)"
            )
        return name


class LimitsConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total_cpu: int = 4
    max_concurrent_tasks: int = Field(default=10, gt=0, le=10)
    network: bool = True
    mem_limit: str = Field(default="2g", pattern=r"^[0-9]+(\.[0-9]+)?[bkmgBKMG]?$")
    pids_limit: int = Field(default=512, ge=16, le=65536)


class RuntimeConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    eval_interval_steps: int = Field(default=20, gt=0)
    interval: int = Field(default=2, gt=0)
    intent_timeout: int = Field(default=30, ge=5)
    reason_timeout: int = Field(default=30, ge=5)
    max_members_per_report: int = Field(default=3, gt=0)
    sandbox_backend: Literal["local", "docker"] = "docker"
    sandbox_backend_forced: bool = False
    max_member_steps: int = Field(default=60, gt=0)
    max_member_actions_per_task: int = Field(default=20, gt=0)
    max_output_tokens: int = Field(default=32768, gt=0)
    context_token_limit: int = Field(default=0, ge=0)
    compaction_trigger_ratio: float = Field(default=0.75, gt=0.0, le=0.95)
    max_compactions: int = Field(default=0, ge=0)
    # A retried turn can compact more than once; past this many attempts the
    # runtime keeps the projection but stops appending events, so a rebuild
    # loop cannot grow the transcript without bound.
    max_compactions_per_turn: int = Field(default=3, ge=1, le=20)
    rotate_after_compactions_without_progress: int = Field(default=2, ge=0)
    keep_recent_messages: int = Field(default=8, ge=2, le=64)
    max_turns: int = Field(default=0, ge=0)
    provider_read_timeout: int = Field(default=300, ge=30)
    provider_turn_timeout: int = Field(default=900, ge=30, le=7200)
    provider_progress_timeout: int = Field(default=300, ge=10, le=3600)
    tool_output_bytes: int = Field(default=16384, ge=1024, le=65536)
    context_bytes: int = Field(default=1_000_000, ge=16384, le=16_000_000)
    compaction_timeout: int = Field(default=30, ge=1, le=120)
    compaction_max_output_tokens: int = Field(default=2048, ge=256, le=8192)
    diamond_pentest_mode: bool = Field(default=False)
    diamond_actions_per_tick: int = Field(default=2, ge=1, le=8)
    ladder_help_minutes: int = Field(default=10, ge=1, le=600)
    ladder_upgrade_minutes: int = Field(default=25, ge=1, le=600)
    ladder_park_minutes: int = Field(default=40, ge=1, le=1440)
    # Scheduling fairness. aging_fix switches the queue from the positional
    # (parked_rank first) ordering to the cooling -> starvation -> value one.
    scheduler_aging_fix_enabled: bool = Field(default=True)
    scheduler_aging_per_hour: float = Field(default=0.25, ge=0.0, le=5.0)
    scheduler_aging_max_multiplier: float = Field(default=3.0, ge=1.0, le=20.0)
    scheduler_starvation_minutes: int = Field(default=120, ge=0, le=1440)
    # Give up on a stop the platform keeps rejecting (409 already finished) after
    # this many attempts instead of retrying it forever.
    stop_retry_limit: int = Field(default=3, ge=1, le=20)
    # Every challenge deserves at least this many attempts before the queue
    # gives up on it; parked work below the quota outranks fresh work.
    attempt_quota_per_challenge: int = Field(default=2, ge=0, le=10)
    # Local deadline guard. 0 disables it: the authority is the platform task
    # window or the competition end, never a local constant that stops early.
    run_deadline_guard_minutes: int = Field(default=0, ge=0, le=10080)
    state_write_ratio: float = Field(default=0.85, gt=0.0, le=0.99)
    # Park lifecycle (plan IV). A parked project is terminal in
    # projects.status until the scheduler explicitly re-dispatches it; the
    # reaper reclaims a running project whose seats have been gone this long.
    # The floor is 5 minutes: one turn p90 is 58s and the longest observed
    # turn is 461s, so a lower threshold would reap live work.
    reap_idle_minutes: int = Field(default=15, ge=5, le=1440)
    park_settle_seconds: int = Field(default=30, ge=5, le=600)
    park_join_timeout_seconds: int = Field(default=30, ge=1, le=300)
    # Drain-then-finish (plan V): after the run gate closes, stop every owned
    # instance concurrently and write run.drain_summary before run.finished.
    run_drain_budget_seconds: int = Field(default=300, ge=0, le=1800)
    run_drain_concurrency: int = Field(default=10, ge=1, le=32)
    # Dispatch-time fact injection (plan VI). Facts are pushed to a member
    # and never queried: the first dispatch carries a snapshot capped in
    # characters and items, and every later turn a small [facts] delta.
    facts_inject_budget_chars: int = Field(default=2000, ge=200, le=20000)
    facts_inject_max_items: int = Field(default=12, ge=1, le=64)
    facts_inject_item_chars: int = Field(default=120, ge=20, le=2000)
    facts_delta_max_chars: int = Field(default=300, ge=80, le=4000)
    graph_idle_empty_plans: int = Field(default=6, ge=0, le=50)
    graph_idle_job_progress_seconds: int = Field(default=300, ge=0, le=3600)
    plan_ledger_max_items: int = Field(default=8, ge=1, le=8)
    plan_ledger_budget_chars: int = Field(default=800, ge=80, le=8000)
    plan_bind_refresh_misses: int = Field(default=3, ge=1, le=20)
    memory_inject_mode: Literal["off", "scheduler"] = "scheduler"
    memory_recall_style: Literal["tactic", "method"] = "method"
    collaboration_context_budget_chars: int = Field(default=4000, ge=2048, le=32000)
    memory_recall_limit: int = Field(default=3, ge=1, le=8)
    memory_recall_item_chars: int = Field(default=120, ge=20, le=400)

    @model_validator(mode="after")
    def _check_ladder_order(self) -> RuntimeConfig:
        ladder = (self.ladder_help_minutes, self.ladder_upgrade_minutes, self.ladder_park_minutes)
        if not ladder[0] < ladder[1] < ladder[2]:
            raise ValueError(
                "ladder thresholds must increase: help < upgrade < park "
                f"(got {ladder[0]} / {ladder[1]} / {ladder[2]})"
            )
        if self.state_write_ratio <= self.compaction_trigger_ratio:
            raise ValueError(
                "state_write_ratio must be above compaction_trigger_ratio so STATE is "
                "written after the automatic compaction, not before it"
            )
        if self.facts_inject_item_chars >= self.facts_inject_budget_chars:
            raise ValueError(
                "facts_inject_item_chars must stay below facts_inject_budget_chars: "
                f"got {self.facts_inject_item_chars} / {self.facts_inject_budget_chars}"
            )
        if self.facts_delta_max_chars <= len("[facts] "):
            raise ValueError(
                "facts_delta_max_chars must leave room for the '[facts] ' prefix"
            )
        return self


class WatchConfig(BaseModel):
    """Automatic platform polling for newly released challenges.

    A CompetitionRun re-syncs its platform on ``sync_seconds`` and imports every
    challenge it discovers, so this only has to bridge the window before the
    first takeable challenge exists.  Disabled by default: watching a platform
    is a per-deployment decision, not a property of the solver.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    interval_seconds: int = Field(default=60, ge=10, le=3600)
    sync_seconds: int = Field(default=120, ge=5, le=3600)
    workflows: list[str] = Field(default_factory=list)


class AppConfig(BaseModel):

    model_config = ConfigDict(extra="forbid")

    log_enabled: bool = True
    wp_enabled: bool = True
    diamond: LLMConfig = Field(default_factory=LLMConfig)
    member: LLMConfig | None = None
    member_backup: LLMConfig | None = None
    member_config_conflict: bool = False
    members: list[MemberConfig] = Field(default_factory=list)
    runtime: RuntimeConfig = Field(default_factory=RuntimeConfig)
    limits: LimitsConfig = Field(default_factory=LimitsConfig)
    watch: WatchConfig = Field(default_factory=WatchConfig)

    @field_validator("members")
    @classmethod
    def _name_members(cls, members: list[MemberConfig]) -> list[MemberConfig]:
        for idx, m in enumerate(members):
            if not m.name:
                m.name = MEMBER_NAMES[idx] if idx < len(MEMBER_NAMES) else f"member{idx}"
        names = [m.name for m in members]
        if len(set(names)) != len(names):
            raise ValueError("member names must be unique")
        return members

    def _inherit_member_backup(self) -> None:
        """A partial backup slot reuses the primary Member model/surface/effort."""
        if self.member is None or self.member_backup is None:
            return
        backup = self.member_backup
        if not backup.model:
            backup.model = self.member.model
        if backup.api_surface == "auto":
            backup.api_surface = self.member.api_surface
        if backup.reasoning_effort == "auto":
            backup.reasoning_effort = self.member.reasoning_effort

    def _rebuild_members(self) -> None:
        """Fill the ten fixed seats, splitting them 5/5 when a backup is set."""
        if self.member is None:
            return
        self._inherit_member_backup()
        self.member_config_conflict = False
        backup = self.member_backup
        members: list[MemberConfig] = []
        for idx, name in enumerate(MEMBER_NAMES):
            source = self.member if idx % 2 == 0 or backup is None else backup
            members.append(MemberConfig(name=name, **source.model_dump()))
        self.members = members

    @model_validator(mode="after")
    def _check_unique(self) -> AppConfig:
        if self.member is None:
            blank = LLMConfig().model_dump()
            candidates = [m.model_dump(exclude={"name"}) for m in self.members
                          if m.model_dump(exclude={"name"}) != blank]
            if candidates and any(item != candidates[0] for item in candidates[1:]):
                self.member_config_conflict = True
            elif not self.member_config_conflict:
                self.member = LLMConfig.model_validate(candidates[0] if candidates else {})
        if self.member is not None:
            self._rebuild_members()
        return self

    def startup_errors(self) -> list[str]:
        """Return human-readable reasons the system cannot start (empty if OK)."""
        errors: list[str] = []
        if self.member_config_conflict:
            errors.append("Member configurations differ. Select one shared Member configuration in Config.")
        for label, llm in (
            ("Diamond", self.diamond),
            ("Member", self.member),
            ("Member backup", self.member_backup),
        ):
            if llm and llm.configured and llm.api_format != "mock" and llm.reasoning_effort in {"auto", "none", "minimal"}:
                errors.append(f"{label}: select low, medium, high, xhigh or max for the migrated reasoning setting.")
        if not self.diamond.configured:
            errors.append("Diamond requires api_key and base_url (or api_format: mock).")
        if self.member_backup is not None and not self.member_backup.configured:
            errors.append("Member backup requires api_key and base_url (or api_format: mock).")
        if not self.members:
            errors.append("At least one Member must be configured.")
        elif not any(m.configured for m in self.members):
            errors.append("At least one Member must have api_key and base_url to start.")
        return errors

    def startup_warnings(self) -> list[str]:
        """Non-blocking notices about how the runtime adjusted the configuration."""
        warnings: list[str] = []
        if self.runtime.sandbox_backend_forced:
            warnings.append(
                "Sandbox backend 'local' runs solver commands on the host filesystem and was "
                "upgraded to 'docker'. Set IPC_ALLOW_LOCAL_SANDBOX=1 only for offline development."
            )
        backup = self.member_backup
        if backup is not None and self.member is not None and backup.api_key == self.member.api_key:
            warnings.append("backup key equals primary (no spread)")
        return warnings

    def available_members(self) -> list[MemberConfig]:
        """Members that have credentials — the upper bound on parallelism."""
        return [] if self.member_config_conflict else [m for m in self.members if m.configured]

    def member_key_slots(self) -> dict[str, str]:
        """Which key every fixed Member seat uses: even -> primary, odd -> backup."""

        split = self.member is not None and self.member_backup is not None
        return {
            member.name: "backup" if split and index % 2 else "primary"
            for index, member in enumerate(self.members)
        }


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def _apply_models_defaults(cfg: AppConfig, models: dict[str, Any]) -> None:
    """Fill empty model fields from models.yaml defaults keyed by api_format."""
    defaults = models.get("defaults", {}) if isinstance(models, dict) else {}
    if cfg.diamond.model == "":
        cfg.diamond.model = defaults.get(cfg.diamond.api_format, "")
    for m in cfg.members:
        if m.model == "":
            m.model = defaults.get(m.api_format, "")
    if cfg.member is not None and cfg.member.model == "":
        cfg.member.model = defaults.get(cfg.member.api_format, "")
    if cfg.member_backup is not None and cfg.member_backup.model == "":
        cfg.member_backup.model = (
            cfg.member.model
            if cfg.member is not None and cfg.member.model
            else defaults.get(cfg.member_backup.api_format, "")
        )
    cfg._rebuild_members()


_LEGACY_LIMIT_KEYS = ("total_memory_gb", "total_disk_gb", "per_agent_memory_gb")
_LEGACY_RUNTIME_KEYS = (
    "browser_event_limit",
    "browser_console_limit",
    "browser_error_limit",
    "browser_response_preview_bytes",
    "browser_allowed_origins",
    "browser_artifact_max_bytes",
    "zap_enabled",
)

LOCAL_SANDBOX_ENV = "IPC_ALLOW_LOCAL_SANDBOX"


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def _enforce_container_sandbox(cfg: AppConfig) -> None:
    """Refuse the host-backed sandbox unless it was explicitly opted into.

    ``local`` executes member commands as subprocesses in the application's own
    filesystem namespace. A solver can then read host paths outside the task
    workspace (observed: reading an exported writeup PDF from the host artifact
    tree) and invoke host interpreters instead of the ones installed in the task
    image. Containment is the default; the opt-in stays for offline unit tests.
    """
    if cfg.runtime.sandbox_backend != "local":
        cfg.runtime.sandbox_backend_forced = False
        return
    if _env_flag(LOCAL_SANDBOX_ENV):
        cfg.runtime.sandbox_backend_forced = False
        return
    cfg.runtime.sandbox_backend = "docker"
    cfg.runtime.sandbox_backend_forced = True


def _strip_legacy_limits(limits: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in limits.items() if k not in _LEGACY_LIMIT_KEYS}


def _strip_legacy_runtime(runtime: dict[str, Any]) -> dict[str, Any]:
    """Drop settings retired with the browser MCP.

    Older deployments still have these keys in config.yaml. RuntimeConfig
    forbids extras, so silently dropping them keeps upgrades from failing at
    startup while ensuring they are not saved back by the next write.
    """
    return {k: v for k, v in runtime.items() if k not in _LEGACY_RUNTIME_KEYS}


def load_config(config_dir: Path | None = None) -> AppConfig:
    """Load and merge config.yaml + models.yaml + limits.yaml."""
    base = config_dir or CONFIG_DIR
    raw = _load_yaml(base / "config.yaml")
    limits = _load_yaml(base / "limits.yaml")
    models = _load_yaml(base / "models.yaml")

    if limits:
        raw.setdefault("limits", limits.get("limits", limits))

    if isinstance(raw.get("limits"), dict):
        raw["limits"] = _strip_legacy_limits(raw["limits"])
    if isinstance(raw.get("runtime"), dict):
        raw["runtime"] = _strip_legacy_runtime(raw["runtime"])

    cfg = AppConfig.model_validate(raw)
    _apply_models_defaults(cfg, models)
    _enforce_container_sandbox(cfg)

    env_log = os.environ.get("IPC_LOG_ENABLED")
    if env_log is not None:
        cfg.log_enabled = env_log.strip().lower() in ("1", "true", "yes", "on")
    env_wp = os.environ.get("IPC_WP_ENABLED")
    if env_wp is not None:
        cfg.wp_enabled = env_wp.strip().lower() in ("1", "true", "yes", "on")
    return cfg


def save_config(cfg: AppConfig, config_dir: Path | None = None) -> None:
    base = config_dir or CONFIG_DIR
    base.mkdir(parents=True, exist_ok=True)
    data = {
        "log_enabled": cfg.log_enabled,
        "wp_enabled": cfg.wp_enabled,
        "diamond": cfg.diamond.model_dump(),
        "member": cfg.member.model_dump() if cfg.member is not None else None,
        "member_backup": cfg.member_backup.model_dump() if cfg.member_backup is not None else None,
        "member_config_conflict": cfg.member_config_conflict,
        "members": [m.model_dump() for m in cfg.members] if cfg.member_config_conflict else [],
        "runtime": cfg.runtime.model_dump(exclude={"sandbox_backend_forced"}),
        "limits": cfg.limits.model_dump(),
    }
    content = yaml.safe_dump(data, allow_unicode=True, sort_keys=False, default_flow_style=False)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=base,
            prefix=".config-", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, base / "config.yaml")
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
