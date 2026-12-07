from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

from fleet.orca.custody import host_lock, remember_selection, restore_selection


class AccountCustodyTest(TestCase):
    def test_the_next_launcher_restores_a_selection_left_by_an_interrupted_launcher(self):
        home = Path(self.enterContext(TemporaryDirectory()))
        select = Mock()
        with patch("fleet.orca.custody.Path.home", return_value=home):
            with host_lock("account-launch") as lock:
                remember_selection(lock, "codex", "previous")
            with host_lock("account-launch") as lock:
                restore_selection(lock, select)
            with host_lock("account-launch") as lock:
                restore_selection(lock, select)
        select.assert_called_once_with("codex", "previous")
