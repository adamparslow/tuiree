from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from tuiree.config import Repository


@dataclass
class SetupRun:
    status: str = "running"
    lines: list[str] = field(default_factory=list)
    returncode: int | None = None

    def append(self, text: str) -> None:
        self.lines.append(text)
        del self.lines[:-2000]


async def run_setup(
    repo: Repository, path: Path, branch: str, state: SetupRun, update: Callable[[], None]
) -> None:
    environment = {
        **os.environ,
        "TUIREE_REPO_PATH": str(repo.directory),
        "TUIREE_WORKTREE_PATH": str(path),
        "TUIREE_BRANCH": branch,
        "TERM": "dumb",
    }
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            os.environ.get("SHELL", "/bin/sh"),
            "-lc",
            repo.setup,
            cwd=path,
            env=environment,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        assert process.stdout is not None
        # Chunk reads avoid readline's 64KB limit for verbose installers.
        while chunk := await process.stdout.read(4096):
            state.append(chunk.decode(errors="replace"))
            update()
        state.returncode = await process.wait()
        state.status = "passed" if state.returncode == 0 else "failed"
        state.append(f"\nSetup {state.status} (exit {state.returncode})\n")
    except asyncio.CancelledError:
        if process and process.returncode is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                await asyncio.wait_for(process.wait(), 3)
            except TimeoutError:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.wait()
        state.status = "cancelled"
        state.append("\nSetup cancelled\n")
        raise
    except OSError as error:
        state.status = "failed"
        state.append(str(error))
    finally:
        update()
