"""Run inside the task sandbox, using the task directory as Stirrup's workspace."""

import asyncio
import json
import logging
import shutil
import sys
import tempfile
import time
from pathlib import Path
from types import MethodType

import httpx
import litellm
from pydantic import BaseModel, Field
from stirrup import (
    Agent,
    ContextOverflowError,
    ImageContentBlock,
    OutputTokenLimitError,
    UserMessage,
)
from stirrup.clients.utils import content_to_openai, to_openai_messages
from stirrup.core import exceptions
from stirrup.core.models import (
    AssistantMessage,
    SummaryMessage,
    Tool,
    ToolMessage,
    ToolResult,
    TurnWarningMessage,
    tool_call_blocks,
)
from stirrup.tools import WebToolProvider
from stirrup.tools.finish import SIMPLE_FINISH_TOOL
from stirrup.utils.logging import AgentLogger
from tenacity import RetryError, stop_after_attempt

CALLS = Path(__file__).with_name("model-calls.jsonl")


def publish(outcome):
    # The receipt is the commit point. An interrupted copy never publishes a file list.
    path = CALLS.with_name("outcome.json")
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(outcome), encoding="utf-8")
    temporary.replace(path)


class ConfigurationError(ValueError):
    pass


class TurnLimitReached(Exception):
    """A compacted history must not refund a spent generation after recovery."""


def recovery_messages(messages, remaining):
    # Replace the stale turn warning for this request only. Neither a partial
    # assistant reply nor the correction enters Stirrup's conversation history.
    if messages and isinstance(messages[-1], TurnWarningMessage):
        messages = messages[:-1]
    budget = (
        "This is the last turn. Call a finish tool now."
        if remaining == 1
        else f"You have {remaining} turns left, including this one."
    )
    prompt = (
        "Your previous response reached the output token limit and was truncated. "
        "No tool calls from that response were executed. Continue from the existing task "
        "state and files. Keep your reasoning concise and take the next concrete action. "
        f"Break large operations into smaller tool calls. {budget}"
    )
    return [*messages, UserMessage(content=prompt)]


