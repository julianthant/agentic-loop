from pathlib import Path

from fleet.github.checkout import git
from fleet.orca.adapter import run_orca

BUILD_TIMEOUT = 600
STAMP = ".fleet-web-tree"


def web_tree(root, run=git):
    code, output = run(root, "rev-parse", "HEAD:web")
    if code != 0:
        return None
    return output or None


def read_stamp(dist):
    path = Path(dist) / STAMP
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8").strip() or None


def needs_build(dist, tree):
    if not (Path(dist) / "index.html").is_file():
        return True
    if tree is None:
        return False
    return tree != read_stamp(dist)


def npm_build(web):
    web = Path(web)
    try:
        code, _stdout, stderr = run_orca(["npm", "run", "build"], BUILD_TIMEOUT, cwd=web)
    except (OSError, TimeoutError) as error:
        raise ValueError(f"npm run build failed: {error}") from error
    if code != 0:
        detail = (stderr or "").strip() or f"exit {code}"
        raise ValueError(f"npm run build failed: {detail}")


def existing_page(root):
    dist = Path(root) / "web" / "dist"
    if (dist / "index.html").is_file():
        return dist
    return None


def prepare_page(root, *, build=npm_build, run_git=git):
    root = Path(root)
    web = root / "web"
    if not (web / "package.json").is_file():
        return None
    dist = web / "dist"
    tree = web_tree(root, run_git)
    if needs_build(dist, tree):
        build(web)
        if tree and (dist / "index.html").is_file():
            (dist / STAMP).write_text(tree + "\n", encoding="utf-8")
    if not (dist / "index.html").is_file():
        return None
    return dist
