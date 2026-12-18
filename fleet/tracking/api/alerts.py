def _where(row):
    return f"pull request #{row['pull']} into {row['branch']}" if "pull" in row else row["branch"]


def alert_checks(check, accounts):
    from fleet.tracking.supervise.code import start_failure
    release = accounts.check_state("release_ci")["result"] or {}
    if rows := [*release.get("red", []), *release.get("pulls", [])]:
        detail = "; ".join(f"{row['repository']} {_where(row)}: run {row['run']} {row['conclusion']} {row['url']}"
                           for row in rows)
        yield check("Release CI", detail, "Read the red runs and decide whether to start a planner.", group="GitHub")
    if failure := start_failure(accounts):
        yield check("Loop start", f"Failed on {failure['target'][:12]}: {failure['error']}",
                    "Read the service log, fix the start failure and reload the service.", critical=True, group="Loop")
