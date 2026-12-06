"""Read which provider profile an agent process runs on, from the environment Orca gave it."""

import json
from pathlib import PurePath
from time import sleep

# Only print Claude's config directories for the terminal Orca just started.
PROBE = """import ctypes, ctypes.util, json, os, subprocess, sys
mark, name = ('ORCA_TERMINAL_HANDLE=' + sys.argv[1]).encode(), b'CLAUDE_CONFIG_DIR='
def linux(pid):
    with open('/proc/%d/cmdline' % pid, 'rb') as file:
        exe = file.read().split(b'\\0', 1)[0]
    if os.path.basename(exe) != b'claude':
        return []
    with open('/proc/%d/environ' % pid, 'rb') as file:
        return file.read().split(b'\\0')
def darwin(pid):
    libc = ctypes.CDLL(ctypes.util.find_library('c'))
    mib, size = (ctypes.c_int * 3)(1, 49, pid), ctypes.c_size_t(0)
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0):
        return []
    buffer = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0):
        return []
    raw = buffer.raw[:size.value]
    words = [word for word in raw[4:].split(b'\\0') if word]
    if len(words) < 2 or os.path.basename(words[1]) != b'claude':
        return []
    return words[1 + int.from_bytes(raw[:4], sys.byteorder):]
if sys.platform == 'darwin':
    pids, read = subprocess.run(['ps', '-ax', '-o', 'pid='], capture_output=True, text=True).stdout.split(), darwin
else:
    pids, read = [entry for entry in os.listdir('/proc') if entry.isdigit()], linux
found = set()
for pid in pids:
    try:
        words = read(int(pid))
    except (OSError, ValueError):
        continue
    if mark in words:
        found.update(word[len(name):].decode(errors='replace') for word in words if word.startswith(name))
print(json.dumps(sorted(found)))
"""


def read_profiles(output):
    """The profile directories the probe printed, or None when its output is not a list of strings."""
    try:
        profiles = json.loads(output.strip().splitlines()[-1]) if output.strip() else None
    except ValueError:
        return None
    return profiles if isinstance(profiles, list) and all(isinstance(p, str) for p in profiles) else None


def profile_account(entry, profile):
    """The Orca account id whose home is profile, from one agent's account listing; else None."""
    path = PurePath(profile)
    for account in entry.get("accounts") or []:
        if account.get("home") and PurePath(account["home"]) == path:
            return account.get("id")
        if path.name == "home" and path.parent.name == account.get("id"):
            return account["id"]
    return None


def probe_account(entry, profiles):
    """The one account the probed profiles belong to; "unlisted" for an unknown profile or for several."""
    accounts = {profile_account(entry, profile) or "unlisted" for profile in profiles}
    return accounts.pop() if len(accounts) == 1 else "unlisted"


def claude_account(orca, terminal):
    """Read Claude's account on Orca's host, waiting briefly for its process to appear."""
    argv = ["python3", "-c", PROBE, terminal]
    for attempt in range(5):
        if attempt:
            sleep(1)
        if orca.environment in (None, "local"):
            code, output, *_ = orca.runner(argv, orca.timeout)
        else:
            code, output = orca.terminal_output(argv, orca.timeout)
        profiles = read_profiles(output) if code == 0 else None
        if profiles:
            return probe_account(orca.call("account", "list").get("claude") or {}, profiles)
    return None
