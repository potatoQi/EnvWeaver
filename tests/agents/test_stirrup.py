import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from envweaver import (
    AgentOutput,
    EvalConfig,
    Runtime,
    RuntimeRef,
    StirrupAgent,
    Task,
    Verifier,
    eval,
)
from envweaver.agents.capture import litellm
from envweaver.trajectory.atif import validate_trajectory


def test_configuration_is_reusable():
    agent = StirrupAgent(model="openai/test", context_window_tokens=8192, max_tokens=512)
    assert agent.new().config == agent.config
    for options in (
        {"system_prompt_mode": "replace"},
        {"system_prompt_mode": "unknown"},
        {"command_timeout": 0},
        {"submission_dir": "relative"},
    ):
        with pytest.raises(ValueError):
            StirrupAgent(model="openai/test", context_window_tokens=65536, **options)
    for options in ({"max_tokens": 0}, {"max_tokens": 8193}, {"max_turns": True}):
        with pytest.raises(ValueError):
            StirrupAgent(model="openai/test", context_window_tokens=8192, **options)


@pytest.mark.parametrize("limit", [None, 0, 1, 4])
def test_stirrup_retries_are_separate_from_client_and_eval(limit, monkeypatch):
    from envweaver.evaluation.store import configuration

    agent = StirrupAgent(
        model="openai/test",
        context_window_tokens=65536,
        stirrup_max_retries=limit,
        client_kwargs={"max_retries": 0},
    )
    attempt = agent.new()
    saved = configuration(attempt, EvalConfig(max_retries=2))["values"]
    assert saved["agent"]["config"] == agent.config
    assert saved["eval"]["max_retries"] == 2
    attempt._python = "python3"
    attempt._remote = "/tmp/agent"
    monkeypatch.setattr(attempt, "_upload_text", lambda name, text: text)
    settings = json.loads(attempt._command("task", [])[2])
    assert settings["stirrup_max_retries"] == limit
    assert settings["client"]["kwargs"] == {"max_retries": 0}
    assert "stirrup_max_retries" not in settings["agent"]
    assert "stirrup_max_retries" not in settings["client"]


def test_truncation_settings(monkeypatch):
    options = {"model": "openai/test", "context_window_tokens": 65536}
    assert StirrupAgent(**options).config["max_truncation_recoveries"] == 1
    for value in (-1, True, False, 0.5, None, "1"):
        with pytest.raises(ValueError, match="max_truncation_recoveries"):
            StirrupAgent(**options, max_truncation_recoveries=value)
    with pytest.raises(ValueError, match="max_truncation_recoveries"):
        StirrupAgent(**options, client_kwargs={"max_truncation_recoveries": 1})
    for value in (0, 2):
        agent = StirrupAgent(**options, max_truncation_recoveries=value).new()
        agent._remote = "/tmp/agent"
        agent._python = "python3"
        monkeypatch.setattr(agent, "_upload_text", lambda name, text: text)
        settings = json.loads(agent._command("task", [])[2])
        assert settings["max_truncation_recoveries"] == value
        assert "max_truncation_recoveries" not in settings["client"]
        assert "max_truncation_recoveries" not in settings["agent"]


