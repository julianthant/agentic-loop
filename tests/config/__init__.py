def write_workflows(root, *names):
    folder = root / ".github" / "workflows"
    folder.mkdir(parents=True, exist_ok=True)
    for name in names:
        (folder / name).write_text("on: pull_request\n")
