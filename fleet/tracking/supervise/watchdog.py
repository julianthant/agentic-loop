import faulthandler
import os
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

BOUND = 10
INTERVAL = 10
MISSES = 3


def status_probe(url, token, bound):
    headers = {"Authorization": f"Bearer {token}"} if token else {}

    def probe():
        try:
            with urlopen(Request(url, headers=headers), timeout=bound) as response:
                response.read()
        except HTTPError:
            return True
        except (OSError, ValueError):
            return False
        return True
    return probe


class Watchdog:
    def __init__(self, probe, *, interval=INTERVAL, bound=BOUND, misses=MISSES, log=None, exit=os._exit,
                 backstop=True):
        self.probe, self.interval, self.misses, self.exit = probe, interval, misses, exit
        self.log = sys.stderr if log is None else log
        self.backstop = misses * (interval + bound) + interval if backstop is True else backstop

    def run(self, stop):
        missed = 0
        try:
            while True:
                self.arm()
                if stop.wait(self.interval):
                    return
                if self.probe():
                    missed = 0
                    continue
                missed += 1
                self.say(f"fleet serve: /api/status did not answer ({missed} of {self.misses})")
                if missed >= self.misses:
                    self.say("fleet serve: tracking is hung; dumping stacks and exiting for launchd to restart it")
                    try:
                        faulthandler.dump_traceback(file=self.log, all_threads=True)
                    except (OSError, ValueError) as error:
                        self.say(f"fleet serve: could not dump thread stacks: {error}")
                    self.exit(1)
                    return
        finally:
            if self.backstop is not None:
                faulthandler.cancel_dump_traceback_later()

    def arm(self):
        if self.backstop is None:
            return
        try:
            faulthandler.dump_traceback_later(self.backstop, exit=True, file=self.log)
        except (OSError, ValueError) as error:
            self.say(f"fleet serve: the watchdog backstop is off: {error}")
            self.backstop = None

    def say(self, message):
        print(message, file=self.log, flush=True)