def test_recovery_budget_is_shared_across_turns(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    pytest.importorskip("stirrup")
    pytest.importorskip("litellm")
    from envweaver.agents.adapters.stirrup import runner

    session = SimpleNamespace(_max_turns=10)
    goal = runner.UserMessage(content="task")
    trace = runner.RunTrace(goal)
    calls = []

    async def generate(messages, tools):
        calls.append((messages, trace.recovery_of))
        trace.call_id = str(len(calls))
        if len(calls) in (1, 3, 5):
            raise runner.OutputTokenLimitError(
                model_slug="mock", max_tokens=100, provider_reason="max_tokens"
            )
        return "done"

    recover = trace.recover_truncations(generate, session, 2)
    history = [goal]
    for _ in range(2):
        assert asyncio.run(recover(history, {})) == "done"
    with pytest.raises(runner.OutputTokenLimitError):
        asyncio.run(recover(history, {}))
    assert [source for _, source in calls] == [None, "1", None, "3", None]
    assert [len(messages) for messages, _ in calls] == [1, 2, 1, 2, 1]
    assert history == [goal]
    assert session._max_turns == 8


def test_stirrup_retry_validation():
    options = {"model": "openai/test", "context_window_tokens": 65536}
    for limit in (-1, True, False, 1.5, "1"):
        with pytest.raises(ValueError, match="stirrup_max_retries"):
            StirrupAgent(**options, stirrup_max_retries=limit)
    with pytest.raises(ValueError, match="directly"):
        StirrupAgent(**options, client_kwargs={"stirrup_max_retries": 1})


def test_native_failure_categories(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    exceptions = pytest.importorskip("stirrup.core.exceptions")
    httpx = pytest.importorskip("httpx")
    pytest.importorskip("litellm")
    from envweaver.agents.adapters.stirrup.runner import (
        ConfigurationError,
        failure,
        generation_method,
    )

    class Client:
        async def generate(self):
            pass

    client = Client()
    assert generation_method(client, None) == client.generate
    with pytest.raises(ConfigurationError, match="stirrup_max_retries") as error:
        generation_method(client, 1)
    assert failure(error.value)["type"] == "configuration"

    incomplete = exceptions.IncompleteResponseError("incomplete response")
    assert failure(incomplete)["type"] == "unknown"
    incomplete.__cause__ = httpx.ReadError("connection lost")
    assert failure(incomplete)["type"] == "provider_transient"
    if hasattr(exceptions, "CompactionRequiredError"):
        error = exceptions.CompactionRequiredError("request too large", reason="request_size")
        assert failure(error)["type"] == "context_limit"


def test_public_request_identifiers_survive_eval_configuration():
    from envweaver.evaluation.store import configuration

    agent = StirrupAgent(
        model="openai/test",
        context_window_tokens=65536,
        client_kwargs={
            "prompt_cache_key": "session",
            "extra_headers": {"Idempotency-Key": "unique"},
        },
    )
    settings = EvalConfig(task_runtime_config={"cache_key": "private-setting"})
    values = configuration(agent, settings)["values"]
    assert values["agent"]["config"]["client_kwargs"] == agent.config["client_kwargs"]
    assert values["eval"]["task_runtime_config"]["cache_key"] == "[REDACTED]"


def test_client_credentials_only_from_env():
    for options in (
        {"api_key": "secret"},
        {"extra_headers": {"Authorization": "secret"}},
        {"extra_body": {"X-Api-Key": "secret"}},
        {"extra_headers": {"Cookie": "session=secret"}},
        {"base_url": "https://gateway/v1?api_key=secret"},
        {"api_base": "http://user:secret@gateway/v1"},
        {"api_base": "http://gateway/v1?access_token=secret"},
    ):
        with pytest.raises(ValueError, match="credentials"):
            StirrupAgent(model="openai/test", context_window_tokens=65536, client_kwargs=options)


def test_expanded_tool_message_keeps_wire_labels(monkeypatch, tmp_path):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    pytest.importorskip("stirrup")
    pytest.importorskip("litellm")
    from envweaver.agents.adapters.stirrup import runner

    render = runner.to_openai_messages
    image = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "fixture"}}]}

    def expanded(messages):
        wire = []
        for message in messages:
            wire.extend(render([message]))
            if isinstance(message, runner.ToolMessage):
                wire.append(image)
        return wire

    monkeypatch.setattr(runner, "to_openai_messages", expanded)
    goal = runner.UserMessage(content="same text")
    trace = runner.RunTrace(goal)
    trace.messages = [
        goal,
        runner.ToolMessage(tool_call_id="t", content="ok"),
        runner.TurnWarningMessage(content="same text"),
    ]
    wire = expanded(trace.messages)
    assert trace.wire_message_kinds(wire) == {"2": "tool_result", "3": "turn_warning"}
    assert set(trace.wire_message_kinds([*wire, image]).values()) == {"unattributed"}
    monkeypatch.setattr(runner, "CALLS", tmp_path / "calls.jsonl")
    trace.positions["t"] = ("r", 0)
    trace.tool_result(trace.messages[1])
    event = json.loads(runner.CALLS.read_text())
    assert (
        event["call_id"] == "r"
        and event["data"]["content"] == render([trace.messages[1]])[0]["content"]
    )


