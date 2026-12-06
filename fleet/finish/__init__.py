import re
import shutil
from pathlib import Path

NAME = r"[\w.-]+"
TITLE = re.compile(rf"^({NAME}) / ({NAME}):")
CARD = (("status", "Done"), ("stage", None), ("agent", None), ("step", None))


def merged(pull):
    return bool(pull.get("merged_at") or pull.get("state") == "MERGED")


def finish_card_changes(card=None):
    for field, value in CARD:
        current = (card or {}).get(field) or {}
        if card is None or current.get("text" if field in ("agent", "step") else "name") != value:
            yield field, value


def finish_card(write, card=None):
    for field, value in finish_card_changes(card):
        write(field, value)


def parse_title(title):
    match = TITLE.match(title or "")
    return match.groups() if match and not {".", ".."} & set(match.groups()) else None


def linked(root, path):
    try:
        return path.resolve() != Path(root).resolve() / path.relative_to(root)
    except ValueError:
        return True


def remove_inside(root, path):
    if linked(root, path):
        raise OSError(f"refusing to delete {path}: a link redirects it")
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def remove_material(root, work_dir, number, title, rows):
    if not work_dir:
        return []
    root, removed = Path(root), []
    parsed = parse_title(title)
    targets = [root / "roadmap" / "tickets" / str(number)]
    if parsed:
        feature, lane = parsed
        targets.append(root / work_dir / "evidence" / feature / lane)
        others = [row for row in rows if row.get("number") != number and row.get("state") == "open"
                  and (parse_title(row.get("title")) or ("",))[0] == feature]
        if not others:
            targets.append(root / work_dir / "specs" / f"{feature}.md")
    for path in targets:
        if path.exists() or path.is_symlink():
            remove_inside(root, path)
            removed.append(path)
    if parsed:
        feature_dir = root / work_dir / "evidence" / parsed[0]
        if not linked(root, feature_dir):
            try:
                feature_dir.rmdir()
            except OSError:
                pass
    return removed
