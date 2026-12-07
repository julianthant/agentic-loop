from threading import Lock
from uuid import uuid4

from fleet.store import Decision, DecisionsStore


class MainPulls:
    def __init__(self, pull, path, clock, submit):
        self.pull, self.path, self.clock, self.submit = pull, path, clock, submit
        self._states, self._blockers, self._taken, self._lock = {}, {}, {}, Lock()

    def check(self, project):
        with self._lock:
            done = list(self._states.get(project.repository, []))
        self._taken[project.repository] = len(done)
        self.submit((project.repository, "pull"), lambda: self._work(project))
        return [{"repository": project.repository, "issue": 0, "role": "loop", "kind": "pull", "state": state}
                for state in done if state.startswith(("skipped", "failed"))]

    def _work(self, project):
        outcome = self.pull(project.root, project.base_branch)
        state, repo = outcome.state, project.repository
        with self._lock:
            self._states.setdefault(repo, []).append(state)
        previous = self._blockers.pop(repo, None)
        decisions = DecisionsStore(self.path)
        if state in ("fast-forwarded", "up to date"):
            decisions.sync_pull(repo)
        elif outcome.behind:
            self._blockers[repo] = state
            if state == previous:
                decisions.sync_pull(repo, Decision(str(uuid4()), "pull", repo,
                                                   f"Main checkout behind origin/{project.base_branch}",
                                                   state, self.clock()))

    def forget_reported(self):
        with self._lock:
            for repository, count in self._taken.items():
                del self._states.get(repository, [])[:count]
