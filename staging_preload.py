"""Read-only preload planning in the daemon's priority and aging order."""

from itertools import islice

from staging_store import ID, fields


def by_position(queue, lookahead):
    """Select candidate IDs without reserving memory or assigning devices."""
    return islice(queue, lookahead)


def pending_devices(store, jobs, order):
    """Count a staged submission at its parent position until the child is claimed."""
    children = {j["child"] for j in jobs.values() if j["child"]}
    for line in order:
        name = line.strip()
        if name.startswith("stage_"):
            parent = jobs.get(name[6:])
            if parent and store.is_pending(parent):
                yield parent["id"]
        elif name not in children and ID.fullmatch(name):
            try:
                device = fields(store.pending / name).get("DEVICE")
            except (OSError, ValueError):
                continue  # The direct submission may have been cancelled.
            if device and device != "none":
                yield name


def admission_ranks(store, jobs, order, lookahead, predict=by_position):
    """Use the same order for window membership and contention for the last slot."""
    waiting = {key for key, j in jobs.items() if j["phase"] == "WAIT_MEMORY"}
    if not waiting:
        return {}
    queue = pending_devices(store, jobs, order)
    return {
        name: rank
        for rank, name in enumerate(predict(queue, lookahead))
        if name in waiting
    }
