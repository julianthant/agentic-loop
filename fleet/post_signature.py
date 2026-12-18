import re

FLEET = "Posted by Fleet"
SIGNATURE = re.compile(r"\r?\n\r?\nPosted by (?:Fleet|[^\s()]+ \([a-z-]+\))[ \t]*\Z")


def posted_by(route, role):
    agent = (route or "").split("/", 1)[0]
    return f"Posted by {agent[:1].upper()}{agent[1:]} ({role})" if agent and role else FLEET


def lease_signature(lease):
    return posted_by(lease["session"]["route"], lease["role"]) if lease else FLEET


def unsigned(body):
    return SIGNATURE.sub("", body or "", count=1)


def signed(body, by):
    return f"{unsigned(body).rstrip()}\n\n{by}"


def same_post(posted, body):
    return unsigned(posted).strip() == body.strip()
