import json
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

from fleet.config.project import ConfigError, load_project
from fleet.github.checkout import ensure_commit, git
from fleet.github.landing import LandingPulls
from fleet.loop.decide.batch_admission import ready
from fleet.loop.decide.batch_run import identity
from fleet.loop.decide.landing_mode import HANDED_BACK, batch_settings
from fleet.loop.run import metadata
from fleet.loop.run.advisor import advisor_lock
from fleet.loop.run.landing import LANDING_STATES
from fleet.loop.run.landing_cycle import landing_lock
from fleet.loop.run.metadata import configured
from fleet.orca.adapter import retry_id
from fleet.orca.custody import host_lock
from fleet.store import open_project


CHANGED = "landing changed during the command. Read fleet landing status and retry"
OWNER_WAIT = 30


def owners_lock():
    return host_lock("landing-owners")


def lander_lock(*owner):
    return host_lock(f"lander-{retry_id(json.dumps(owner))}", blocking=False)


def running_key(project):
    return project.repository, str(project.root.resolve()), str(project.database.resolve()), project.base_branch


def own_landings(projects, validate):
    deadline = monotonic() + OWNER_WAIT
    while True:
        try:
            return claim_landings(projects, validate)
        except BlockingIOError:
            if monotonic() >= deadline:
                names = ", ".join(sorted({project.repository for project in projects}))
                raise ConfigError(f"another running loop already lands {names}. Stop that loop first") from None
        sleep(1)


def claim_landings(projects, validate):
    landers = {}
    for project in projects:
        landers.setdefault(project.repository.casefold(), []).append(running_key(project))
    with ExitStack() as locks, owners_lock():
        validate()
        for repository, found in landers.items():
            locks.enter_context(lander_lock(repository))
            if len(found) == 1:
                locks.enter_context(lander_lock(*found[0]))
        return locks.pop_all()


def lands_alone(project):
    try:
        with lander_lock(*running_key(project)):
            return False
    except BlockingIOError:
        return True


def drain(project, *, abandon=None):
    with landing_lock(project), open_project(project.database) as store, fenced(project, store):
        mode = store.landing_mode(project.repository)
        batch = store.landing_batch()
        if abandon is not None:
            check_abandon(batch, abandon)
        if mode["phase"] != "draining":
            mode = saved(store.change_landing_mode(mode, project.repository, idle=False, phase="draining"))
        if abandon is not None:
            close_batch(project, batch)
            if not store.finish_batch(batch, record_cleanup=True):
                raise RuntimeError(CHANGED)
        return mode | {"undrained": store.undrained(project.repository)}


def saved(record):
    if record is None:
        raise RuntimeError(CHANGED)
    return record


def check_abandon(batch, generation):
    if not batch or batch["generation"] != generation:
        raise RuntimeError(f"generation {generation} is not the active batch")
    if batch["stage"] in ("merging", "merged"):
        raise RuntimeError(f"generation {generation} may have merged. Let it settle")
    if batch["operation"]:
        raise RuntimeError(f"generation {generation} has an unconfirmed write. Confirm it before abandoning the batch")


def close_batch(project, batch):
    if not batch["branch"]:
        return
    generation = batch["generation"]
    pulls = LandingPulls(batch["repository"], batch["branch"], project.base_branch)
    found = pulls.history()
    if not batch["pull"]:
        if found:
            raise RuntimeError(f"generation {generation} has a pull request that is not recorded. Inspect it first")
        return
    state = recorded_state(project, batch, found)
    if state == "MERGED":
        raise RuntimeError(f"generation {generation} merged. Let it settle")
    if state == "OPEN":
        pulls.close("pulls", batch["pull"]["number"])
        state = recorded_state(project, batch, pulls.history())
    if state != "CLOSED":
        raise RuntimeError("GitHub has not confirmed that the batch pull request is closed. Retry")