def test_duplicate_provider_ids_are_not_ambiguous_observations(tmp_path):
    output = AgentOutput(tmp_path, {"agent": "mini-swe", "model": "mock", "agent_version": "test"})
    tools = [
        {"id": id_, "function": {"name": "test", "arguments": "{}"}}
        for id_ in ("repeat", "repeat", "r:0")
    ]
    reply = {"role": "assistant", "tool_calls": tools}
    events = [
        {"type": "request", "call_id": "r", "data": {"api": "acompletion", "request": {}}},
        {"type": "response", "call_id": "r", "data": {"choices": [{"message": reply}]}},
    ]
    messages = [
        reply,
        {"role": "tool", "tool_call_id": "repeat", "content": "ambiguous"},
        {"role": "tool", "tool_call_id": "r:0", "content": "known"},
    ]
    doc = litellm.convert(events, output, session_id="test", native_messages=messages)
    validate_trajectory(doc)
    step, unresolved = doc["steps"]
    assert step["extra"]["duplicate_tool_call_ids"] == ["repeat"]
    assert step["extra"]["native_response"]["choices"][0]["message"] == reply
    assert step["observation"]["results"] == [{"source_call_id": "r:0", "content": "known"}]
    assert unresolved["extra"]["unresolved_tool_call_id"] == "repeat"


def test_last_tool_result_survives_without_a_followup_request(tmp_path):
    output = AgentOutput(tmp_path, {"agent": "stirrup", "agent_version": "test", "model": "mock"})
    call = {"id": "finish-1", "function": {"name": "finish", "arguments": "{}"}}
    events = [
        {"type": "request", "call_id": "r1", "data": {"api": "acompletion", "request": {}}},
        {
            "type": "response",
            "call_id": "r1",
            "data": {"choices": [{"message": {"role": "assistant", "tool_calls": [call]}}]},
        },
        {
            "type": "tool_result",
            "call_id": "r1",
            "data": {
                "tool_call_id": "finish-1",
                "call_index": 0,
                "content": "missing file",
                "extra": {"is_error": True},
            },
        },
    ]
    events.insert(
        2, {"type": "request", "call_id": "r2", "data": {"api": "acompletion", "request": {}}}
    )
    doc = litellm.convert(events, output, session_id="stirrup-test")
    validate_trajectory(doc)
    assert doc["trajectory_id"] == doc["session_id"] == "stirrup-test"
    assert "observation" not in doc["steps"][-1]
    assert doc["steps"][0]["observation"]["results"] == [
        {"source_call_id": "finish-1", "content": "missing file", "extra": {"is_error": True}}
    ]


