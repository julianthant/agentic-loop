from fleet.execution import edit, selection_view, tickets
from fleet.store import execution, open_project

from .state import APIError
from .worker_settings import local_settings


def execution_settings(handler, tracking, repo, params, operator_required, roadmap_only):
    if not repo or params:
        raise APIError(400, "Expected a project repository")
    project = tracking.project(repo)
    local = not operator_required and local_settings(handler)
    body = None
    if handler.command == "POST":
        if not local:
            handler.authorize_operator()
        body = handler.body()
        if roadmap_only and body.get("mode") == "running":
            raise APIError(403, "The scheduler is disabled in Roadmap-only mode")
    sample = tracking.read("issues", repo, None)
    rows = sample.get("data") or []
    with open_project(project.database) as store:
        snapshot = execution.snapshot(store)
        view = selection_view(rows, snapshot)
        if body is not None:
            if body.get("revision") != view["revision"]:
                raise APIError(409, "The plan or settings changed. Reload and review the selection.")
            if not sample.get("execution_fresh") and body.get("mode") not in ("paused", "stopped"):
                raise APIError(409, "Refresh GitHub data before activating work.")
            try:
                changes = edit(tickets(rows), body)
            except ValueError as error:
                raise APIError(400, str(error)) from error
            if not execution.update(store, snapshot[0], body.get("mode", view["mode"]), changes):
                raise APIError(409, "Another operator changed this plan. Reload and review the selection.")
            view = selection_view(rows, execution.snapshot(store))
            tracking.events.publish("reset", {}, immediate=True)
    handler.send_json(view | {"writable": local or operator_required, "operator_required": operator_required,
                              "roadmap_only": roadmap_only})
