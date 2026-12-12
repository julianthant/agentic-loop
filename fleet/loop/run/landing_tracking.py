import re
from threading import Lock

from fleet.loop.issue import decision_issue
from fleet.loop.run.inputs import TrackingError

_FRESH = frozenset({"", "0", "False", "None"})
_REPEATS = {}
_READS = {}


def fresh_issue(tracking, repo, issue):
    with _READS.setdefault(repo, Lock()):
        return decision_issue(tracking, repo, issue)


def _retryable(error, no_base):
    text = str(error)
    stale = re.search(r"; stale ([^;]*); error ", text)
    return type(error) is TrackingError and text != no_base and (stale is None or stale[1] in _FRESH)


def retry_tracking(work, state, no_base):
    key = (state.repository, state.issue)
    try:
        work()
    except TrackingError as error:
        if not _retryable(error, no_base):
            _REPEATS.pop(key, None)
            raise
        mark = (state.state, state.head_sha, state.dispatch, state.updated_at, state.worktree, str(error))
        seen = _REPEATS.get(key)
        count = seen[1] + 1 if seen and seen[0] == mark else 1
        _REPEATS[key] = (mark, count)
        if count < 3:
            return
        raise
    _REPEATS.pop(key, None)