@pytest.mark.integration
@pytest.mark.parametrize(
    ("case", "stop", "valid"),
    [
        ("success", "completed", True),
        ("interactive_tools", "completed", True),
        ("image_recovery", "completed", True),
        ("summary", "completed", True),
        ("summary_after_overflow", "completed", True),
        ("missing_finish_id", "completed", True),
        ("duplicate_ids", "configuration", False),
        ("missing_intermediate_id", "configuration", False),
        ("unavailable", "provider_transient", False),
        ("rate_limit", "provider_transient", False),
        ("no_retry", "provider_transient", False),
        ("one_retry", "provider_transient", False),
        ("retry_recovery", "completed", True),
        ("summary_retry", "completed", True),
        ("turns", "step_limit", True),
        ("length", "token_limit", True),
        ("length_disabled", "token_limit", True),
        ("length_last", "token_limit", True),
        ("length_resume", "completed", True),
        ("length_retry", "completed", True),
        ("length_budget", "step_limit", True),
        ("summary_length", "token_limit", True),
        ("context", "context_limit", True),
        ("bad_request", "configuration", False),
        ("auth", "authentication", False),
    ],
)
def test_eval(tmp_path, case, stop, valid):
    image = os.getenv("ENVWEAVER_TEST_STIRRUP_IMAGE")
    if not image:
        pytest.skip("requires a Linux image with stirrup[litellm] and a verifier with EnvWeaver")
    requests = []
    request_times = []
    sessions = []
    limit = {"no_retry": 0, "one_retry": 1, "retry_recovery": 1, "summary_retry": 1, "auth": 1}.get(
        case
    )

    truncated = {
        "length": {1, 2}, "length_disabled": {1}, "length_last": {1},
        "length_resume": {2}, "length_retry": {1}, "length_budget": {1},
        "summary_length": {2},
    }.get(case, set())
    thinking = {"enable_thinking": True, "preserve_thinking": True, "reasoning_effort": "xhigh"}
    if case == "length_retry":
        limit = 1

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            request_times.append(time.monotonic())
            sessions.append(self.headers.get("X-Session-Id"))
            overflow = case == "summary_after_overflow" and len(requests) == 3
            failure = "context" if overflow else case
            if case in ("no_retry", "one_retry") or (
                case in ("retry_recovery", "summary_retry", "length_retry") and len(requests) == 2
            ):
                failure = "rate_limit"
            status = {
                "context": 400,
                "bad_request": 400,
                "auth": 401,
                "unavailable": 503,
                "rate_limit": 429,
            }.get(failure, 200)
            if status != 200:
                code = {
                    "context": "context_length_exceeded",
                    "bad_request": "invalid_request_error",
                    "auth": "invalid_api_key",
                    "rate_limit": "rate_limit_exceeded",
                    "unavailable": "server_error",
                }[failure]
                message = (
                    "This model's maximum context length is 8192 tokens. However, your messages resulted in 9000 tokens."
                    if overflow
                    else code
                )
                reply = {"error": {"code": code, "message": message, "type": code}}
            else:
                first = len(requests) == 1
                run_command = first or (case == "summary_after_overflow" and len(requests) == 2)
                if case == "length_retry":
                    run_command = len(requests) == 3
                if case == "length_budget":
                    run_command = True
                name = "code_exec" if run_command else "finish"
                args = (
                    {"cmd": "cat /tmp/stirrup/input.txt > answer.txt"}
                    if run_command
                    else {"reason": "Copied the file.", "paths": ["answer.txt"]}
                )
                if case == "success":
                    if first:
                        args["cmd"] += " && printf second > second.txt"
                    else:
                        args["paths"] = ["answer.txt", "answer.txt", "second.txt"]
                if case == "interactive_tools":
                    name, args = [
                        (
                            "code_exec",
                            {
                                "cmd": """python3 -c "from PIL import Image; Image.new('RGB',(2000,1000)).save('big.png')" """
                            },
                        ),
                        ("view_image", {"path": "/tmp/stirrup/work/big.png"}),
                        ("finish", {"reason": "outside root", "paths": ["/etc/hosts"]}),
                        # The child opens another process group and inherits both pipes.
                        (
                            "code_exec",
                            {"cmd": "python3 -c 'import os,time; os.setpgrp(); time.sleep(30)'; :"},
                        ),
                        ("abandon_task_finish", {"reason": "Missing required input."}),
                    ][len(requests) - 1]
                if case == "image_recovery":
                    name, args = [
                        ("view_image", {"path": "/tmp/stirrup/oversized.png"}),
                        ("view_image", {"path": "/tmp/stirrup/input.txt"}),
                        ("code_exec", {"cmd": "cp /tmp/stirrup/input.txt answer.txt"}),
                        ("finish", {"reason": "Copied the file.", "paths": ["answer.txt"]}),
                    ][len(requests) - 1]
                missing_id = case == ("missing_intermediate_id" if first else "missing_finish_id")
                msg = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "" if missing_id else name,
                            "type": "function",
                            "function": {"name": name, "arguments": json.dumps(args)},
                        }
                    ],
                }
                if case == "duplicate_ids":
                    msg["tool_calls"] *= 2
                summary = (case, len(requests)) in (
                    ("summary", 2),
                    ("summary_retry", 3),
                    ("summary_after_overflow", 4),
                )
                if summary:
                    msg = {"role": "assistant", "content": "The input has been copied."}
                if case == "length_retry" and first:
                    msg = {"role": "assistant", "content": None, "reasoning_content": "cut-off"}
                if case == "length_resume" and len(requests) == 2:
                    msg["tool_calls"][0]["function"]["arguments"] = '{"paths":['
                summarize = case in ("summary", "summary_retry", "summary_length") and first
                prompt_tokens = 7000 if summarize else 100
                reply = {
                    "id": "chat-" + name,
                    "created": 1,
                    "model": "mock",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": msg,
                            "finish_reason": "length"
                            if len(requests) in truncated
                            else ("stop" if summary else "tool_calls"),
                        }
                    ],
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": 20,
                        "total_tokens": prompt_tokens + 20,
                    },
                }
            raw = json.dumps(reply).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *_):
            pass

    material = tmp_path / "input.txt"
    material.write_text("stirrup-check")
    context = [{"source": str(material), "target": "/tmp/stirrup/input.txt"}]
    if case == "image_recovery":
        import struct

        from PIL.PngImagePlugin import putchunk

        # Trigger Pillow's pixel guard from the header without allocating the raster.
        oversized = tmp_path / "oversized.png"
        with oversized.open("wb") as stream:
            stream.write(b"\x89PNG\r\n\x1a\n")
            putchunk(stream, b"IHDR", struct.pack(">IIBBBBB", 20000, 20000, 8, 2, 0, 0, 0))
            putchunk(stream, b"IDAT", b"")
            putchunk(stream, b"IEND", b"")
        context.append({"source": str(oversized), "target": "/tmp/stirrup/oversized.png"})
    verifier = tmp_path / "verifier" / "run.py"
    verifier.parent.mkdir()
    verifier.write_text(
        "import argparse,json\nfrom envweaver import Runtime\n"
        "p=argparse.ArgumentParser();p.add_argument('--instance');r=Runtime()\n"
        "i=r.connect(path=p.parse_args().instance)\n"
        "code,out,err=r.exec(instance=i,command=['cat','/tmp/stirrup/work/answer.txt'])\n"
        "print(json.dumps({'score':int(code==0 and out=='stirrup-check')}))\n"
    )
    ref = RuntimeRef(
        "docker",
        image,
        {"command": ["sleep", "infinity"], "network": "host"},
    )
    verify_ref = RuntimeRef(
        "docker",
        os.getenv("ENVWEAVER_TEST_SERVICE_IMAGE", image),
        {"command": ["sleep", "infinity"], "network": "host"},
    )
    task = Task(
        name=case,
        task_ref="stirrup/" + case,
        metadata={},
        cwd="/tmp/stirrup/work",
        setup={"command": "mkdir -p /tmp/stirrup/work", "timeout": 10},
        task_runtime_ref=ref,
        verifier_runtime_ref=verify_ref,
        context=context,
        goal=[{"type": "text", "text": "Copy input.txt to answer.txt and finish."}],
        verifier=Verifier(entry=verifier, runtime=Runtime(), timeout=30),
    )
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            agent = StirrupAgent(
                model="openai/mock",
                context_window_tokens=8192,
                max_tokens=512,
                max_turns={
                    "turns": 1, "interactive_tools": 8, "image_recovery": 4,
                    "length_last": 1, "length_budget": 2,
                }.get(case, 3),
                **({"max_truncation_recoveries": 0} if case == "length_disabled" else {}),
                web=case == "success",
                stirrup_max_retries=limit,
                **(
                    {
                        "view_image": True,
                        "allow_abandon": True,
                        "submission_dir": "/tmp/stirrup/work",
                        "system_prompt_mode": "replace",
                        "system_prompt": "Use the task sandbox.",
                        "command_timeout": 1,
                    }
                    if case in ("success", "interactive_tools", "image_recovery", "length_resume")
                    else {}
                ),
                client_kwargs={
                    "api_base": f"http://127.0.0.1:{server.server_port}/v1",
                    "prompt_cache_key": "session-1",
                    "extra_headers": {"X-Session-Id": "test-session"},
                    **({"extra_body": {"chat_template_kwargs": thinking}} if truncated else {}),
                    "max_retries": 0,
                },
                env={
                    "OPENAI_API_KEY": "stirrup-test-key",
                    **({"BRAVE_API_KEY": "test-registration-only"} if case == "success" else {}),
                },
            )
            (result,) = eval(
                tasks=task,
                agent=agent,
                output_dir=tmp_path / "eval",
                config=EvalConfig(agent_timeout=120, max_retries=0),
            )
        finally:
            server.shutdown()
            thread.join()

    assert result["score_valid"] is valid, result["errors"]
    assert (result["agent_stop_reason"] if valid else result["errors"][0]["type"]) == stop, result
    if valid:
        assert result["verification_result"]["score"] == int(
            case
            in (
                "success",
                "image_recovery",
                "length_resume",
                "length_retry",
                "length_budget",
                "summary_length",
                "summary",
                "summary_retry",
                "retry_recovery",
                "summary_after_overflow",
                "missing_finish_id",
                "turns",
            )
        ), result
    (trajectory,) = (tmp_path / "eval").glob("*/agent/trajectory.json")
    doc = json.loads(trajectory.read_text())
    validate_trajectory(doc)
    steps = [s for s in doc["steps"] if s["source"] == "agent"]
    assert requests[0]["prompt_cache_key"] == "session-1"
    if case == "success":
        tools = {t["function"]["name"] for t in requests[0]["tools"]}
        assert tools == {
            "code_exec",
            "view_image",
            "finish",
            "abandon_task_finish",
            "web_search",
            "fetch_web_page",
        }
        assert all(
            req["messages"][0]
            == {"role": "system", "content": [{"type": "text", "text": "Use the task sandbox."}]}
            for req in requests
        )
        agent_result = json.loads((trajectory.parent / "result.json").read_text())
        assert not agent_result["metadata"]["abandoned"]
        assert agent_result["metadata"]["submitted_paths"] == [
            "answer.txt",
            "answer.txt",
            "second.txt",
        ]
        submitted = agent_result["metadata"]["submitted_files"]
        assert set(submitted) == {"answer.txt", "second.txt"}
        saved = submitted["answer.txt"]
        assert (trajectory.parent / submitted["second.txt"]).read_text() == "second"
        assert saved in agent_result["artifacts"]["files"]
        assert (trajectory.parent / saved).read_text() == "stirrup-check"
    if case == "image_recovery":
        for i, message in enumerate(("pixel limit", "invalid or unsupported image")):
            observation = steps[i]["observation"]["results"][0]
            assert observation["extra"]["is_error"] is True
            assert message in str(observation["content"])
            assert message in str(requests[i + 1]["messages"])
            assert "stirrup-check" not in str(observation["content"])
        saved = result["agent_result"]["metadata"]["submitted_files"]["answer.txt"]
        assert (trajectory.parent / saved).read_text() == "stirrup-check"
    if case == "interactive_tools":
        import base64
        import io

        from PIL import Image

        images = [
            part["image_url"]["url"]
            for msg in requests[2]["messages"]
            if isinstance(msg.get("content"), list)
            for part in msg["content"]
            if part.get("type") == "image_url"
        ]
        image = Image.open(io.BytesIO(base64.b64decode(images[0].split(",", 1)[1])))
        assert image.width * image.height <= 1_000_000
        assert "Submit files from /tmp/stirrup/work" in str(requests[3]["messages"])
        assert "timeout" in str(requests[4]["messages"][-2:]).lower()
        assert request_times[4] - request_times[3] < 10  # Must not wait for the 30s sleeper.
        info = json.loads((trajectory.parent / "result.json").read_text())["metadata"]
        assert info["abandoned"] is True and info["submitted_files"] == {}
    if case == "duplicate_ids":
        assert "model gateway returned duplicate tool call IDs" in result["errors"][0]["message"]
        (step,) = steps
        assert step["extra"]["duplicate_tool_call_ids"] == ["code_exec"]
        assert [c["extra"]["provider_tool_call_id"] for c in step["tool_calls"]] == [
            "code_exec"
        ] * 2
        assert "observation" not in step
    assert sessions == ["test-session"] * len(requests)
    assert all("stirrup_max_retries" not in req for req in requests)
    assert all("max_truncation_recoveries" not in req for req in requests)
    if truncated:
        assert all(req["chat_template_kwargs"] == thinking for req in requests)
        assert len(steps) == {
            "length": 2, "length_last": 1, "length_disabled": 1, "length_resume": 3,
            "length_retry": 4, "length_budget": 2, "summary_length": 2,
        }[case]
        for n in truncated:
            step = steps[n - 1]
            assert step["extra"]["response_incomplete"]
            assert step["extra"]["native_response"]["choices"][0]["finish_reason"] == "length"
            assert step["metrics"]["completion_tokens"] == 20
            assert "observation" not in step
        prompts = [s for s in doc["steps"] if s.get("extra", {}).get("kind") == "truncation_recovery"]
        if case in ("length_last", "length_disabled", "summary_length"):
            assert not prompts
        else:
            (prompt,) = prompts
            assert prompt["source"] == "system"
            n = min(truncated)
            extra = steps[n]["extra"]
            assert extra["recovery_of"] == steps[n - 1]["extra"]["call_id"]
            assert extra["recovery_attempt"] == 1 and "retry_of" not in extra
            assert "output token limit" in str(requests[n]["messages"][-1])
            assert requests[n]["max_tokens"] == requests[n - 1]["max_tokens"]
    if case == "length_resume":
        assert "last turn" in str(requests[2]["messages"][-1])
        assert '{"paths":[' not in str(requests[2]["messages"])
        saved = result["agent_result"]["metadata"]["submitted_files"]["answer.txt"]
        assert (trajectory.parent / saved).read_text() == "stirrup-check"
    if case == "length_retry":
        assert steps[2]["extra"]["retry_of"] == steps[1]["extra"]["call_id"]
        assert requests[1] == requests[2]
        assert "cut-off" not in str(requests[1]["messages"])
        assert "output token limit" not in str(requests[3]["messages"])
        assert "recovery_of" not in steps[3]["extra"]
    if case == "summary_length":
        assert steps[1]["extra"]["kind"] == "summary"
    assert len(steps) == len(requests) > 0
    assert sum(s["source"] == "user" for s in doc["steps"]) == 1
    assert ("fetch_web_page" in {t["function"]["name"] for t in requests[0]["tools"]}) == (
        case == "success"
    )
    if case in ("rate_limit", "no_retry", "one_retry"):
        assert len(steps) == (3 if limit is None else limit + 1)
        assert all(req == requests[0] for req in requests)
        assert all(step["extra"]["retry_of"] == steps[0]["extra"]["call_id"] for step in steps[1:])
    if case == "auth":
        assert len(requests) == 1
    if case in ("retry_recovery", "summary_retry"):
        assert len(steps) == (4 if case == "summary_retry" else 3)
        assert requests[1] == requests[2]
        assert steps[2]["extra"]["retry_of"] == steps[1]["extra"]["call_id"]
        assert steps[2]["extra"]["call_id"] != steps[1]["extra"]["call_id"]
        assert "retry_of" not in steps[1]["extra"]
        if case == "summary_retry":
            for step in steps[1:3]:
                assert step["extra"]["kind"] == "summary"
                assert step["extra"]["trigger"] == "token_threshold"
            assert "retry_of" not in steps[3]["extra"]
    for step, req in zip(steps, requests, strict=True):
        context = step["extra"]["context"]
        recorded = json.loads((trajectory.parent / context["path"]).read_text())
        assert recorded["messages"] == req["messages"] and context["complete"]
    if case == "summary_after_overflow" and doc["agent"]["version"] == "0.2.0":
        # This version drops the rejected turn and retries without a summary request.
        assert len(requests[3]["messages"]) < len(requests[2]["messages"])
        assert all(s["extra"].get("kind") != "summary" for s in steps)
    elif case in ("summary", "summary_after_overflow"):
        (summary_step,) = [s for s in steps if s["extra"].get("kind") == "summary"]
        assert summary_step["extra"]["trigger"] == (
            "token_threshold" if case == "summary" else "token_overflow"
        )
        kinds = {s["extra"].get("kind") for s in doc["steps"] if s["source"] == "system"}
        assert {"summary_prompt", "summary_bridge", "summary_ack"} <= kinds
    if case == "missing_intermediate_id":
        assert "nonempty ID" in result["errors"][0]["message"]
        assert (
            steps[0]["tool_calls"][0]["tool_call_id"]
            == steps[0]["observation"]["results"][0]["source_call_id"]
        )
    if case in ("success", "missing_finish_id"):
        for step in steps:
            (call,) = step["tool_calls"]
            (observation,) = step["observation"]["results"]
            assert call["tool_call_id"] == observation["source_call_id"]
        assert steps[-1]["observation"]["results"][0]["content"] == [
            {"type": "text", "text": "Copied the file."}
        ]


