"""Tests for src.llm.sdk_tracing and its wiring into AgentSdkClient.from_config."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from src.llm import AgentSdkClient
from src.llm.sdk_tracing import build_tracing_env, enable_sdk_tracing, record_sdk_span_cost

# ------------------------------------------------------------- build_tracing_env


def test_tracing_env_empty_when_no_tracking_url() -> None:
    assert build_tracing_env({}) == {}
    assert build_tracing_env({"mlflow": {"tracking_url": ""}}) == {}
    assert build_tracing_env({"mlflow": {"experiment_name": "x"}}) == {}


def test_tracing_env_enabled_when_url_set() -> None:
    env = build_tracing_env(
        {"mlflow": {"tracking_url": "https://mlflow.example/", "experiment_name": "exp1"}}
    )
    assert env["MLFLOW_CLAUDE_TRACING_ENABLED"] == "true"
    assert env["MLFLOW_TRACKING_URI"] == "https://mlflow.example/"
    assert env["MLFLOW_EXPERIMENT_NAME"] == "exp1"
    # no creds unless configured
    assert "MLFLOW_TRACKING_USERNAME" not in env


def test_tracing_env_defaults_experiment() -> None:
    env = build_tracing_env({"mlflow": {"tracking_url": "https://m"}})
    assert env["MLFLOW_EXPERIMENT_NAME"] == "parsec-agent-metrics"


def test_tracing_env_includes_basic_auth() -> None:
    env = build_tracing_env(
        {
            "mlflow": {
                "tracking_url": "https://m",
                "tracking_username": "u",
                "tracking_password": "p",
            }
        }
    )
    assert env["MLFLOW_TRACKING_USERNAME"] == "u"
    assert env["MLFLOW_TRACKING_PASSWORD"] == "p"


def test_tracing_env_strips_whitespace_url() -> None:
    assert build_tracing_env({"mlflow": {"tracking_url": "   "}}) == {}


# ----------------------------------------------------- wiring into from_config


def test_from_config_merges_tracing_env() -> None:
    client = AgentSdkClient.from_config(
        {
            "anthropic": {"model": "claude-sonnet-4-5"},
            "mlflow": {"tracking_url": "https://m", "experiment_name": "exp2"},
        }
    )
    assert client._cfg.extra_env["MLFLOW_CLAUDE_TRACING_ENABLED"] == "true"
    assert client._cfg.extra_env["MLFLOW_EXPERIMENT_NAME"] == "exp2"


def test_explicit_sdk_env_overrides_tracing() -> None:
    client = AgentSdkClient.from_config(
        {
            "anthropic": {"model": "claude-sonnet-4-5"},
            "mlflow": {"tracking_url": "https://m"},
            "agent": {"sdk": {"env": {"MLFLOW_EXPERIMENT_NAME": "override"}}},
        }
    )
    assert client._cfg.extra_env["MLFLOW_EXPERIMENT_NAME"] == "override"
    # tracing flag still present (explicit env only overrode the one key)
    assert client._cfg.extra_env["MLFLOW_CLAUDE_TRACING_ENABLED"] == "true"


def test_no_tracing_env_when_mlflow_disabled() -> None:
    client = AgentSdkClient.from_config({"anthropic": {"model": "m"}})
    assert "MLFLOW_CLAUDE_TRACING_ENABLED" not in client._cfg.extra_env


@pytest.mark.parametrize(
    ("runtime", "orchestrator", "calls"),
    [("legacy", True, 0), ("sdk", False, 0), ("sdk", True, 1)],
)
def test_autologging_is_only_enabled_for_full_sdk_runtime(runtime, orchestrator, calls):
    config = {"agent": {"runtime": runtime, "sdk": {"orchestrator": orchestrator}}}
    with patch("mlflow.anthropic.autolog") as autolog:
        enable_sdk_tracing(config)
        assert autolog.call_count == calls


@pytest.mark.parametrize(
    ("total", "breakdown", "expected"),
    [
        (0.04, {"model-a": {"costUSD": 0.04}}, ("model-a", 0.04)),
        (0.04, None, ("unattributed", 0.04)),
        (0.04, {"model-a": {"costUSD": 0.03}}, ("unattributed", 0.04)),
        (0.0, None, ("unattributed", 0.0)),
        (None, None, None),
    ],
)
def test_sdk_cost_uses_reported_amount(total, breakdown, expected):
    span = Mock()
    result = SimpleNamespace(total_cost_usd=total, model_usage=breakdown)
    record_sdk_span_cost(span, "vertex_ai", result)
    if expected is None:
        span.set_attributes.assert_not_called()
    else:
        model, cost = expected
        span.set_attributes.assert_called_once_with(
            {
                "mlflow.llm.model": model,
                "mlflow.llm.provider": "vertex_ai",
                "mlflow.llm.cost": {"total_cost": cost},
            }
        )
