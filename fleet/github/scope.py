def path_problem(owned, tickets, named, changes):
    listed = tickets.get("name_in_pr_body", [])
    problems = []
    if owned is not None:
        allowed = owned + tickets.get("always_allowed", [])
        outside = unnamed(named, changes([".", *(f":(exclude,glob){spec}" for spec in allowed)]))
        if outside:
            problems.append(f"changed paths outside the ticket's Owned paths: {', '.join(outside)}. "
                            "Revert each, or name it in pr-body.md with the reason it had to change")
    if listed and (missing := unnamed(named, changes([f":(glob){spec}" for spec in listed]))):
        problems.append(f"pr-body.md must name each changed {', '.join(missing)}, with what changed in it")
    return "; ".join(problems) or None


def unnamed(named, paths):
    return [path for path in paths if path not in named]
