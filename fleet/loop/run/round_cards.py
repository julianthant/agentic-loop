from fleet.loop.decide import held_or_nonwork
from fleet.loop.issue import decision_issue
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.inputs import read_ticket
from fleet.store import open_project


def card_updates(ticket, info, lease):
    fields = (("stage", ticket.agent_state, lease.stage), ("agent", info.agent, lease.session.route))
    return [(field, expected) for field, current, expected in fields if current != expected]


def reconcile_card(tracking, project, issue, session):
    repo = project.repository
    with advisor_lock(repo, issue):
        ticket, info = read_ticket(decision_issue(tracking, repo, issue))
        if not ticket.open or held_or_nonwork(ticket):
            return
        with open_project(project.database) as store:
            state = store.ticket_round(repo, issue)
            if state is None or state.state != "coding":
                return
            lease = next((row for row in store.list_leases()
                          if row.issue == issue and row.role == "coder" and row.session == session), None)
        if lease is not None:
            for field, value in card_updates(ticket, info, lease):
                tracking.write_card(repo, issue, field, value)
