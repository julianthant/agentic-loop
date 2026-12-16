from dataclasses import dataclass, field

from .errors import StoreError


class LeaseExists(StoreError):
    pass


class LeaseNotFound(StoreError):
    pass


class SessionMismatch(StoreError):
    pass


class AccountAgentMismatch(SessionMismatch):
    pass


@dataclass(frozen=True)
class LeaseSession:
    dispatch: str
    terminal: str
    host: str
    account: str
    route: str
    tier: str

    @property
    def worker_identity(self):
        return self.host, self.terminal, self.dispatch


@dataclass(frozen=True)
class Lease:
    issue: int
    role: str
    repository: str
    stage: str
    commit: str | None
    session: LeaseSession
    restarts: int
    started_at: float
    updated_at: float
    prompted_at: float | None
    age_seconds: float
    spawned: list[dict] = field(default_factory=list)
    escalations: int = 0
    escalation_reason: str | None = None
    escalated_at: float | None = None
    tier_started_at: float | None = None
    coder_routes: list[str] = field(default_factory=list)
    harness: dict | None = None
    same_model_fallback: bool = False
    wake: dict | None = None

    @property
    def park_id(self):
        return ((self.harness or {}).get("step") or {}).get("id", "initial")

    @property
    def exited(self):
        return bool((self.harness or {}).get("confirmed_exit"))

    @property
    def coder_models(self):
        return {route.split("/")[1] for route in (self.session.route, *self.coder_routes)}

    @property
    def latest_coder_models(self):
        *history, last = self.coder_routes or [self.session.route]
        return {last.split("/")[1]} if last in history else None
