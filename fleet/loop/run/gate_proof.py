import re

from fleet.loop.proof import posted
from fleet.loop.run.gates import gate_pending
from fleet.loop.run.metadata import configuration

PERSON_GATES = ("operator preview", "live dry run")


def words(name):
    return " ".join(re.split(r"[ -]+", name.strip().lower()))


def needs_person(gate, people):
    return words(gate) in {words(name) for name in people}


def gate_reason(gate, comments, head, people, same_tree):
    reason = gate_pending(gate, comments, head)
    if reason and not needs_person(gate, people) and posted(comments, gate, head, same_tree):
        return None
    return reason


def person_gates(project):
    return configuration(project).get("tickets", {}).get("person_gates", PERSON_GATES)


def tree_matcher(git, head):
    trees = {}

    def tree(commit):
        if commit not in trees:
            code, output = git.run("rev-parse", "--verify", "--quiet", f"{commit}^{{tree}}")
            trees[commit] = None if code else output.strip()
        return trees[commit]

    return lambda token: tree(token) is not None and tree(token) == tree(head)


def pending(project, git, gate, row, head):
    comments = row.get("comments") or []
    if not gate_pending(gate, comments, head):
        return None
    return gate_reason(gate, comments, head, person_gates(project), tree_matcher(git, head))
