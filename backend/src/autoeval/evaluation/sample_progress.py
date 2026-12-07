"""Sample counts for terminal execution details and historical report projections."""


def planned_sample_count(snapshot: dict) -> int | None:
    """Count only the original frozen selection, across datasets but never across retries."""
    inputs = snapshot.get("inputs") or {}
    if snapshot.get("task_type") == "performance" or inputs.get("performance"):
        return None
    if isinstance(snapshot.get("samples"), list):
        return len(snapshot["samples"])
    tasks = inputs.get("tasks")
    if isinstance(tasks, list):
        groups = [task.get("samples") for task in tasks]
    else:
        expected = (snapshot.get("fixture_environment") or {}).get("expected_cases")
        if not isinstance(expected, dict):
            return None
        groups = expected.values()
    if any(not isinstance(samples, list) for samples in groups):
        return None
    return sum(len(samples) for samples in groups)


def with_terminal_progress(summary, selected_count, observation=None):
    if selected_count <= 0 or (summary or {}).get("progress"):
        return summary
    observed = (summary or {}).get("observed_cases")
    if type(observed) is int and 0 <= observed <= selected_count:
        progress = {
            "source": "archived_case_executions",
            "snapshot_kind": "final",
            "finish_count": observed,
            "total_count": selected_count,
        }
    elif isinstance(observation, dict):
        done = observation.get("finish_count")
        if type(done) is not int or not 0 <= done <= selected_count:
            return summary
        progress = {**observation, "total_count": selected_count}
        if progress.get("snapshot_kind") != "final":
            progress.update(snapshot_kind="last_observed", stale=True)
    else:
        return summary
    return {**(summary or {}), "progress": progress}


def report_summary(summary):
    """Keep monitor metadata out of the immutable scoring report."""
    if not summary:
        return summary
    return {k: v for k, v in summary.items() if k not in {"progress", "execution_receipt"}} or None
