"""Run one account availability refresh."""

import sys

from fleet.accounts.usage import check_accounts
from fleet.config.machine import config_dir, load_machine
from fleet.config.project import ConfigError
from fleet.store.accounts import AccountsStore, AccountsStoreError


def add_parser(verbs):
    accounts = verbs.add_parser("accounts", help="read account availability")
    commands = accounts.add_subparsers(dest="action", required=True)
    commands.add_parser("check", help="refresh configured account usage once").set_defaults(
        run_accounts=check
    )


def check(_args):
    try:
        machine = load_machine()
        directory = config_dir()
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        check_accounts(AccountsStore(directory / "accounts.sqlite3"), machine)
    except (ConfigError, OSError, AccountsStoreError):
        print("fleet accounts check: could not load configuration or write the account store",
              file=sys.stderr)
        return 1
    return 0
