"""Topic registry and session index, kept in <home>/state.json.

    {"topics": {"<folder>": {"thread_id": 3001, "session_id": "...", "codex_thread_id": "..."}}}

The folder is relative to the projects root. The General folder has
thread_id null: it maps to the group's built-in General topic.
"""

from __future__ import annotations

import json
import os
from pathlib import Path


class State:
    def __init__(self, path: Path, general_folder: str):
        self.path = path
        self.general = general_folder
        self.topics: dict[str, dict] = {}
        if path.exists():
            self.topics = json.loads(path.read_text(encoding="utf-8")).get("topics", {})
        self.topics.setdefault(general_folder, {})["thread_id"] = None

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"topics": self.topics}, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def folder_for_thread(self, thread_id: int | None) -> str | None:
        if thread_id is None:
            return self.general
        for folder, entry in self.topics.items():
            if entry.get("thread_id") == thread_id:
                return folder
        return None

    def thread_for(self, folder: str) -> int | None:
        return self.topics.get(folder, {}).get("thread_id")

    def link(self, folder: str, thread_id: int) -> None:
        """Map a topic to a folder. A folder that loses its topic keeps its
        session, so linking it again resumes the conversation."""
        for other, entry in self.topics.items():
            if other != folder and entry.get("thread_id") == thread_id:
                entry["thread_id"] = None
        self.topics.setdefault(folder, {})["thread_id"] = thread_id
        self.save()

    def session(self, folder: str, key: str = "session_id") -> str | None:
        """The Claude session, or with key="codex_thread_id" the Codex thread."""
        return self.topics.get(folder, {}).get(key)

    def set_session(self, folder: str, session_id: str | None, key: str = "session_id") -> None:
        entry = self.topics.setdefault(folder, {})
        if entry.get(key) == session_id:
            return
        if session_id:
            entry[key] = session_id
        else:
            entry.pop(key, None)
        self.save()
