from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

from tuiree.config import Config, Repository, default_config_path, expand
from tuiree.git import repository_root


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Vim-friendly worktree and GitHub PR manager")
    result.add_argument(
        "--config", type=Path, default=default_config_path(), help="Config file path"
    )
    commands = result.add_subparsers(dest="command")
    add = commands.add_parser("add", help="Register a Git repository")
    add.add_argument("path")
    add.add_argument("--name")
    add.add_argument("--base", default="")
    add.add_argument("--setup", default="", help="Shell command to run in each new worktree")
    add.add_argument("--github", default="", help="Explicit OWNER/REPO or HOST/OWNER/REPO")
    add.add_argument("--worktrees-path", default="")
    add.add_argument(
        "--open-command", default="", help="Shell command; ${path} is the worktree path"
    )
    load = commands.add_parser("import-forestree", help="Import repo paths and setup hooks")
    load.add_argument("path", nargs="?", default="~/.forestree")
    commands.add_parser("config-path", help="Print the config file path")
    return result


def main() -> None:
    args = parser().parse_args()
    config_path = args.config.expanduser().resolve()
    try:
        if args.command == "config-path":
            print(config_path)
            return
        config = Config.load(config_path)
        if args.command == "add":
            directory = asyncio.run(repository_root(expand(args.path)))
            name = args.name or directory.name
            if name in {".", "..", ""} or "/" in name or "\\" in name:
                raise ValueError("Name must be a single folder name")
            if any(
                repo.directory == directory or repo.name == name for repo in config.repositories
            ):
                raise ValueError("That repository path or name is already registered")
            config.repositories.append(
                Repository(
                    name,
                    str(directory),
                    args.base,
                    args.setup,
                    args.worktrees_path,
                    args.github,
                    args.open_command,
                )
            )
            config.save(config_path)
            print(f"Registered {name} in {config_path}")
        elif args.command == "import-forestree":
            count = config.import_forestree(expand(args.path))
            config.save(config_path)
            print(f"Imported {count} repositories into {config_path}")
        else:
            from tuiree.app import Tuiree

            Tuiree(config, config_path).run()
    except Exception as error:
        print(f"tuiree: {error}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