def test_incremental_stirrup_trace(tmp_path, monkeypatch):
    import sys

    from envweaver.agents.capture import NativeFiles
    from tests.agents.test_cli_agents import LocalTransport

    agent = StirrupAgent(model="mock", context_window_tokens=65536)
    agent._remote = str(tmp_path)
    agent._output = AgentOutput(tmp_path / "out", agent.metadata)
    agent._native = NativeFiles(
        runtime=LocalTransport(), instance=None, python=sys.executable, output=agent._output,
        redact=lambda text: text.replace("secret", "MASKED"),
    )
    source = tmp_path / "model-calls.jsonl"
    trajectory = agent._output.directory / "trajectory.json"
    request = {
        "type": "request", "call_id": "1",
        "data": {"api": "acompletion", "request": {
            "messages": [{"role": "user", "content": "secret"}],
        }},
    }
    response = {
        "type": "response", "call_id": "1", "data": {"choices": [{"message": {
            "tool_calls": [{"id": "f", "function": {"name": "finish", "arguments": "{}"}}],
        }}]},
    }
    tool = {
        "type": "tool_result", "call_id": "1",
        "data": {"tool_call_id": "f", "call_index": 0, "content": "ok", "extra": {"is_error": False}},
    }
    events = [request, response, tool, {**request, "call_id": "2"},
              {"type": "error", "call_id": "2", "data": {"status": 429}}]
    expected = litellm.convert(
        json.loads(json.dumps(events).replace("secret", "MASKED")),
        agent._output, session_id=tmp_path.name,
    )
    converted = []
    original = litellm.context

    def count(*args, **kwargs):
        converted.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(litellm, "context", count)
    for event in events:
        with source.open("a") as stream:
            stream.write(json.dumps(event) + "\n")
        agent._poll_native()
    assert sum(converted) == 2
    assert json.loads(trajectory.read_text()) == expected
    assert not agent._native.files
    # A malformed line preserves the previous snapshot. Replacement resets the cursor.
    source.write_text("{broken\n")
    agent._poll_native()
    assert agent._output.result["metadata"]["trajectory_export_error"]
    assert json.loads(trajectory.read_text()) == expected
    source.write_text(json.dumps(request))
    agent._poll_native()
    assert agent._output.result["metadata"]["trajectory_export_error"] is None
    with source.open("a") as stream:
        stream.write("\n" + json.dumps(response) + "\n")
    agent._poll_native()
    steps = json.loads(trajectory.read_text())["steps"]
    assert len(steps) == 2 and steps[-1]["extra"]["response_status"] == "completed"
