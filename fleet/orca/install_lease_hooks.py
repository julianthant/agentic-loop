"""Install the host-managed hook entries owned by Fleet."""

import json
import os
import shlex
import sys
import tomllib
from pathlib import Path
from stat import S_IMODE
from tempfile import NamedTemporaryFile

from .lease_hook import EVENTS

START = "# BEGIN FLEET LEASE HOOKS\n"
END = "# END FLEET LEASE HOOKS\n"
LABEL = "Record Fleet lease activity"


def codex_policy(text, command):
    before, start, tail = text.partition(START)
    if start:
        _, end, after = tail.partition(END)
        if not end or START in after or END in after:
            raise ValueError("incomplete or duplicate Fleet block in Codex requirements")
        text = before + after
    elif END in text:
        raise ValueError("unmatched Fleet block in Codex requirements")
    if command:
        events = "".join(f"[[hooks.{event}]]\n[[hooks.{event}.hooks]]\n"
                         f'type = "command"\ncommand = {json.dumps(command)}\n'
                         'timeout = 12\n'
                         f'statusMessage = "{LABEL}"\n\n' for event in (*EVENTS, "Interrupt"))
        text += ("\n" if text and not text.endswith("\n") else "") + START + events + END
    tomllib.loads(text)
    return text


def claude_policy(text, command):
    events = (*EVENTS, "PostToolUseFailure", "StopFailure")
    if text:
        settings = json.loads(text)
        hooks = settings.get("hooks") if isinstance(settings, dict) and settings.keys() == {"hooks"} else None
        if not isinstance(hooks, dict) or not hooks or any(
            event not in events or not isinstance(groups, list) or len(groups) != 1 or not fleet_group(groups[0])
            for event, groups in hooks.items()
        ):
            raise ValueError("Claude Fleet hook drop-in contains unrecognized settings")
    if not command:
        return ""
    groups = {"hooks": [{"type": "command", "command": command, "timeout": 12, "statusMessage": LABEL}]}
    return json.dumps({"hooks": {event: [groups] for event in events}}, indent=2, ensure_ascii=False) + "\n"


def fleet_group(group):
    return (isinstance(group, dict) and group.keys() == {"hooks"} and isinstance(group["hooks"], list)
            and len(group["hooks"]) == 1 and isinstance(group["hooks"][0], dict)
            and group["hooks"][0].get("statusMessage") == LABEL
            and str(group["hooks"][0].get("command", "")).endswith(" lease hook"))


def install_worker_hooks(fleet, *, remove=False, root=Path("/"), platform=sys.platform):
    if platform != "darwin" and not platform.startswith("linux"):
        raise ValueError("Fleet managed worker hooks require macOS or Linux (including WSL)")
    claude = "Library/Application Support/ClaudeCode" if platform == "darwin" else "etc/claude-code"
    command = None if remove else shlex.join([str(fleet), "lease", "hook"])
    paths = {root / "etc/codex/requirements.toml": codex_policy,
             root / claude / "managed-settings.d" / "90-fleet-lease.json": claude_policy}
    updates = []
    for path, render in paths.items():
        if path.is_symlink():
            raise ValueError(f"managed hook configuration is a symlink: {path}")
        old = path.read_text(encoding="utf-8") if path.exists() else ""
        new = render(old, command)
        if old != new:
            updates.append((path, new))
    for path, new in updates:
        path.parent.mkdir(parents=True, exist_ok=True)
        path_mode = S_IMODE(path.stat().st_mode) if path.exists() else 0o644
        if remove and not new.strip():
            path.unlink(missing_ok=True)
            print(f"Removed {path}")
            continue
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as file:
            pending = Path(file.name)
            try:
                file.write(new)
                file.flush()
                pending.chmod(path_mode)
                os.replace(pending, path)
            finally:
                pending.unlink(missing_ok=True)
        print(f"Wrote {path}")
    if not updates:
        print("Fleet worker hooks are up to date" if not remove else "Fleet worker hooks are absent")
