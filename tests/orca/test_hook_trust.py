import tomllib
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fleet.orca import Orca
from fleet.orca.hook_trust import sync_hook_trust
from tests.orca.support import Runner, ok

PONY = 'ponytail@ponytail:hooks/h.json:session_start:0:0'
OTHER = 'ponytail@ponytail:hooks/h.json:subagent_start:0:0'
UNTRUSTED = 'extra@x:hooks/h.json:session_start:0:0'
NEW = "sha256:new"
OLD = "sha256:old"

OPERATOR = f'''model = "operator"

[hooks.state."{PONY}"]
trusted_hash = "sha256:a"
trusted_content_hash = "{NEW}"
enabled = true

[hooks.state."{OTHER}"]
trusted_hash = "sha256:operator-changed"
trusted_content_hash = "{NEW}"

[hooks.state."{UNTRUSTED}"]
enabled = true
'''

ACCOUNT = f'''model = "account"   # keep

[hooks.state."{PONY}"]
trusted_hash = "sha256:a"
trusted_content_hash = "{OLD}"

[hooks.state."{OTHER}"]
trusted_hash = "sha256:account-own"
trusted_content_hash = "{OLD}"

[hooks.state."{UNTRUSTED}"]
trusted_hash = "sha256:u"
trusted_content_hash = "{OLD}"

[projects."/w"]
trust_level = "trusted"
'''


class HookTrustTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.operator, self.account = root / "operator.toml", root / "account" / "config.toml"
        self.account.parent.mkdir()
        self.operator.write_text(OPERATOR)
        self.account.write_text(ACCOUNT)

    def test_a_stale_content_hash_for_a_hook_the_operator_trusts_is_updated_with_a_backup(self):
        self.assertEqual(sync_hook_trust(self.operator, self.account), [PONY])
        state = tomllib.loads(self.account.read_text())["hooks"]["state"]
        self.assertEqual((state[PONY]["trusted_content_hash"], state[PONY]["enabled"]), (NEW, True))
        self.assertEqual((self.account.parent / "config.toml.fleet-hook-trust.bak").read_text(), ACCOUNT)

    def test_a_hook_the_operator_does_not_trust_is_never_changed_or_added(self):
        sync_hook_trust(self.operator, self.account)
        state = tomllib.loads(self.account.read_text())["hooks"]["state"]
        self.assertEqual(state[OTHER]["trusted_content_hash"], OLD)
        self.assertEqual(state[UNTRUSTED]["trusted_content_hash"], OLD)
        self.operator.write_text(OPERATOR + f'\n[hooks.state."absent@x:h:session_start:0:0"]\ntrusted_hash = "sha256:z"\n')
        sync_hook_trust(self.operator, self.account)
        self.assertNotIn("absent@x:h:session_start:0:0", tomllib.loads(self.account.read_text())["hooks"]["state"])

    def test_every_other_line_is_byte_identical(self):
        sync_hook_trust(self.operator, self.account)
        before, after = ACCOUNT.splitlines(), self.account.read_text().splitlines()
        index = before.index(f'trusted_content_hash = "{OLD}"')
        self.assertEqual(after[:index] + after[index + 2:], before[:index] + before[index + 1:])
        self.assertEqual(after[index:index + 2], [f'trusted_content_hash = "{NEW}"', "enabled = true"])

    def test_a_synced_home_is_left_alone_and_makes_no_backup(self):
        sync_hook_trust(self.operator, self.account)
        self.assertEqual(sync_hook_trust(self.operator, self.account), [])
        self.assertEqual(len(list(self.account.parent.iterdir())), 2)

    def test_missing_or_broken_files_change_nothing(self):
        self.account.write_text("not = [toml")
        self.assertEqual(sync_hook_trust(self.operator, self.account), [])
        self.assertEqual(sync_hook_trust(self.operator, self.account.with_name("none.toml")), [])


class LaunchTest(unittest.TestCase):
    def start(self, agent, account, **target):
        calls = []
        with patch("fleet.orca.adapter.sync_hook_trust", lambda *paths: calls.append(paths)):
            try:
                Orca(Runner(ok({agent: {"activeAccountId": account}}), ok({})), **target).start_worker(
                    worktree="/w", agent=agent, model="m", effort=None, brief="b", title="t",
                    request="k", run="run_1", account=account)
            except Exception:
                pass
        return calls

    def test_only_a_local_codex_account_start_syncs_hook_trust(self):
        self.assertEqual(len(self.start("codex", "acct")), 1)
        self.assertEqual(self.start("claude", "acct"), [])
        self.assertEqual(self.start("codex", "system"), [])
