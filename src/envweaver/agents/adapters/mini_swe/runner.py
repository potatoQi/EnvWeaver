"""Run mini with model-boundary capture enabled."""

import json
import runpy
import sys
from pathlib import Path


def session_override(config, headers):
    kwargs = config.get("model", {}).get("model_kwargs", {})
    names = {name.lower() for name in headers}
    for key in ("headers", "extra_headers"):
        existing = kwargs.get(key)
        if existing is None:
            continue
        if not isinstance(existing, dict):
            raise ValueError(f"model.model_kwargs.{key} must be a mapping")
        if names.intersection(str(name).lower() for name in existing):
            raise ValueError(f"session_id_headers conflicts with model.model_kwargs.{key}")
    # A JSON object keeps dots in valid HTTP field names out of Mini's dotted key syntax.
    return "model.model_kwargs.extra_headers=" + json.dumps(headers)


def main():
    from model_capture import install

    install(Path(__file__).with_name("model-calls.jsonl"))
    headers = json.loads(sys.argv[1])
    sys.argv = ["mini", *sys.argv[2:]]
    if not headers:
        runpy.run_module("minisweagent.run.mini", run_name="__main__")
        return

    from minisweagent.config import get_config_from_spec
    from minisweagent.run.mini import app
    from minisweagent.utils.serialize import recursive_merge
    from typer.main import get_command

    # Let Mini resolve its native -c/--config defaults before adding any overrides.
    command = get_command(app)
    with command.make_context("mini", sys.argv[1:]) as ctx:
        specs = ctx.params["config_spec"]
        config = recursive_merge(*(get_config_from_spec(spec) for spec in specs))
        try:
            override = session_override(config, headers)
        except ValueError as exc:
            Path(__file__).with_name("session-error.txt").write_text(str(exc))
            raise SystemExit(str(exc)) from exc
        ctx.params["config_spec"] = [*specs, override]
        command.invoke(ctx)


if __name__ == "__main__":
    main()
