"""Configure MLflow's existing Claude SDK tracing integration.

Environment variables configure an installed CLI integration; they do not
install instrumentation. Successful MLflow initialization enables the built-in
ClaudeSDKClient autolog hook for full SDK orchestration.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from src.llm.config_section import section

if TYPE_CHECKING:
    from claude_agent_sdk import ResultMessage
    from mlflow.entities import LiveSpan

logger = logging.getLogger(__name__)

DEFAULT_EXPERIMENT = "parsec-agent-metrics"


def sdk_model_provider(env: dict[str, str], proxy_url: str | None) -> str:
    """Group charges by the route passed to the CLI, including environment overrides."""
    if env.get("CLAUDE_CODE_USE_VERTEX", "").lower() in {"1", "true"}:
        return "vertex_ai"
    if env.get("CLAUDE_CODE_USE_BEDROCK", "").lower() in {"1", "true"}:
        return "bedrock"
    base_url = env.get("ANTHROPIC_BASE_URL", "").rstrip("/")
    if not base_url or base_url == "https://api.anthropic.com":
        return "anthropic"
    return "litellm" if proxy_url and base_url == proxy_url.rstrip("/") else "anthropic-compatible"


@dataclass
class _SdkTurn:
    provider: str
    result: ResultMessage | None = None


_current_turn: ContextVar[_SdkTurn | None] = ContextVar("parsec_sdk_cost", default=None)


@contextmanager
def sdk_cost_context(provider: str) -> Iterator[_SdkTurn]:
    """Make the SDK result available while native autologging finishes this turn."""
    turn = _SdkTurn(provider)
    token = _current_turn.set(turn)
    try:
        yield turn
    finally:
        _current_turn.reset(token)


def _valid_cost(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and value >= 0


def record_sdk_span_cost(span: LiveSpan, provider: str, result: ResultMessage) -> None:
    """Use reported USD once. A session total alone cannot identify the billed models."""
    import mlflow

    total = result.total_cost_usd
    costs = {
        model: usage["costUSD"]
        for model, usage in (getattr(result, "model_usage", None) or {}).items()
        if isinstance(usage, dict) and _valid_cost(usage.get("costUSD"))
    }
    if (
        total is not None
        and _valid_cost(total)
        and not (costs and math.isclose(sum(costs.values()), total))
    ):
        costs = {"unattributed": total}
    for model, cost in costs.items():
        attrs: dict[str, Any] = {
            "mlflow.llm.model": model,
            "mlflow.llm.provider": provider,
            "mlflow.llm.cost": {"total_cost": cost},
        }
        if len(costs) == 1:
            span.set_attributes(attrs)
        else:
            # The SDK can use several models in one turn. Give each charge a
            # dimension in the same trace without recording the total a second time.
            mlflow.start_span_no_context(
                name="sdk.model_usage",
                parent_span=span,
                attributes=attrs,
                start_time_ns=span.start_time_ns,
            ).end(end_time_ns=span.start_time_ns)


def _record_native_sdk_cost(span: LiveSpan) -> None:
    turn = _current_turn.get()
    if (
        turn
        and turn.result is not None
        and span.name == "claude_code_conversation"
        and not span.parent_id
    ):
        record_sdk_span_cost(span, turn.provider, turn.result)


def enable_sdk_tracing(config: Any) -> None:
    """Hook the existing SDK client; keep legacy manual spans unchanged."""
    from src.llm import RUNTIME_SDK, get_runtime

    sdk_cfg = section(section(config, "agent"), "sdk")
    if get_runtime(config) == RUNTIME_SDK and sdk_cfg.get("orchestrator", False):
        import mlflow.anthropic
        from mlflow.tracing.config import get_config as get_tracing_config

        processors = get_tracing_config().span_processors
        if _record_native_sdk_cost not in processors:
            mlflow.tracing.configure(span_processors=[*processors, _record_native_sdk_cost])
        mlflow.anthropic.autolog()


def build_tracing_env(config: Any) -> dict[str, str]:
    """Derive the MLflow tracing env for the SDK subprocess from ``mlflow.*`` config.

    Returns an empty dict when ``mlflow.tracking_url`` is unset, so enabling the
    SDK runtime without MLflow configured exports nothing (matching the legacy
    collector's no-op semantics).

    Mirrors the reads in ``src.connections.mlflow_tracking.init_mlflow`` so the
    SDK subprocess and the app-side collector point at the same server /
    experiment / credentials.
    """
    mlflow_cfg = section(config, "mlflow")
    tracking_url = str(mlflow_cfg.get("tracking_url", "") or "").strip()
    if not tracking_url:
        return {}

    env: dict[str, str] = {
        "MLFLOW_CLAUDE_TRACING_ENABLED": "true",
        "MLFLOW_TRACKING_URI": tracking_url,
        "MLFLOW_EXPERIMENT_NAME": str(mlflow_cfg.get("experiment_name", "") or DEFAULT_EXPERIMENT),
    }
    # Basic-auth credentials, if the server requires them (same keys as the
    # collector; env-provided creds aren't re-derived here — the subprocess
    # inherits os.environ separately).
    username = mlflow_cfg.get("tracking_username")
    password = mlflow_cfg.get("tracking_password")
    if username:
        env["MLFLOW_TRACKING_USERNAME"] = str(username)
    if password:
        env["MLFLOW_TRACKING_PASSWORD"] = str(password)

    logger.debug(
        "SDK MLflow tracing enabled: uri=%s experiment=%s",
        tracking_url,
        env["MLFLOW_EXPERIMENT_NAME"],
    )
    return env
