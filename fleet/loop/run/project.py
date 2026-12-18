from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Project:
    repository: str
    root: Path
    database: Path
    base_branch: str
    hosts: dict
    work_dir: str | None = None
    landing: dict | None = None
    landing_revision: int | None = None
    auto_select: bool = True
    ui_review: bool = True
