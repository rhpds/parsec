"""Prove the SDK startup hookup persists real MLflow traces without a model call."""

from __future__ import annotations

import asyncio
import json

import anthropic
import mlflow
import pytest
from claude_agent_sdk import ClaudeAgentOptions
from claude_agent_sdk._internal.transport import Transport
from dynaconf import Dynaconf
from mlflow.entities.trace_metrics import AggregationType, MetricAggregation, MetricViewType
from mlflow.tracing.config import get_config as get_tracing_config
from mlflow.tracking import fluent

from src.agent import orchestrator, sdk_orchestrator
from src.connections import mlflow_tracking
from src.llm.sdk_tracing import build_tracing_env

QUESTION = "Why did fixture costs increase?"
ANSWER = "The fixture account used two instances."
SESSION = "fixture-sdk-session"


def _message(kind, **block):
    return {"type": kind, "message": {"model": "fixture-model", "content": [block]}}


class WireTransport(Transport):
    """Answer SDK wire messages; keep its real constructor/parser/stream lifecycle."""

    def __init__(self, *_args, **_kwargs):
        self.queue = asyncio.Queue()

    async def connect(self):
        pass

    def is_ready(self):
        return True

    async def close(self):
        await self.queue.put(None)

    async def end_input(self):
        pass

    async def write(self, data):
        request = json.loads(data)
        if request["type"] == "control_request":
            response = dict(subtype="success", request_id=request["request_id"], response={})
            await self.queue.put({"type": "control_response", "response": response})
        elif request["type"] == "user":
            for response in [
                _message(
                    "assistant",
                    type="tool_use",
                    id="tool-1",
                    name="mcp__parsec__query_fixture",
                    input={"host": "fixture-host"},
                ),
                _message(
                    "user",
                    type="tool_result",
                    tool_use_id="tool-1",
                    content='{"instances":2}',
                    is_error=False,
                ),
                _message("assistant", type="text", text=ANSWER),
                {
                    "type": "result",
                    "session_id": SESSION,
                    "subtype": "success",
                    "duration_ms": 20,
                    "duration_api_ms": 10,
                    "is_error": False,
                    "num_turns": 1,
                    "result": ANSWER,
                    "usage": {"input_tokens": 100, "output_tokens": 20},
                    "total_cost_usd": 0.125,
                    "modelUsage": {
                        "fixture-sonnet": {"costUSD": 0.1},
                        "fixture-haiku": {"costUSD": 0.025},
                    },
                },
            ]:
                await self.queue.put(response)

    async def read_messages(self):
        while (message := await self.queue.get()) is not None:
            yield message