def recorded_state(project, batch, found):
    if len(found) == 1:
        [pull] = found
        if (identity(pull) == batch["pull"] and pull["headRefName"] == batch["branch"]
                and pull["headRefOid"] == batch["built_head"] and pull["baseRefName"] == project.base_branch):
            return pull["state"]
    raise RuntimeError(f"GitHub does not show exactly the recorded pull request of generation {batch['generation']}. Inspect it first")


@contextmanager
def fenced(project, store):
    with ExitStack() as locks:
        for issue, state in sorted(store.ticket_rounds(project.repository).items()):
            if state.state in LANDING_STATES:
                locks.enter_context(advisor_lock(project.repository, issue))
        yield


def switch(project, target, *, head=None, cutover=None, others=()):
    if (head is None) != (cutover is None) or others and head is None or head and target != "batch":
        raise RuntimeError("a cutover needs switch batch with both --head and --cutover")
    repo = project.repository
    with landing_lock(project), open_project(project.database) as store, fenced(project, store):
        mode = store.landing_mode(repo)
        if target == mode["mode"] and mode["phase"] == "steady" and head is None or repeated(mode, head, cutover, others):
            return mode
        if mode["phase"] != "draining":
            raise RuntimeError("run fleet landing drain first")
        if target == "serial" == mode["mode"]:
            return saved(store.change_landing_mode(mode, repo, idle=False, phase="steady"))
        if work := store.undrained(repo):
            raise RuntimeError("landing has not drained: " + "; ".join(work))
        if target == "serial":
            changes = dict(mode="serial", phase="steady", settings={}, cutover=None, base=None)
        elif head is None:
            changes = dict(mode="batch", phase="steady", settings=checked(configured(project)), cutover=None)
        else:
            heads = pinned(store.ticket_rounds(repo), head, cutover, others)
            settings = checked(settings_at(project, head))
            if configured(project) is None:
                raise RuntimeError(f"a cutover needs this checkout to match the running loop: {metadata.UNMATCHED}")
            changes = dict(mode="batch", phase="cutover", settings=settings,
                           cutover={"head": head, "heads": heads, "generation": None})
        if target == "batch":
            changes["base"] = project.base_branch
        return saved(store.change_landing_mode(mode, repo, **changes))


def checked(settings):
    if not settings or settings.get("landing_mode") != "batch":
        raise RuntimeError("fleet.toml must load with landing_mode = \"batch\" and both batch settings")
    return settings


def repeated(mode, head, cutover, others):
    if head is None or mode["phase"] != "cutover":
        return False
    pins = mode["cutover"]
    return pins["head"] == head and [issue for issue, _ in pins["heads"]] == list(dict.fromkeys((cutover, *others)))


def pinnable(state):
    if state and state.state in HANDED_BACK:
        state = replace(state, state="push")
    return bool(state and ready([state]))


def pinned(states, head, cutover, others):
    heads = []
    for issue in dict.fromkeys((cutover, *others)):
        state = states.get(issue)
        if not pinnable(state):
            raise RuntimeError(f"#{issue} has no handed-back round to land")
        heads.append([issue, state.head_sha])
    if heads[0][1] != head:
        raise RuntimeError(f"--head is not the reviewed head of #{cutover}")
    return heads


def settings_at(project, head):
    if not ensure_commit(project.root, head):
        raise RuntimeError("the cutover head is unavailable")

    def read(*args):
        code, output = git(project.root, *args)
        if code:
            raise RuntimeError("could not read fleet.toml and its workflows from the cutover head")
        return output

    with TemporaryDirectory() as folder:
        root = Path(folder)
        (root / "fleet.toml").write_text(read("show", f"{head}:fleet.toml"), encoding="utf-8")
        workflows = root / ".github" / "workflows"
        workflows.mkdir(parents=True)
        for name in read("ls-tree", "--name-only", f"{head}:.github/workflows").splitlines():
            if name.endswith((".yml", ".yaml")):
                (workflows / name).touch()
        config = load_project(root)
    if (config["repository"], config["base_branch"]) != (project.repository, project.base_branch):
        raise RuntimeError("the cutover head changes the repository or base branch")
    return batch_settings(config)
