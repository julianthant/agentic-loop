import os
import sys
from dataclasses import asdict
from time import time
from uuid import uuid4

from fleet.accounts.pick import LEASE_DEAD_AGE, pick_seat
from fleet.accounts.usage import check_accounts
from fleet.cli import promote, track
from fleet.cli.lease import _issue_number
from fleet.cli.review import SHA, lease, worktree
from fleet.cli.track import TrackingError, api, session_arguments
from fleet.config.machine import config_dir, load_machine
from fleet.config.project import ConfigError
from fleet.github.client import GitHub, GitHubError
from fleet.post_signature import lease_signature, unsigned
from fleet.loop.escalation import NEXT_TIER, escalations, trusted
from fleet.loop.issue import decision_issue
from fleet.loop.mail import send_leased_mail
from fleet.loop.run.actions import (Seat, launch_worker, saved_intent, stop_reserved_worker, worker_request,
                                    worker_start_key)
from fleet.loop.run.advisor import advisor_lock, advisor_paths, read_pending, release_advisor, save_pending
from fleet.loop.run.binding import require_run
from fleet.loop.run.briefs import session_lines
from fleet.loop.run.inputs import ticket_kind
from fleet.orca import Orca, OrcaError
from fleet.orca.advisor import git, prepare_checkout, remove_checkout, stop_advisor
from fleet.orca.worker_environment import lease_environment
from fleet.store import lease_occupied
from fleet.store.accounts import AccountsStore, AccountsStoreError

WAITING = 75


def add_parser(verbs, name):
    parser = verbs.add_parser(name, help="ask this ticket's next-tier advisor")
    if name == "escalate":
        parser.add_argument("issue", type=_issue_number, help="the ticket number")
        parser.set_defaults(commit=None)
    else:
        parser.add_argument("commit", nargs="?", help="the full SHA of the coder's current head")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--reason", help="one line: what the coder tried and why it is stuck")
    mode.add_argument("--done", action="store_true", help="release the advisor")
    db = os.environ.get("FLEET_DB") or None
    parser.add_argument("--db", default=db, required=db is None,
                        help="project database the advisor's lease update names (default: FLEET_DB)")
    session_arguments(parser, ("repo",) if name == "escalate" else ("repo", "issue"))
    parser.set_defaults(run_advise=run)


def run(args):
    owner = {"dispatch": os.environ.get("FLEET_DISPATCH_ID"), "terminal": os.environ.get("ORCA_TERMINAL_HANDLE")}
    if not all(owner.values()):
        return fail("FLEET_DISPATCH_ID and ORCA_TERMINAL_HANDLE must name this session")
    if not args.done:
        args.reason = args.reason.strip()
        if not args.reason or len(args.reason) > 1024 or len(args.reason.splitlines()) != 1 or "\x00" in args.reason:
            return fail("give a nonempty one-line --reason up to 1024 characters")
    try:
        with advisor_lock(args.repo, args.issue):
            return advise(args, owner)
    except (TrackingError, OrcaError, AccountsStoreError, ConfigError, GitHubError, OSError, ValueError) as error:
        return fail(str(error))


