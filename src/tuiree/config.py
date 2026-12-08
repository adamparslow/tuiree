from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path


def expand(path: str) -> Path:
    return Path(os.path.expandvars(path)).expanduser().resolve()


def default_config_path() -> Path:
    return (
        Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "tuiree/config.json"
    )


def github_usernames(values: list[str]) -> list[str]:
    """Validate and deduplicate logins while preserving their display spelling."""
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError("github_colleagues must be an array of GitHub usernames")
    result = []
    for value in values:
        login = value.strip().removeprefix("@")
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", login):
            raise ValueError(f"Invalid GitHub username: {value}")
        if login.casefold() not in {item.casefold() for item in result}:
            result.append(login)
    return result


@dataclass
class Repository:
    name: str
    path: str
    base: str = ""
    setup: str = ""
    worktrees_path: str = ""
    github: str = ""
    open_command: str = ""

    @property
    def directory(self) -> Path:
        return expand(self.path)


@dataclass
class Config:
    repositories: list[Repository] = field(default_factory=list)
    worktrees_path: str = "~/worktrees"
    editor: str = ""
    refresh_seconds: int = 60
    open_command: str = ""
    github_pr_query: str = ""

    @classmethod
    def load(cls, path: Path) -> Config:
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text())
            repos = data.get("repositories", [])
            if not isinstance(repos, list):
                raise ValueError("repositories must be an array")
            config = cls(
                repositories=[Repository(**repo) for repo in repos],
                worktrees_path=data.get("worktrees_path", "~/worktrees"),
                editor=data.get("editor", ""),
                refresh_seconds=data.get("refresh_seconds", 60),
                open_command=data.get("open_command", ""),
                github_pr_query=(
                    data["github_pr_query"]
                    if "github_pr_query" in data
                    else " ".join(
                        f"author:{login}"
                        for login in github_usernames(data.get("github_colleagues", []))
                    )
                ),
            )
            if not isinstance(config.refresh_seconds, int) or config.refresh_seconds < 10:
                raise ValueError("refresh_seconds must be an integer of at least 10")
            if not isinstance(config.editor, str) or not isinstance(config.worktrees_path, str):
                raise ValueError("editor and worktrees_path must be strings")
            if not isinstance(config.open_command, str):
                raise ValueError("open_command must be a string")
            if not isinstance(config.github_pr_query, str):
                raise ValueError("github_pr_query must be a string")
            for repo in config.repositories:
                if not all(isinstance(value, str) for value in asdict(repo).values()):
                    raise ValueError("repository fields must be strings")
                if not repo.path or not repo.name or repo.name in {".", ".."}:
                    raise ValueError("repositories need a name and path")
                if "/" in repo.name or "\\" in repo.name:
                    raise ValueError("repository names cannot contain path separators")
            paths = [repo.directory for repo in config.repositories]
            names = [repo.name for repo in config.repositories]
            if len(set(paths)) != len(paths) or len(set(names)) != len(names):
                raise ValueError("repository paths and names must be unique")
            return config
        except (TypeError, ValueError, AttributeError) as error:
            raise ValueError(f"Invalid config {path}: {error}") from error

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        # Replace atomically so an interrupted write cannot destroy the registry.
        handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".tuiree-")
        try:
            with os.fdopen(handle, "w") as output:
                json.dump(asdict(self), output, indent=2)
                output.write("\n")
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def import_forestree(self, path: Path) -> int:
        data = json.loads(path.read_text())
        existing = {repo.directory for repo in self.repositories}
        names = {repo.name for repo in self.repositories}
        added = 0
        for section in data.get("sections", []):
            directory = expand(section["path"])
            if directory in existing:
                continue
            name = section.get("name", directory.name).replace("/", "-").replace("\\", "-")
            if name in {"", ".", ".."}:
                name = directory.name or "repo"
            original = name
            suffix = 2
            while name in names:
                name = f"{original}-{suffix}"
                suffix += 1
            setup = section.get("actions", {}).get(
                "setup", data.get("actions", {}).get("setup", "")
            )
            self.repositories.append(
                Repository(
                    name=name,
                    path=str(directory),
                    setup=setup,
                    open_command=section.get("actions", {}).get("open", ""),
                )
            )
            existing.add(directory)
            names.add(name)
            added += 1
        if data.get("worktreesPath"):
            self.worktrees_path = data["worktreesPath"]
        if data.get("actions", {}).get("open"):
            self.open_command = data["actions"]["open"]
        return added