class RunTrace(AgentLogger):
    def __init__(self, goal):
        super().__init__(show_spinner=False, level=logging.WARNING)
        self.goal = goal
        self.summary_trigger = None
        self.first_id = self.call_id = None
        self.positions = {}
        self.recovery_of = None
        self.recovery_attempt = 0
        self.pending_finish = None

    def trace_summary(self, summarize):
        async def wrapped(*args, **kwargs):
            self.summary_trigger = kwargs.get("trigger", "token_threshold")
            try:
                return await summarize(*args, **kwargs)
            finally:
                self.summary_trigger = None

        return wrapped

    def trace_generate(self, generate):
        async def wrapped(messages, tools):
            self.first_id = None
            self.messages = messages
            try:
                reply = await generate(messages, tools)
            except NotImplementedError as exc:
                if any(
                    not call.has_provider_tool_call_id
                    for message in messages
                    if isinstance(message, AssistantMessage)
                    for call in tool_call_blocks(message.blocks)
                ):
                    raise ConfigurationError(
                        "The model gateway must return a nonempty ID for each tool call in conversation history"
                    ) from exc
                raise
            calls = tool_call_blocks(reply.blocks)
            positions = {call.tool_call_id: (self.call_id, i) for i, call in enumerate(calls)}
            if len(positions) != len(calls):
                raise ConfigurationError(
                    "The model gateway returned duplicate tool call IDs in one response"
                )
            if not self.summary_trigger:
                self.positions.update(positions)
            return reply

        return wrapped

    def recover_truncations(self, generate, session, limit):
        """Retry only rejected generations, outside transport retries and before tool execution."""
        if not limit:
            return generate
        remaining = session._max_turns

        async def wrapped(messages, tools):
            nonlocal remaining
            if self.summary_trigger:
                return await generate(messages, tools)
            if self.recovery_attempt and remaining <= 0:
                raise TurnLimitReached
            request = messages
            try:
                while True:
                    try:
                        reply = await generate(request, tools)
                    except OutputTokenLimitError:
                        remaining -= 1
                        if self.recovery_attempt >= limit or remaining <= 0:
                            raise
                        # Stirrup charges only successful steps. Deduct the truncated
                        # turn now so its loop, warnings and final summary agree.
                        session._max_turns -= 1
                        self.recovery_of = self.call_id
                        self.recovery_attempt += 1
                        request = recovery_messages(messages, remaining)
                    else:
                        remaining -= 1
                        return reply
            finally:
                self.recovery_of = None

        return wrapped

    def message_kind(self, index, message):
        if self.recovery_of and index == len(self.messages) - 1:
            return "truncation_recovery"
        if message is self.goal:
            return None
        if isinstance(message, SummaryMessage):
            return "summary_bridge"
        if isinstance(message, TurnWarningMessage):
            return "turn_warning"
        if isinstance(message, ToolMessage):
            return "tool_result"
        if self.summary_trigger and index == len(self.messages) - 1:
            return "summary_prompt"
        if index and isinstance(self.messages[index - 1], SummaryMessage):
            return "summary_ack"
        if isinstance(message.content, list) and any(
            isinstance(c, ImageContentBlock) for c in message.content
        ):
            return "tool_image"
        return "continue"

    def wire_message_kinds(self, messages):
        users = [(str(i), msg) for i, msg in enumerate(messages) if msg["role"] == "user"]
        try:
            projected = [
                (wire, self.message_kind(i, native))
                for i, native in enumerate(self.messages)
                if isinstance(native, (UserMessage, ToolMessage))
                for wire in to_openai_messages([native])
                if wire["role"] == "user"
            ]
        except (ValueError, NotImplementedError):
            projected = []
        # Whole-history transformations can differ from single-message rendering.
        # Only assign origins when the projected user messages match the actual request.
        if [m for _, m in users] != [m for m, _ in projected]:
            return {index: "unattributed" for index, _ in users}
        return {i: kind for (i, _), (_, kind) in zip(users, projected, strict=True) if kind}

    def request_metadata(self, call_id, request):
        self.call_id = call_id
        extra = {}
        if self.summary_trigger:
            extra.update(kind="summary", trigger=self.summary_trigger)
        if self.recovery_of:
            extra.update(recovery_of=self.recovery_of, recovery_attempt=self.recovery_attempt)
        if self.first_id:
            extra["retry_of"] = self.first_id
        else:
            self.first_id = call_id
        return {"message_kinds": self.wire_message_kinds(request["messages"]), "step_extra": extra}

    def tool_result(self, tool_message):
        # Stirrup reports success only after accepting the terminal tool parameters.
        if self.pending_finish is not None:
            params, directory = self.pending_finish
            self.pending_finish = None
            if tool_message.success:
                if directory is not None:
                    directory.rename(CALLS.with_name("submitted"))
                abandoned = isinstance(params, AbandonParams)
                publish({
                    "answer": params.reason,
                    "paths": [] if abandoned else params.paths,
                    "abandoned": abandoned,
                    "completed_ns": time.monotonic_ns(),
                })
            elif directory is not None:
                shutil.rmtree(directory)
        call_id, index = self.positions.pop(tool_message.tool_call_id)
        message = {
            "role": "tool",
            "name": tool_message.name,
            "tool_call_id": tool_message.tool_call_id,
            "call_index": index,
            "content": content_to_openai(tool_message.content),
            "extra": {"is_error": not tool_message.success},
        }
        with CALLS.open("a", encoding="utf-8") as stream:
            print(
                json.dumps({"type": "tool_result", "call_id": call_id, "data": message}),
                file=stream,
            )


class AbandonParams(BaseModel):
    reason: str = Field(min_length=1, description="Why the task cannot be completed.")


