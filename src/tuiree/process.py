"""Subprocess boundaries: argv for Git/GitHub, shell only for user-authored hooks."""

from __future__ import annotations

import asyncio
from pathlib import Path


class CommandError(Exception):
    pass


async def run(*args: str, cwd: Path, timeout: float = 45) -> str:
    try:
        process = await asyncio.create_subprocess_exec(
            *args,
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except (OSError, ValueError) as error:
        raise CommandError(str(error)) from error
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError) as error:
        if process.returncode is None:
            process.kill()
        await process.communicate()
        if isinstance(error, asyncio.CancelledError):
            raise
        raise CommandError(f"{args[0]} timed out after {timeout:g}s") from error
    if process.returncode:
        message = stderr.decode(errors="replace").strip() or stdout.decode(errors="replace").strip()
        raise CommandError(message or f"{args[0]} exited with {process.returncode}")
    return stdout.decode(errors="replace")
