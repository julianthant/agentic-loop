import os
from hashlib import sha256
from hmac import compare_digest

from fleet.cli.lease import _issue_number
from fleet.cli.start import Refused, add_common
from fleet.cli.track import _text
from fleet.loop.run.force_land import force_land
from fleet.store import open_project


def add_parser(verbs):
    parser = verbs.add_parser("force-land", help="operator: admin-merge one ticket at its recorded head")
    parser.add_argument("issue", type=_issue_number)
    parser.add_argument("--reason", required=True, type=_text, help="public reason for bypassing required checks")
    add_common(parser, run)


def require_operator(store):
    token = os.environ.get("FLEET_OPERATOR_TOKEN", "")
    digest = store.operator_digest()
    if (not token.strip() or token == os.environ.get("FLEET_API_TOKEN")
            or not compare_digest(sha256(token.encode()).hexdigest().encode(), digest.encode())):
        raise Refused("a separate operator token matching the tracking service is required")


def run(args, controls):
    with open_project(controls.project.database) as store:
        require_operator(store)
    orcas = {host: controls.orca(host) for host in controls.project.hosts}
    return force_land(controls.project, controls.tracking, orcas, args.issue, args.reason)
