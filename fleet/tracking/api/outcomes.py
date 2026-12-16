import re
from time import time

from fleet.store import open_project
from fleet.store.outcomes import closed_outcomes

from .state import APIError

WINDOW = 30 * 24 * 60 * 60


def read_outcomes(tracking, repo, since):
    if since is not None and not re.fullmatch(r"0|[1-9][0-9]{0,17}", since):
        raise APIError(400, "Since must be a nonnegative integer")
    project = tracking.project(repo)
    with open_project(project.database) as store:
        return {"outcomes": closed_outcomes(store, repo, time() - WINDOW if since is None else int(since))}
