"""Mini session headers belong to the attempt, not the reusable agent configuration."""

import json
from unittest.mock import Mock

import pytest

from envweaver import AgentOutput, MiniSweAgent
from envweaver.agents.adapters.mini_swe.runner import session_override
from envweaver.errors import ErrorType


@pytest.mark.parametrize("value", [
    "X-Session-Id", [1], [""], [" X-ID"], ["a:b"], ["x\r\ny"], ["中文"], ["X-ID", "x-id"],
])
def test_invalid_session_headers(value):
    with pytest.raises(ValueError, match="session_id_headers"):
        MiniSweAgent(session_id_headers=value)


@pytest.mark.parametrize("names", [None, [], ["X-Session-Id", "X.Route"]])
def test_command_uses_attempt_session_and_preserves_arguments(tmp_path, names):
    args = ["--config", "mini.yaml", "-c", "model.model_kwargs.timeout=3600"]
    template = MiniSweAgent(extra_args=args, session_id_headers=names)
    original = template.config
    for session in ("envweaver-agent-first", "envweaver-agent-retry"):
        agent = template.new()
        agent._python = "python"
        agent._remote = "/tmp/" + session
        agent._output = AgentOutput(tmp_path / session, agent.metadata)
        command = agent._command("task", [])
        assert json.loads(command[2]) == dict.fromkeys(names or [], session)
        assert command[-6:] == [*args, "--task", "task"]
        assert command == agent._command("task", [])
        assert agent.config == template.config == original


@pytest.mark.parametrize("key", ["headers", "extra_headers"])
def test_conflict_is_case_insensitive_and_does_not_disclose_the_value(key):
    config = {"model": {"model_kwargs": {key: {"x-SESSION-id": "private"}}}}
    with pytest.raises(ValueError, match="conflicts") as exc:
        session_override(config, {"X-Session-Id": "attempt"})
    assert "private" not in str(exc.value)


def test_headers_are_one_native_mapping_override():
    headers = {"X-Session-Id": "attempt", "X.Route": "attempt"}
    config = {"model": {"model_kwargs": {"extra_headers": {"Existing": "keep"}}}}
    spec = session_override(config, headers)
    key, value = spec.split("=", 1)
    assert key == "model.model_kwargs.extra_headers"
    assert json.loads(value) == headers
    assert config["model"]["model_kwargs"]["extra_headers"] == {"Existing": "keep"}


def test_runner_conflict_is_a_configuration_error():
    agent = MiniSweAgent(session_id_headers=["X-ID"])
    agent._remote = "/tmp/attempt"
    agent._read_remote = Mock(return_value=b"session_id_headers conflicts")
    agent._finish()
    assert agent._run_error.type is ErrorType.CONFIGURATION