def advise(args, owner):
    repo, number = args.repo, args.issue
    where = {"repo": repo, "number": number}
    issue = {"leases": api("leases", **where)} if args.done else decision_issue(track, repo, number)
    leases = {row["role"]: row for row in issue.get("leases") or []}
    coder = leases.get("coder")
    if not coder or {key: coder["session"][key] for key in owner} != owner:
        return fail(f"this session does not hold the coder lease for #{number}")
    old = leases.get("advisor")
    if args.done:
        released = release(Orca(timeout=10), old, args.db, where)
        print(f"#{number} advisor released" if released else f"#{number} has no advisor")
        return 0
    if args.commit is None and args.verb == "escalate":
        args.commit = git(worktree(), "rev-parse", "--verify", "HEAD")
    if not args.commit or not SHA.fullmatch(args.commit):
        return fail("give the full 40-character head SHA and --reason, or --done")
    if promote.due(issue, coder, repo, args.commit):
        return promote.handoff(args, owner, issue, coder, locked=True)
    tier = NEXT_TIER.get(coder["session"]["tier"])
    if tier is None:
        return fail(f"#{number}'s coder has no next tier for advice")
    excluded_models = lease(coder).coder_models
    checkout, pending_file = advisor_paths(args.db, number)
    comments = trusted(issue.get("comments") or [])
    closing = old is not None and old["stage"] == "Releasing"
    round_no = next_round(comments, args.reason, args.commit, retry=old is not None and not closing)
    pending = read_pending(pending_file)
    if pending and not closing and (pending["commit"], pending["reason"]) != (args.commit, args.reason):
        return fail(f"rerun the pending Escalation {pending['round']} with its original head and reason first")
    replaced = pending and old and pending.get("session") == old["session"] and old["commit"] == pending["commit"]
    if replaced and not closing:
        pending_file.unlink()
        print(f"#{number} advisor · {old['session']['route'].split('/')[1]} started ({old['session']['dispatch']}): "
              f"{pending['url']}")
        return 0
    if (old and not closing and lease_occupied(old.get("harness"), old["updated_at"], time(), LEASE_DEAD_AGE)
            and old["session"]["route"].split("/")[1] not in excluded_models):
        pending_file.unlink(missing_ok=True)
        url = escalate(repo, number, comments, round_no, args.reason, args.commit, lease_signature(coder))
        record(where, owner, round_no, args.reason)
        def resolve_advisor():
            for row in api("leases", **where):
                if row["role"] == "advisor" and row["stage"] != "Releasing":
                    return row["session"]["dispatch"], row["session"]["terminal"]

        orca = Orca(timeout=10)
        message = send_leased_mail(resolve_advisor, lambda dispatch, terminal: orca.send_mail(
            to=terminal, kind="dispatch", subject=f"Follow-up from the coder for #{number}",
            body=question(round_no, args.reason, args.commit, url),
            request=f"fleet:{repo}#{number}:advisor:{dispatch}:round:{round_no}",
        ))
        if message is None:
            return fail(f"#{number} has no current advisor lease for the follow-up")
        print(f"#{number} advisor asked again: {url}")
        return 0
    if closing:
        release(Orca(timeout=10), old, args.db, where)
        old = None
    pending = read_pending(pending_file)
    if pending and (pending["commit"], pending["reason"]) != (args.commit, args.reason):
        return fail(f"rerun the pending Escalation {pending['round']} with its original head and reason first")
    machine = load_machine()
    store = AccountsStore(config_dir() / "accounts.sqlite3")
    session = pending and pending.get("session")
    if session and session["route"].split("/")[1] in excluded_models:
        if not stop_reserved_worker(Orca(timeout=10), store, pending["key"], session["dispatch"], session["terminal"]):
            return fail("Orca has not confirmed the excluded advisor stopped, so its seat stays held; retry later")
        session = None
        del pending["session"]
        pending["key"] = advisor_key(repo, number)
        save_pending(pending_file, pending)
    if not session:
        seat = advisor_seat(store, machine, tier, issue, coder["session"]["host"], pending, excluded_models)
        if seat is None:
            return WAITING
        if not pending:
            pending = {"key": advisor_key(repo, number), "round": round_no,
                       "reason": args.reason, "commit": args.commit}
        if old and pending.get("retired") != old["session"]:
            stop_advisor(Orca(timeout=10), old["session"]["dispatch"], old["session"]["terminal"],
                         owner=(args.db, number, "advisor"))
            pending["retired"] = old["session"]
        save_pending(pending_file, pending)
        if old and not saved_intent(store, pending["key"]):
            remove_checkout(checkout)
        if "url" not in pending:
            pending["url"] = escalate(repo, number, comments, pending["round"], args.reason, args.commit,
                                      lease_signature(coder))
            save_pending(pending_file, pending)
        record(where, owner, pending["round"], args.reason)
        prepare_checkout(worktree(), checkout, args.commit)
        started = launch_worker(
            Orca(environment="local", timeout=60), store, machine, seat, run=require_run(store), worktree=str(checkout),
            brief=brief(repo, number, args.db, pending), title=f"#{number} advisor", request=pending["key"],
            excluded_models=excluded_models, environment=lease_environment(repo, number, "advisor", args.db),
        )
        session = pending["session"] = asdict(started)
        save_pending(pending_file, pending)
    started_log = {"kind": "started", "text": f"Escalation {pending['round']}"}
    if old:
        outgoing = {key: old["session"][key] for key in ("dispatch", "terminal")}
        api("leases", {"action": "replace", "role": "advisor", **outgoing, "session": session, "spawned_by": owner,
                       "stage": "Advising", "commit": args.commit, "log": started_log}, **where)
    else:
        api("leases", {"action": "open", "role": "advisor", "stage": "Advising", "commit": args.commit,
                       "session": session, "spawned_by": owner, "log": started_log}, **where)
    pending_file.unlink()
    print(f"#{number} advisor · {session['route'].split('/')[1]} started ({session['dispatch']}): {pending['url']}")
    return 0


