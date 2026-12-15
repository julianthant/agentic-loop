from urllib.parse import quote

from fleet.github.client import GitHubError


def ensure_label(github, repo, name):
    try:
        github.rest("GET", f"repos/{repo}/labels/{quote(name, safe='')}")
    except GitHubError:
        github.rest("POST", f"repos/{repo}/labels", {"name": name, "color": "d73a4a"})


def add_labels(github, repo, number, names, *, ensure=True):
    missing = sorted(names)
    if not missing:
        return set()
    for name in missing if ensure else ():
        ensure_label(github, repo, name)
    reply = github.rest("POST", f"repos/{repo}/issues/{number}/labels", {"labels": missing}, response_type=list)
    if not set(missing) <= {label["name"] for label in reply}:
        raise GitHubError(f"GitHub did not confirm labels on #{number}")
    return set(missing)


def update_labels(github, repo, number, add, remove):
    path = f"repos/{repo}/issues/{number}"
    current = {label["name"] for label in github.rest("GET", path)["labels"]}
    if "later" in remove and "held" not in current and ("later" not in current or "held" not in add):
        raise GitHubError(f"#{number} hold changed during migration, refresh tracking and retry")
    added = add_labels(github, repo, number, add - current)
    removed = sorted(remove & current)
    for name in removed:
        reply = github.rest("DELETE", f"{path}/labels/{quote(name, safe='')}", response_type=list)
        if any(label["name"] == name for label in reply):
            raise GitHubError(f"GitHub did not remove {name} from #{number}")
    return added, set(removed)
