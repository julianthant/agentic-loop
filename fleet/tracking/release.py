def release_heads(pulls, branches):
    heads = {}
    for number, pull in pulls.items():
        if pull.get("state") != "open" or not isinstance(pull.get("head"), dict):
            continue
        base = pull["base"].get("ref") if isinstance(pull.get("base"), dict) else None
        sha = pull["head"].get("sha")
        if isinstance(base, str) and base in branches and isinstance(sha, str) and sha:
            heads[number] = base, sha
    return heads


def matching_pulls(run, heads):
    for pull in run.get("pull_requests") or ():
        if not isinstance(pull, dict) or type(pull.get("number")) is not int:
            continue
        base = pull["base"].get("ref") if isinstance(pull.get("base"), dict) else None
        if heads.get(pull["number"]) == (base, run.get("head_sha")):
            yield pull["number"], base
