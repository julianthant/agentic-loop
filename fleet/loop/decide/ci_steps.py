import re

SETUP_STEP = re.compile(
    r"Set up job|Complete job|Install lint tool|Run npm ci|"
    r"(?:Post )?Run actions/(?:checkout|setup-node|setup-python)@[\w./-]+"
)


def before_check(step):
    return isinstance(step, dict) and (
        step.get("conclusion") == "skipped"
        or (step.get("status") in ("pending", "queued") and not step.get("started_at") and not step.get("conclusion"))
        or (isinstance(step.get("name"), str) and SETUP_STEP.fullmatch(step["name"]) is not None)
    )
