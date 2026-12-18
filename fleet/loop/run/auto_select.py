from fleet.auto_select import auto_selection
from fleet.loop.run.stray_admission import check_admission
from fleet.store import StoreError, execution, open_project


def check_intake(loop, project, rows, now):
    check_admission(loop, project, rows, now)
    if loop.paused:
        return
    try:
        with open_project(project.database) as store:
            snapshot, seen = execution.snapshot(store), execution.sightings(store)
            changes, sighted = auto_selection(rows, snapshot, seen, enabled=project.auto_select)
            if seen is not None and not changes and all(seen.get(number) == value for number, value in sighted.items()):
                return
            if not execution.record_sightings(store, snapshot[0], changes, sighted):
                return
    except StoreError as error:
        loop.log(f"fleet loop: {project.repository}: automatic selection failed: {error}")
        return
    for leader, _, _, _ in changes:
        loop.log(f"fleet loop: {project.repository}#{leader}: selected automatically")
