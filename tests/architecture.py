import ast
import re

MAX_LINES = 400
PROCESS_OWNERS = {"accounts", "github", "orca"}
PROCESS_PREFIXES = (
    "subprocess.",
    "asyncio.create_subprocess_",
    "asyncio.subprocess.",
    "os.exec",
    "os.posix_spawn",
    "os.spawn",
)
PROCESS_NAMES = {"os.fork", "os.forkpty", "os.popen", "os.system", "pty.spawn"}
BLOCKING_CALLS = {
    "subprocess.run", "subprocess.call", "subprocess.check_call", "subprocess.check_output",
    "urllib.request.urlopen", "http.client.HTTPConnection", "http.client.HTTPSConnection",
    "socket.create_connection",
}

PROJECT_NAMES = (("hr", "relay"), ("dot", "agents"))
PROJECT_PATTERN = "|".join(r"[-_ ]?".join(words) for words in PROJECT_NAMES)
REPOSITORY_PATTERNS = {
    "project name": re.compile(rf"(?<![a-z0-9])(?:{PROJECT_PATTERN})(?![a-z0-9])", re.IGNORECASE),
    "email": re.compile(r"(?<![\w.+-])[\w.+-]+@[\w.-]+\.[a-z]{2,}", re.IGNORECASE),
    "home directory path": re.compile(r"~[/\\]|[/\\](?:home|Users)[/\\][\w.-]+|/" r"root/"),
    "terminal handle": re.compile(r"\bterm_[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b", re.IGNORECASE),
}


def imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".")[0]
                yield alias.name, local, alias.name if alias.asname else local
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                name = f"{node.module}.{alias.name}"
                yield name, alias.asname or alias.name, name


def resolved_name(node, bindings):
    if isinstance(node, ast.Name):
        return bindings.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return f"{resolved_name(node.value, bindings)}.{node.attr}"
    return ""


def is_process_name(name):
    return name == "subprocess" or name in PROCESS_NAMES or name.startswith(PROCESS_PREFIXES)


def unguarded_orca(path, tree):
    allowed = {"fleet/loop/run/ownership.py": {"guarded_close"},
               "fleet/orca/adapter.py": {"stop_worker", "close_terminal", "call"}}
    methods = {"stop_worker", "close_terminal", "kill_worker", "close_pane", "kill_terminal", "retry_launch", "kill"}
    commands = {("orchestration", "worker-stop"), ("orchestration", "worker-kill"),
                ("agent", "launch"), ("agent", "retry-launch"),
                *((kind, verb) for kind in ("terminal", "pane") for verb in ("close", "kill"))}

    guarded_starts = set()

    def visit(node, function=None):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            function = node.name
        if function not in allowed.get(path.as_posix(), ()):
            if isinstance(node, ast.Attribute) and node.attr in methods:
                return True
            if (path.as_posix() == "fleet/orca/launch.py" and function == "replay_worker"
                    and isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "guarded_close"
                    and any(k.arg == "action" and isinstance(k.value, ast.Constant) and k.value.value == "start"
                            for k in node.keywords)):
                guarded_starts.update(k.value for k in node.keywords if k.arg == "start")
            if isinstance(node, ast.Attribute) and node.attr == "start_worker" and node not in guarded_starts:
                if not isinstance(node.value, ast.Name) or node.value.id != "actions":
                    return True
            if isinstance(node, ast.Compare):
                return any(visit(child, function) for child in ast.walk(node) if isinstance(child, ast.Call))
            if isinstance(node, (ast.Call, ast.List, ast.Tuple)):
                args = node.args if isinstance(node, ast.Call) else node.elts
                words = [arg.value if isinstance(arg, ast.Constant) and isinstance(arg.value, str) else None for arg in args]
                if (("orchestration", "worker-start") in zip(words, words[1:])
                        and not (path.as_posix() == "fleet/orca/adapter.py" and function == "start"
                                 and isinstance(node, ast.Tuple))):
                    return True
                if ("--retry-launch" in words and len(words) > 1
                        or any(pair in commands for pair in zip(words, words[1:]))):
                    return True
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr":
                    if len(words) > 1 and words[1] in methods | {"start_worker"}:
                        return True
        return any(visit(child, function) for child in ast.iter_child_nodes(node))

    return visit(tree)


def ownership_violations(path, source):
    parts = path.parts
    owner = parts[1] if len(parts) >= 3 and parts[0] == "fleet" else None
    tree = ast.parse(source, filename=str(path))
    if parts[0] == "fleet" and unguarded_orca(path, tree):
        yield "unguarded Orca action"
    imported = list(imports(tree))
    if owner != "store" and any(name.split(".")[0] in {"sqlite3", "_sqlite3"} for name, _, _ in imported):
        yield "sqlite owner"

    if owner not in PROCESS_OWNERS:
        bindings = {local: bound for _, local, bound in imported}
        if any(is_process_name(name) for name, _, _ in imported) or any(
            is_process_name(resolved_name(node, bindings))
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute)
        ):
            yield "process owner"

    if parts[0] not in {"fleet", "bin"}:
        return
    bindings = {local: bound for _, local, bound in imported}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and not any(keyword.arg == "timeout" for keyword in node.keywords):
            name = resolved_name(node.func, bindings)
            if name in BLOCKING_CALLS or name.endswith(".communicate"):
                yield "unbounded call"
                return


def violations_for(path, source):
    violations = []
    if len(source.splitlines()) > MAX_LINES:
        violations.append("file size")
    for rule, pattern in REPOSITORY_PATTERNS.items():
        if pattern.search(path.as_posix()) or pattern.search(source):
            violations.append(rule)
    if path.suffix == ".py" or path.as_posix() == "bin/fleet":
        violations.extend(ownership_violations(path, source))
    return violations
