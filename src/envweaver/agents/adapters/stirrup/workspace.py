"""Stirrup workspace inside the existing Linux task sandbox."""

import asyncio
from pathlib import Path

from PIL import Image
from pydantic import BaseModel, Field, ValidationError
from stirrup import ImageContentBlock
from stirrup.tools.code_backends.base import CodeExecToolProvider, CommandResult
from task_command import execute


class ShellCommand(BaseModel):
    cmd: str = Field(
        description="Bash command in the task sandbox. Relative paths start at the task working directory."
    )


class TaskWorkspace(CodeExecToolProvider):
    async def __aenter__(self):
        tool = self.get_code_exec_tool()
        tool.parameters = ShellCommand
        return tool

    async def __aexit__(self, *exc):
        pass

    async def run_command(self, cmd, *, timeout=None):
        result = await asyncio.to_thread(
            execute,
            ["bash", "-c", cmd],
            timeout=self._shell_timeout if timeout is None else timeout,
        )
        if result.get("error") == "timeout":
            return CommandResult(
                exit_code=124, stdout="", stderr=result["message"], error_kind="timeout"
            )
        return CommandResult(**result)

    async def read_file_bytes(self, path):
        return Path(path).read_bytes()

    async def write_file_bytes(self, path, content):
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    async def file_exists(self, path):
        return Path(path).is_file()

    async def is_directory(self, path):
        return Path(path).is_dir()

    async def list_files(self, path):
        return sorted(
            str(item.relative_to(path)) for item in Path(path).rglob("*") if item.is_file()
        )

    async def view_image(self, path):
        data = await self.read_file_bytes(path)
        # Stirrup converts ValueError to a failed tool result and continues the session.
        try:
            return ImageContentBlock(data=data)
        except Image.DecompressionBombError as exc:
            raise ValueError(
                "Image exceeds the pixel limit. Regenerate it at a smaller size before viewing."
            ) from exc
        except (OSError, SyntaxError, ValidationError) as exc:
            # Decoder and validation errors can include the raw file contents.
            raise ValueError("Cannot view an invalid or unsupported image.") from exc