def advisor_key(repo, number):
    return f"fleet:{repo}#{number}:advisor:{uuid4().hex}"


def advisor_seat(store, machine, tier, issue, host, pending, excluded_models):
    if pending:
        requested = worker_request(store, pending["key"])
        saved = store.check_state(worker_start_key(requested))["result"]
        if saved:
            if saved["route"].split("/")[1] in excluded_models:
                print(f"waiting: reserved advisor route {saved['route']} uses a model that held the coder lease")
                return None
            return Seat(saved["host"], saved["account"], saved["route"], saved["tier"])
    check_accounts(store, machine)
    now = time()
    seat = pick_seat(
        tier, ticket_kind(issue.get("body")), "advisor", machine["tiers"], store.list_accounts(now=now),
        [lease(row) for p in api("projects") for row in api("leases", repo=p["repository"])], now=now,
        limits=machine["limits"], host=host, excluded_models=excluded_models,
    )
    if seat.route is None:
        print("waiting: no free advisor seat; run fleet escalate again at your next lease renewal: "
              + "; ".join(seat.wait_reasons))
        return None
    return Seat(seat.account.host, seat.account.account, seat.route, tier)


def release(orca, advisor, db, where):
    def write(current, action, **fields):
        api("leases", {"action": action, "role": "advisor", "dispatch": current.session.dispatch,
                       "terminal": current.session.terminal, **fields}, **where)
        return True

    return release_advisor(orca, db, where["number"], lease(advisor) if advisor else None,
                           mark=lambda row: write(row, "stage", stage="Releasing", commit=row.commit),
                           delete=lambda row: write(row, "delete", log={"kind": "ended", "text": ""}))


def record(where, owner, number, reason):
    api("leases", {"action": "escalate", "role": "coder", "number": number, "reason": reason, **owner}, **where)


def escalation_body(round_no, reason, commit):
    return f"Escalation {round_no}: {reason}\nHead: {commit}"


def next_round(comments, reason, commit, *, retry):
    asked = escalations(comments)
    latest = max(asked, default=0)
    if retry and latest and unsigned(asked[latest]["body"]) == escalation_body(latest, reason, commit):
        if not any(row["body"].split("\n", 1)[0] == f"Diagnosis: round {latest}" for row in comments):
            return latest
    return latest + 1


def escalate(repo, number, comments, round_no, reason, commit, by):
    body = escalation_body(round_no, reason, commit)
    if posted := escalations(comments).get(round_no):
        if unsigned(posted["body"]) != body:
            raise TrackingError(f"Escalation {round_no} already names a different request")
        return posted["html_url"]
    return GitHub().comment(repo, number, body, by=by)


def question(round_no, reason, commit, url):
    return (f"Escalation {round_no}: {reason} ({url})\nRead the diff and CI for head {commit}. "
            f"Answer with fleet verdict DIAGNOSIS --round {round_no} --body-file <findings file>.")


def brief(repo, number, db, pending):
    return "\n".join([
        f"Advise the coder of {repo}#{number}: answer each Escalation with a Diagnosis until it releases you.",
        "Role: load the reviewer skill, but diagnose instead of reviewing.",
        f"You are the advisor for {repo}#{number}, in a detached checkout of the coder's head. "
        "Edit, commit, push, review and merge nothing: the coder writes every fix.",
        question(pending["round"], pending["reason"], pending["commit"], pending["url"]),
        "Read the issue, its REVIEW VERDICT: FIX comments, every Escalation and Diagnosis comment so far, the "
        "failing CI (`gh pr checks`), the diff against the base and the coder's handoff and progress files, then "
        "find the root cause.",
        *session_lines(),
        "Write the cause, the fix plan and the tests that must fail first, then run: "
        "fleet verdict DIAGNOSIS with the request's --round. It posts a comment that starts `Diagnosis:` and "
        "tells the coder. Then end your turn and stay available: follow-ups reach you as messages, each answered "
        "the same way, and you keep answering lease prompts with fleet lease update until the coder releases you.",
    ])


def fail(message):
    print(f"fleet escalate: {message}", file=sys.stderr)
    return 1
