import re

_SUBJECT = re.compile(r"#(\d+)\b")


def ticket_of(decision):
    repository, seat, _ = decision.sender.partition("#")
    if decision.kind == "stuck" and not seat:
        return None
    match = _SUBJECT.match(decision.subject)
    if not match or repository.count("/") != 1:
        return None
    return repository, int(match[1])
