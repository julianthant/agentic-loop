from threading import Event, Timer
from unittest.mock import patch

from fleet.loop.run import Loop

from .support import LoopCase


class MailJoinTest(LoopCase):
    def setUp(self):
        super().setUp()
        self.events, self.release = [], Event()
        self.addCleanup(self.release.set)
        self.addCleanup(self.jobs.wait, 5)
        self.patch_mail()
        original = Loop._check_project

        def recovering(loop, *args, **kwargs):
            self.events.append("recovery")
            return original(loop, *args, **kwargs)

        patcher = patch.object(Loop, "_check_project", recovering)
        patcher.start()
        self.addCleanup(patcher.stop)

    def patch_mail(self):
        def mail_job(*_):
            def poll():
                self.events.append("mail started")
                self.release.wait(5)
                self.events.append("mail finished")
            return poll

        patcher = patch("fleet.loop.run.mail_job", mail_job)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_round_recovery_waits_for_the_mail_job_to_finish(self):
        timer = Timer(0.2, self.release.set)
        timer.start()
        self.addCleanup(timer.cancel)
        self.loop.check()
        self.assertEqual(self.events, ["mail started", "mail finished", "recovery"])

    def test_round_recovery_runs_after_the_timeout_while_the_mail_job_is_still_running(self):
        with patch("fleet.loop.run.MAIL_JOIN", 0.05):
            self.loop.check()
        self.assertEqual(self.events, ["mail started", "recovery"])
        self.assertEqual(self.jobs.state(("mail",)), "running")
        self.release.set()
        self.jobs.wait(5)
        self.assertEqual(self.events, ["mail started", "recovery", "mail finished"])
