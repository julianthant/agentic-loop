from dataclasses import dataclass


@dataclass(frozen=True)
class TicketRound:
    repository: str
    issue: int
    state: str
    head_sha: str | None
    branch: str
    worktree: str
    ci_rounds: int
    tier: str
    updated_at: float
    host: str
    dispatch: str
    terminal: str
    blocked: str | None
    notes: str | None
    fix_rounds: int = 0
    coder_route: str | None = None
    source: str | None = None
    reviewed_sha: str | None = None
    landing_base: str | None = None
    failure: str | None = None
    resume_rounds: int = 0

    @property
    def key(self):
        return self.repository, self.issue
