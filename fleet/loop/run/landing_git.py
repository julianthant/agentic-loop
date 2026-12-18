from fleet.loop.run.landing_checks import LandingWait


def remove_finder_files(git):
    if git.ticket_checkout():
        git.checked("clean", "--force", "--quiet", "--", ":(top,glob)**/.DS_Store")


def prepare_push(git, reviewed, base):
    if not git.checked("status", "--porcelain", "--ignore-submodules=none"):
        return git.prepare(reviewed, base)
    if not git.ticket_checkout():
        raise LandingWait("landing worktree does not match the ticket branch")
    if git.checked("rev-parse", "HEAD") == reviewed:
        git.fetch_base(base)
        _, paths = git.merge_tree(reviewed, base)
        if paths:
            return None, paths
    remove_finder_files(git)
    if git.checked("status", "--porcelain", "--ignore-submodules=none"):
        raise LandingWait("landing worktree has local changes")
    return git.prepare(reviewed, base)
