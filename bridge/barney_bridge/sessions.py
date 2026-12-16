"""Keep a project's Claude Code history inside the project.

Claude Code stores conversations in ~/.claude/projects/<slug>/, where the slug
is the folder path with every non-alphanumeric character replaced by "-". The
same project has a different path in the container and on the Mac, so each
side gets its own slug. Both slugs become symlinks to <project>/.claude-sessions,
which is the same bind-mounted folder on both sides. Conversations then live
with the project, and `claude --resume` on either side lists all of them.

Standard library only: the Mac runs this file directly through
`./barney link-sessions`.
"""

from __future__ import annotations

import filecmp
import logging
import re
import shutil
import sys
from pathlib import Path

log = logging.getLogger(__name__)

DIRNAME = ".claude-sessions"
CLAUDE_PROJECTS = Path.home() / ".claude" / "projects"


def slug(path: Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def _merge(source: Path, target: Path, conflicts: Path) -> None:
    """Move everything in source into target. Identical files are dropped.
    A different file with the same name goes to conflicts/ instead of
    replacing anything."""
    target.mkdir(parents=True, exist_ok=True)
    for item in list(source.iterdir()):
        dest = target / item.name
        if not dest.exists() and not dest.is_symlink():
            shutil.move(str(item), str(dest))
        elif item.is_dir() and not item.is_symlink() and dest.is_dir():
            _merge(item, dest, conflicts / item.name)
        elif item.is_file() and dest.is_file() and filecmp.cmp(item, dest, shallow=False):
            item.unlink()
        else:
            conflicts.mkdir(parents=True, exist_ok=True)
            shutil.move(str(item), str(conflicts / item.name))
            log.warning("Kept a conflicting copy of %s in %s", dest, conflicts)
    source.rmdir()


def _exclude_from_git(project: Path) -> None:
    exclude = project / ".git" / "info" / "exclude"
    if not (project / ".git").is_dir():
        return
    exclude.parent.mkdir(parents=True, exist_ok=True)
    lines = exclude.read_text(encoding="utf-8").splitlines() if exclude.exists() else []
    if f"/{DIRNAME}/" not in lines:
        exclude.write_text("\n".join(lines + [f"/{DIRNAME}/"]) + "\n", encoding="utf-8")


def link(project: Path, projects_dir: Path = CLAUDE_PROJECTS, origin: str = "local") -> str:
    """Point this machine's history folder for `project` into the project.
    Safe to repeat. Returns a short description of what happened."""
    project = project.resolve()
    target = project / DIRNAME
    history = projects_dir / slug(project)
    target.mkdir(exist_ok=True)
    _exclude_from_git(project)
    if history.is_symlink():
        if history.resolve() == target.resolve():
            return f"{project.name}: already linked"
        return f"{project.name}: {history} points elsewhere, left alone"
    projects_dir.mkdir(parents=True, exist_ok=True)
    moved = history.is_dir()
    if moved:
        _merge(history, target, target / "conflicts" / origin)
    history.symlink_to(target, target_is_directory=True)
    return f"{project.name}: linked" + (" (existing history moved in)" if moved else "")


if __name__ == "__main__":
    # Usage: python3 sessions.py <origin> <project folder>...
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    origin, *folders = sys.argv[1:]
    for folder in folders:
        print(link(Path(folder), origin=origin))
