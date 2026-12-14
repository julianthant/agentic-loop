from urllib.parse import quote

from fleet.github.client import GitHubError
from fleet.github.tickets import ensure_label


def update_labels(github, repo, number, add, remove):
    path = f"repos/{repo}/issues/{number}"
    current = {label["name"] for label in github.rest("GET", path)["labels"]}
    if "later" in remove and "held" not in current and ("later" not in current or "held" not in add):
        raise GitHubError(f"#{number} hold changed during migration, refresh tracking and retry")
    missing = sorted(add - current)
    if missing:
        for name in missing:
            ensure_label(github, repo, name)
        reply = github.rest("POST", path + "/labels", {"labels": missing}, response_type=list)
        if not set(missing) <= {label["name"] for label in reply}:
            raise GitHubError(f"GitHub did not confirm labels on #{number}")
    removed = sorted(remove & current)
    for name in removed:
        reply = github.rest("DELETE", f"{path}/labels/{quote(name, safe='')}", response_type=list)
        if any(label["name"] == name for label in reply):
            raise GitHubError(f"GitHub did not remove {name} from #{number}")
    return set(missing), set(removed)
