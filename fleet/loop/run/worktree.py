from dataclasses import dataclass
from pathlib import Path

from fleet.store import open_project


@dataclass
class NewWorktree:
    create: object
    database: Path
    issue: int
    host: str
    path: str | None = None
    created: str | None = None

    def resolve(self):
        if self.path is None:
            self.path = self.create(on_create=self.record_created, on_receipt=self.note_receipt)
        return self.path

    def record_created(self, path):
        self.created = path

    def note_receipt(self, path, branch, head):
        with open_project(self.database) as store:
            store.own_worktree(self.issue, self.host, path, branch, head)