@pytest.fixture
def tracking_experiment(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for name in (
        "MLFLOW_EXPERIMENT_ID",
        "MLFLOW_EXPERIMENT_NAME",
        "MLFLOW_TRACE_DESTINATION",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DO_NOT_TRACK", "true")
    monkeypatch.setenv("MLFLOW_MODEL_CATALOG_URI", "")
    monkeypatch.setenv("MLFLOW_ENABLE_ASYNC_TRACE_LOGGING", "false")
    monkeypatch.setenv("MLFLOW_TRACE_SAMPLING_RATIO", "1.0")
    previous_uri, previous_experiment = mlflow.get_tracking_uri(), fluent._active_experiment_id
    previous_processors = get_tracing_config().span_processors
    uri = f"sqlite:///{tmp_path / 'tracking.db'}"
    config = {
        "mlflow": {"tracking_url": uri, "experiment_name": "sdk-tracing-regression"},
        "agent": {"runtime": "sdk", "sdk": {"orchestrator": True}},
    }
    monkeypatch.setattr(mlflow_tracking, "get_config", lambda: config)
    monkeypatch.setattr(mlflow_tracking, "_client", None)
    monkeypatch.setattr(mlflow_tracking, "_experiment_name", None)
    mlflow.set_tracking_uri(uri)
    experiment = mlflow.set_experiment(config["mlflow"]["experiment_name"])
    mlflow.tracing.reset()
    mlflow.tracing.enable()
    mlflow.anthropic.autolog(disable=True)

    try:
        yield experiment.experiment_id, config
    finally:
        mlflow.tracing.configure(span_processors=previous_processors)
        mlflow.anthropic.autolog(disable=True)
        mlflow.tracing.reset()
        mlflow.set_tracking_uri(previous_uri)
        fluent._active_experiment_id = previous_experiment


def _cost_by(experiment_id, dimension):
    store = mlflow.MlflowClient()._tracking_client.store
    points = store.query_trace_metrics(
        [experiment_id],
        MetricViewType.SPANS,
        "total_cost",
        [MetricAggregation(AggregationType.SUM)],
        dimensions=[dimension],
    )
    return {point.dimensions[dimension]: point.values["SUM"] for point in points}


async def test_startup_enables_missing_sdk_autolog_hook(tracking_experiment, monkeypatch):
    experiment_id, config = tracking_experiment
    monkeypatch.setattr(
        "claude_agent_sdk._internal.transport.subprocess_cli.SubprocessCLITransport", WireTransport
    )
    monkeypatch.setattr("src.config.get_config", lambda: config)
    monkeypatch.setattr(sdk_orchestrator, "_orchestrator_system", lambda _: "fixture")
    monkeypatch.setattr(
        sdk_orchestrator,
        "build_orchestrator_options",
        lambda *_a, **_kw: ClaudeAgentOptions(env=build_tracing_env(config)),
    )
    monkeypatch.setattr("src.agent.orchestrator._flush_collector", lambda _collector: None)

    async def turn():
        return [event async for event in sdk_orchestrator.run_agent_via_sdk(QUESTION)]

    def traces():
        mlflow.flush_trace_async_logging()
        return mlflow.search_traces(locations=[experiment_id], return_type="list")

    await turn()
    assert traces() == [], "environment flags alone do not install SDK instrumentation"
    mlflow_tracking.init_mlflow()
    await turn()
    stored = traces()
    assert len(stored) == 1, "startup must install the missing SDK autolog hookup"
    trace = stored[0]
    assert trace.info.state.name == "OK"
    assert trace.info.trace_metadata["mlflow.trace.session"] == SESSION
    root = next(span for span in trace.data.spans if span.parent_id is None)
    assert root.name == "claude_code_conversation"
    assert root.inputs["prompt"] == QUESTION
    assert root.outputs["response"] == ANSWER
    children = [span for span in trace.data.spans if span.parent_id == root.span_id]
    assert {span.span_type for span in children if not span.llm_cost} == {"LLM", "TOOL"}
    assert trace.info.cost["total_cost"] == 0.125
    assert _cost_by(experiment_id, "span_model_name") == {
        "fixture-sonnet": 0.1,
        "fixture-haiku": 0.025,
    }
    assert _cost_by(experiment_id, "span_model_provider") == {"anthropic": 0.125}
    tool = next(span for span in children if span.span_type == "TOOL")
    assert tool.inputs == {"host": "fixture-host"}
    assert json.loads(tool.outputs["result"]) == {"instances": 2}


async def test_alert_cost_is_counted_once_with_sdk_autolog_enabled(
    tracking_experiment, monkeypatch
):
    experiment_id, _ = tracking_experiment
    mlflow_tracking.init_mlflow()
    cfg = Dynaconf(anthropic={}, aws={}, gcp={})
    monkeypatch.setattr(orchestrator, "get_config", lambda: cfg)
    monkeypatch.setattr("src.agent.system_prompt.get_agent_prompt", lambda _: "fixture")
    monkeypatch.setattr("src.agent.tool_definitions.get_security_tools", lambda: [])
    model = "claude-sonnet-4-6"
    usage = {
        "input_tokens": 100,
        "cache_read_input_tokens": 50,
        "cache_creation_input_tokens": 20,
        "output_tokens": 10,
    }
    response = {
        "id": "msg-fixture",
        "type": "message",
        "role": "assistant",
        "model": model,
        "content": [{"type": "text", "text": ANSWER}],
        "stop_reason": "end_turn",
        "usage": usage,
    }
    with anthropic.Anthropic(api_key="fixture", base_url="https://api.anthropic.com") as client:
        monkeypatch.setattr(
            client, "request", lambda *_a, **_kw: anthropic.types.Message.model_validate(response)
        )
        monkeypatch.setattr(orchestrator, "build_client", lambda *_: client)
        await orchestrator.run_alert_investigation("daily_cost", "fixture", QUESTION)

    [trace] = mlflow.search_traces(locations=[experiment_id], return_type="list")
    assert trace.info.token_usage["input_tokens"] == 170
    assert trace.info.token_usage["total_tokens"] == 180
    [llm] = [span for span in trace.data.spans if span.span_type == "LLM"]
    assert llm.get_attribute("mlflow.chat.tokenUsage")["cache_read_input_tokens"] == 50
    total = trace.info.cost["total_cost"]
    assert total > 0
    assert _cost_by(experiment_id, "span_model_name") == {model: total}
    assert _cost_by(experiment_id, "span_model_provider") == {"anthropic": total}
