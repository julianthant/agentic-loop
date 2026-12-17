import re

from fleet.github.tickets import task_branch_problem


def numbered_branch(branch):
    return bool(re.fullmatch(r"(?:feat|fix|refactor|test|chore)/[1-9][0-9]*-[a-z0-9]+(?:-[a-z0-9]+)*", branch))


def worker_branch_problem(branch):
    if not numbered_branch(branch):
        return task_branch_problem(branch)