def finish_tools(submission_dir, allow_abandon, trace):
    root = Path(submission_dir).resolve() if submission_dir else None

    async def submit(params):
        result = await SIMPLE_FINISH_TOOL.executor(params)
        if not result.success:
            return result
        directory = None
        if root is not None and params.paths:
            sources = [Path(path).resolve() for path in dict.fromkeys(params.paths)]
            if any(not source.is_relative_to(root) for source in sources):
                return ToolResult(content=f"Submit files from {root}.", success=False)
            directory = Path(tempfile.mkdtemp(dir=CALLS.parent))
            try:
                for i, source in enumerate(sources):
                    shutil.copyfile(source, directory / str(i))
            except BaseException:
                shutil.rmtree(directory, ignore_errors=True)
                raise
        trace.pending_finish = params, directory
        return result

    def abandon(params):
        trace.pending_finish = params, None
        return ToolResult(content=params.reason)

    tools = [SIMPLE_FINISH_TOOL.model_copy(update={"executor": submit})]
    if allow_abandon:
        tools.append(
            Tool(
                name="abandon_task_finish",
                description="End the task without submitting files when it cannot be completed.",
                parameters=AbandonParams,
                executor=abandon,
            )
        )
    return tools


def generation_method(client, max_retries):
    if max_retries is None:
        return client.generate
    retry_with = getattr(type(client).generate, "retry_with", None)
    if not callable(retry_with):
        raise ConfigurationError("Installed Stirrup does not support stirrup_max_retries")
    # Tenacity returns an unbound function. Bind it only to this session's client.
    return MethodType(retry_with(stop=stop_after_attempt(max_retries + 1)), client)


async def run():
    from model_capture import install
    from workspace import TaskWorkspace

    settings = json.loads(Path(sys.argv[1]).read_text())
    prompt = sys.stdin.read()
    images = [ImageContentBlock(data=Path(path).read_bytes()) for path in sys.argv[2:]]
    goal = UserMessage(content=[prompt, *images] if images else prompt)
    trace = RunTrace(goal)
    # Install before Stirrup imports acompletion by name.
    install(CALLS, request_metadata=trace.request_metadata)
    from stirrup.clients.litellm_client import LiteLLMClient

    client = LiteLLMClient(**settings["client"])
    generate = generation_method(client, settings["stirrup_max_retries"])
    workspace = TaskWorkspace(shell_timeout=settings["command_timeout"])
    tools = [workspace]
    if settings["view_image"]:
        tools.append(workspace.get_view_image_tool())
    if settings["web"]:
        tools.append(WebToolProvider())
    agent = Agent(
        client=client,
        name="stirrup",
        tools=tools,
        logger=trace,
        finish_tool=finish_tools(settings["submission_dir"], settings["allow_abandon"], trace),
        **settings["agent"],
    )
    async with agent.session(cache_on_interrupt=False) as session:
        if "full_system_prompt" in settings:
            # Stirrup 0.2.x assembles its system message here for every new run.
            session._build_system_prompt = lambda: settings["full_system_prompt"]
        session.summarize_messages = trace.trace_summary(session.summarize_messages)
        client.generate = trace.recover_truncations(
            trace.trace_generate(generate), session, settings["max_truncation_recoveries"]
        )
        try:
            finish, _, _ = await session.run([goal])
        except TurnLimitReached:
            finish = None
    if finish is None:
        turns = settings["agent"]["max_turns"]
        publish({"error": {"type": "step_limit", "message": f"Stirrup reached {turns} turns"}})


def failure(exc):
    if isinstance(exc, RetryError):
        exc = exc.last_attempt.exception() or exc
    kind = "unknown"
    if isinstance(exc, ContextOverflowError) or isinstance(
        exc, getattr(exceptions, "CompactionRequiredError", ())
    ):
        kind = "context_limit"
    elif isinstance(exc, ConfigurationError):
        kind = "configuration"
    elif isinstance(exc, OutputTokenLimitError):
        kind = "token_limit"
    elif isinstance(exc, (litellm.APIConnectionError, litellm.Timeout)) or (
        isinstance(exc, exceptions.IncompleteResponseError)
        and isinstance(
            exc.__cause__ or exc.__context__,
            (httpx.TransportError, litellm.APIConnectionError, TimeoutError, ConnectionError),
        )
    ):
        kind = "provider_transient"
    return {
        "type": kind,
        "message": str(exc),
        "status": getattr(exc, "status_code", None),
    }


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except Exception as exc:
        if CALLS.with_name("outcome.json").exists():
            raise  # Preserve an accepted submission, but report the abnormal exit.
        publish({"error": failure(exc)})
