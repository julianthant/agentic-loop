from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fleet.cli import main
from fleet.store.accounts import AccountsStore


class AccountsCommandTest(TestCase):
    def test_check_publishes_one_pass_in_the_machine_config_directory(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {"FLEET_CONFIG_DIR": directory}):
            self.assertEqual(0, main(["accounts", "check"]))
            store = AccountsStore(Path(directory) / "accounts.sqlite3")
            self.assertIsNotNone(store.last_checked_at())
            self.assertEqual([], store.list_accounts())
