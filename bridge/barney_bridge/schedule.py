"""Scheduled turns, kept in <home>/schedule.json.

    {"jobs": [{"id": "a1b2c3", "folder": "Store", "at": "2026-10-22T09:00:00+00:00",
               "prompt": "...", "created": "2026-10-20T03:10:00+00:00"}]}

A job runs once. At its time, the bridge sends its prompt to the folder's
topic as if the user had written it. A job that came due while the bridge was
down runs at the next start.
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime, timezone
from pathlib import Path


def parse_time(value: str) -> datetime:
    """An ISO 8601 time with a UTC offset, for example 2026-10-22T09:00:00-04:00."""
    when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if when.tzinfo is None:
        raise ValueError("Give the time with a UTC offset, for example 2026-10-22T09:00:00-04:00.")
    return when.astimezone(timezone.utc)


class Schedule:
    def __init__(self, path: Path):
        self.path = path
        self.jobs: list[dict] = []
        if path.exists():
            self.jobs = json.loads(path.read_text(encoding="utf-8")).get("jobs", [])

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"jobs": self.jobs}, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self.path)

    def add(self, folder: str, at: datetime, prompt: str) -> dict:
        job = {
            "id": secrets.token_hex(3),
            "folder": folder,
            "at": at.astimezone(timezone.utc).isoformat(timespec="seconds"),
            "prompt": prompt,
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        self.jobs.append(job)
        self.jobs.sort(key=lambda j: j["at"])
        self.save()
        return job

    def for_folder(self, folder: str) -> list[dict]:
        return [job for job in self.jobs if job["folder"] == folder]

    def cancel(self, folder: str, job_id: str) -> bool:
        kept = [job for job in self.jobs if not (job["folder"] == folder and job["id"] == job_id)]
        if len(kept) == len(self.jobs):
            return False
        self.jobs = kept
        self.save()
        return True

    def take_due(self, now: datetime | None = None) -> list[dict]:
        """Remove and return the jobs that are due. They are removed first, so
        a crash cannot run a job twice."""
        now = now or datetime.now(timezone.utc)
        due = [job for job in self.jobs if parse_time(job["at"]) <= now]
        if due:
            self.jobs = [job for job in self.jobs if job not in due]
            self.save()
        return due
