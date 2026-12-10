"""Carry the operator's Codex hook trust into an account's Codex home before a launch."""

import json
import os
import re
import shutil
import tomllib
from pathlib import Path

SYNCED = ("trusted_content_hash", "enabled")
HEADER = re.compile(r"^\s*\[")


def operator_config():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "config.toml"


def account_config(account):
    base = os.environ.get("ORCA_USER_DATA_PATH") or Path.home() / "Library/Application Support/orca"
    return Path(base) / "codex-accounts" / account / "home" / "config.toml"


def hook_state(text):
    try:
        state = tomllib.loads(text).get("hooks", {}).get("state", {})
    except tomllib.TOMLDecodeError:
        return {}
    return {key: value for key, value in state.items() if isinstance(value, dict)}


def value_line(name, value):
    return f"{name} = {json.dumps(value)}\n"


def section_edit(lines, key, wanted):
    header = f"[hooks.state.{json.dumps(key, ensure_ascii=False)}]"
    start = next((i for i, line in enumerate(lines) if line.strip() == header), None)
    if start is None:
        return False
    end = next((i for i in range(start + 1, len(lines)) if HEADER.match(lines[i])), len(lines))
    if not lines[end - 1].endswith("\n"):
        lines[end - 1] += "\n"
    for name, value in wanted.items():
        line = value_line(name, value)
        found = next((i for i in range(start + 1, end) if re.match(rf"\s*{name}\s*=", lines[i])), None)
        if found is not None:
            lines[found] = line
            continue
        tail = end
        while tail - 1 > start and not lines[tail - 1].strip():
            tail -= 1
        lines.insert(tail, line)
        end += 1
    return True


def sync_hook_trust(operator, account):
    """Update account's stale trusted_content_hash and enabled for hooks both homes trust with one trusted_hash.

    Returns the hook keys changed. Hooks the operator home lacks or does not trust, and every other line, are untouched.
    """
    if not operator.is_file() or not account.is_file():
        return []
    original = account.read_text()
    trusted = hook_state(operator.read_text())
    current = hook_state(original)
    lines = original.splitlines(keepends=True)
    changed = []
    for key, mine in current.items():
        theirs = trusted.get(key)
        if not theirs or not theirs.get("trusted_hash") or theirs["trusted_hash"] != mine.get("trusted_hash"):
            continue
        wanted = {name: theirs[name] for name in SYNCED if name in theirs and theirs[name] != mine.get(name)}
        if wanted and section_edit(lines, key, wanted):
            changed.append(key)
    if not changed:
        return []
    updated = "".join(lines)
    if hook_state(updated).keys() != current.keys():
        return []
    try:
        tomllib.loads(updated)
    except tomllib.TOMLDecodeError:
        return []
    shutil.copy2(account, account.with_name(account.name + ".fleet-hook-trust.bak"))
    account.write_text(updated)
    return changed
