from uuid import uuid4

from fleet.loop.run import batch_admission
from fleet.loop.run.settlement import fresh_head
from fleet.store.authors import COMMIT


def proceed(loop, project, store, batch):
    """Start the next saved half on the latest base in the same slot, or free the slot."""
    pending, members, base = batch["pending_halves"], [], None
    try:
        if pending:
            base = fresh_head(project.repository, project.base_branch)
            if not COMMIT.fullmatch(base or ""):
                return hold(store, batch)
        while pending and not members:
            half, *pending = pending
            for member in half:
                if problem := batch_admission.member_problem(loop, project, store, base, member):
                    loop.log(f"{project.repository} PR #{member['pull']} left its saved half: {problem}")
                else:
                    members.append(member)
    except batch_admission.UNAVAILABLE:
        return hold(store, batch)
    store.next_half(batch, base, members, pending, uuid4().hex)


def hold(store, batch):
    reasons = ["Evidence for the next saved half is unavailable."]
    if batch["blockers"] != reasons:
        store.update_batch(batch, blockers=reasons)
