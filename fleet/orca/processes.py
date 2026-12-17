"""Count local Fleet entry points without exposing process arguments."""

import os
import re
import subprocess
from collections import Counter


COMMAND = re.compile(r"^(?:(?:\S*/)?python[\d.]*\s+)?(?:\S*/)?fleet\s+(serve|loop)(?:\s|$)", re.I)


def counts():
    try:
        rows = subprocess.run(["ps", "-ww", "-U", str(os.getuid()), "-o", "args="],
                              capture_output=True, text=True, errors="replace", check=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return None
    return Counter(match[1] for line in rows.stdout.splitlines() if (match := COMMAND.match(line.strip())))
