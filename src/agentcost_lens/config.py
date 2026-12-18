"""TOML configuration and safe defaults."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Mapping

from .models import LensValidationError


def default_home() -> Path:
    override = os.environ.get("AGENTCOST_LENS_HOME")
    if override:
        return Path(override).expanduser()
    return Path.home() / ".agentcost-lens"


def default_config_path() -> Path:
    override = os.environ.get("AGENTCOST_LENS_CONFIG")
    if override:
        return Path(override).expanduser()
    return default_home() / "config.toml"


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _number(
    section: Mapping[str, Any],
    key: str,
    default: float,
    *,
    minimum: float = 0,
    maximum: float | None = None,
) -> float:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LensValidationError(f"{key} must be a number")
    number = float(value)
    if number != number or number < minimum or (maximum is not None and number > maximum):
        bound = f"[{minimum}, {maximum}]" if maximum is not None else f">= {minimum}"
        raise LensValidationError(f"{key} must be {bound}")
    return number


def _integer(
    section: Mapping[str, Any], key: str, default: int, *, minimum: int = 0
) -> int:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise LensValidationError(f"{key} must be an integer >= {minimum}")
    return value


@dataclass(slots=True)
class GuardrailsConfig:
    max_queue_size: int = 4096
    max_pending: int = 2048
    max_storage_mb: float = 100.0
    max_total_overhead_latency_ms: float = 5000.0
    max_total_overhead_gpu_seconds: float = 120.0
    max_daily_enrichment_calls: int = 20
    max_daily_enrichment_tokens: int = 30_000
    retry_window_seconds: float = 600.0
    loop_window_seconds: float = 600.0
    loop_repeat_threshold: int = 3


@dataclass(slots=True)
class ProxyConfig:
    host: str = "127.0.0.1"
    port: int = 8787
    upstream: str = "https://api.openai.com"
    provider: str = "openai"
    timeout_seconds: float = 300.0
    connect_timeout_seconds: float = 15.0


@dataclass(slots=True)
class DashboardConfig:
    host: str = "127.0.0.1"
    port: int = 8788


@dataclass(slots=True)
class EnrichmentConfig:
    enabled: bool = False
    provider: str = "ollama"
    model: str = ""
    endpoint: str = "http://127.0.0.1:11434"
    sample_rate: float = 0.1
    daily_limit: int = 20
    timeout_seconds: float = 15.0
    allow_remote_endpoint: bool = False
    max_output_chars: int = 4000
    auto_on_session_end: bool = False


@dataclass(slots=True)
class LensConfig:
    db_path: Path
    prices_path: Path | None = None
    currency: str = "USD"
    max_request_bytes: int = 16 * 1024 * 1024
    max_response_capture_bytes: int = 16 * 1024 * 1024
    max_stream_output_chars: int = 500_000
    guardrails: GuardrailsConfig = field(default_factory=GuardrailsConfig)
    proxy: ProxyConfig = field(default_factory=ProxyConfig)
    dashboard: DashboardConfig = field(default_factory=DashboardConfig)
    enrichment: EnrichmentConfig = field(default_factory=EnrichmentConfig)


def _resolve_config_path(raw_path: Any, base_dir: Path) -> Path | None:
    if raw_path is None or raw_path == "":
        return None
    path = Path(str(raw_path)).expanduser()
    if not path.is_absolute():
        path = base_dir / path
    return path


def load_config(
    config_path: str | Path | None = None,
    *,
    db_path: str | Path | None = None,
    prices_path: str | Path | None = None,
) -> LensConfig:
    """Load configuration from TOML, environment and explicit CLI overrides.

    Priority: CLI argument > ``AGENTCOST_LENS_DB``/explicit path > TOML > default.
    A missing *explicit* config file is an error, while the implicit user config
    is optional. Defaults never persist prompt content and keep enrichment off.
    """

    env_home = default_home()
    config_override = config_path is not None or bool(os.environ.get("AGENTCOST_LENS_CONFIG"))
    cfg_path = Path(config_path).expanduser() if config_path is not None else default_config_path()
    raw: dict[str, Any] = {}
    if cfg_path.exists():
        try:
            raw = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise LensValidationError(f"cannot read config {cfg_path}: {exc}") from exc
    elif config_override:
        raise LensValidationError(f"config file not found: {cfg_path}")
    base_dir = cfg_path.parent if cfg_path.exists() else env_home
    storage = _mapping(raw.get("storage"))
    guard_raw = _mapping(raw.get("guardrails"))
    proxy_raw = _mapping(raw.get("proxy"))
    dash_raw = _mapping(raw.get("dashboard"))
    enrich_raw = _mapping(raw.get("enrichment"))

    env_db = os.environ.get("AGENTCOST_LENS_DB")
    raw_db = db_path if db_path is not None else (env_db or storage.get("db_path"))
    if raw_db is None or raw_db == "":
        resolved_db = env_home / "lens.sqlite3"
    else:
        resolved_db = Path(str(raw_db)).expanduser()
        if not resolved_db.is_absolute() and db_path is None and not env_db:
            resolved_db = base_dir / resolved_db
        else:
            resolved_db = resolved_db.absolute()

    env_prices = os.environ.get("AGENTCOST_LENS_PRICES")
    raw_prices = prices_path if prices_path is not None else (env_prices or storage.get("prices_path"))
    if raw_prices is not None and raw_prices != "":
        resolved_prices = Path(str(raw_prices)).expanduser()
        if not resolved_prices.is_absolute() and prices_path is None and not env_prices:
            resolved_prices = base_dir / resolved_prices
        else:
            resolved_prices = resolved_prices.absolute()
    else:
        resolved_prices = None

    guardrails = GuardrailsConfig(
        max_queue_size=_integer(guard_raw, "max_queue_size", 4096, minimum=1),
        max_pending=_integer(guard_raw, "max_pending", 2048, minimum=1),
        max_storage_mb=_number(guard_raw, "max_storage_mb", 100.0, minimum=0.001),
        max_total_overhead_latency_ms=_number(
            guard_raw, "max_total_overhead_latency_ms", 5000.0, minimum=0.0
        ),
        max_total_overhead_gpu_seconds=_number(
            guard_raw, "max_total_overhead_gpu_seconds", 120.0, minimum=0.0
        ),
        max_daily_enrichment_calls=_integer(
            guard_raw, "max_daily_enrichment_calls", 20, minimum=0
        ),
        max_daily_enrichment_tokens=_integer(
            guard_raw, "max_daily_enrichment_tokens", 30_000, minimum=0
        ),
        retry_window_seconds=_number(guard_raw, "retry_window_seconds", 600.0, minimum=0),
        loop_window_seconds=_number(guard_raw, "loop_window_seconds", 600.0, minimum=0),
        loop_repeat_threshold=_integer(guard_raw, "loop_repeat_threshold", 3, minimum=2),
    )
    proxy = ProxyConfig(
        host=str(proxy_raw.get("host", "127.0.0.1")),
        port=_integer(proxy_raw, "port", 8787, minimum=0),
        upstream=str(proxy_raw.get("upstream", "https://api.openai.com")),
        provider=str(proxy_raw.get("provider", "openai")),
        timeout_seconds=_number(proxy_raw, "timeout_seconds", 300.0, minimum=0.1),
        connect_timeout_seconds=_number(
            proxy_raw, "connect_timeout_seconds", 15.0, minimum=0.1
        ),
    )
    dashboard = DashboardConfig(
        host=str(dash_raw.get("host", "127.0.0.1")),
        port=_integer(dash_raw, "port", 8788, minimum=0),
    )
    enrichment = EnrichmentConfig(
        enabled=bool(enrich_raw.get("enabled", False)),
        provider=str(enrich_raw.get("provider", "ollama")),
        model=str(enrich_raw.get("model", "")),
        endpoint=str(enrich_raw.get("endpoint", "http://127.0.0.1:11434")),
        sample_rate=_number(enrich_raw, "sample_rate", 0.1, minimum=0.0, maximum=1.0),
        daily_limit=_integer(enrich_raw, "daily_limit", 20, minimum=0),
        timeout_seconds=_number(enrich_raw, "timeout_seconds", 15.0, minimum=0.1),
        allow_remote_endpoint=bool(enrich_raw.get("allow_remote_endpoint", False)),
        max_output_chars=_integer(enrich_raw, "max_output_chars", 4000, minimum=100),
        auto_on_session_end=bool(enrich_raw.get("auto_on_session_end", False)),
    )
    return LensConfig(
        db_path=resolved_db,
        prices_path=resolved_prices,
        currency=str(storage.get("currency", "USD"))[:12],
        max_request_bytes=_integer(raw, "max_request_bytes", 16 * 1024 * 1024, minimum=1024),
        max_response_capture_bytes=_integer(
            raw, "max_response_capture_bytes", 16 * 1024 * 1024, minimum=1024
        ),
        max_stream_output_chars=_integer(
            raw, "max_stream_output_chars", 500_000, minimum=1000
        ),
        guardrails=guardrails,
        proxy=proxy,
        dashboard=dashboard,
        enrichment=enrichment,
    )


def with_overrides(config: LensConfig, **changes: Any) -> LensConfig:
    return replace(config, **changes)
