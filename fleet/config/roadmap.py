"""Creates a project's ignored roadmap folder."""

from fleet.config.project import ConfigError

IGNORE_LINES = {"roadmap", "roadmap/", "/roadmap", "/roadmap/", "roadmap/**", "/roadmap/**"}


def roadmap_ignored(root):
    # shortcut: reads only the root .gitignore, not nested, global or info/exclude rules; ask git when a part may run it.
    path = root / ".gitignore"
    ignored = False
    for line in path.read_text(encoding="utf-8").splitlines() if path.is_file() else []:
        line = line.strip()
        if line in IGNORE_LINES:
            ignored = True
        elif line.startswith("!") and line[1:] in IGNORE_LINES:
            ignored = False
    return ignored


def create_roadmap(root):
    """Create roadmap/tickets under root and return the roadmap folder; refuse when git would track it."""
    if not roadmap_ignored(root):
        raise ConfigError(f"{root / '.gitignore'}: add 'roadmap/' before fleet creates the roadmap folder")
    tickets = root / "roadmap" / "tickets"
    tickets.mkdir(parents=True, exist_ok=True)
    return tickets.parent
