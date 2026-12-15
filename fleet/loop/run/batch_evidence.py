from fleet.loop.decide.batch_red import classify
from fleet.loop.run import metadata, rounds


def ended(sample):
    return f"Batch run {sample['id']} attempt {sample['attempt']} ended with {sample['conclusion']}."


def read_jobs(loop, batch, samples):
    jobs = {sample["id"]: loop.tracking.jobs(batch["repository"], sample["id"]) for sample in samples}
    found = {sample["id"]: classify(sample, jobs[sample["id"]], rounds.METADATA_CHECK) for sample in samples}
    return jobs, found, [ended(sample) for sample in samples if found[sample["id"]] == "unclear"]


def read_runs(loop, batch):
    return {run["id"]: run for run in loop.tracking.commit_runs(batch["repository"], batch["built_head"]).values()}


def required_rows(pulls, pull):
    pending, rows = pulls.required_checks(pull)
    return pending, [dict(row, id=metadata.run_id(row)) for row in rows]
