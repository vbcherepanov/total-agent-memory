"""Bounded-concurrency drain shared by the LLM-backed durable queues.

The slow step of a queue item is the LLM call; everything that touches the
SQLite connection is fast and must stay on the thread that owns it. `drain`
keeps up to `concurrency` LLM calls in flight on worker threads while the
calling thread claims rows and persists results.
"""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from typing import Callable, TypeVar

Item = TypeVar("Item")
Result = TypeVar("Result")

ClaimFn = Callable[[], "Item | None"]
ComputeFn = Callable[["Item"], "Result"]
SettleFn = Callable[["Item", "Result | None", "Exception | None"], bool]


def drain(
    claim: ClaimFn,
    compute: ComputeFn,
    settle: SettleFn,
    limit: int,
    concurrency: int = 1,
) -> int:
    """Run up to `limit` claimed items through `compute`; returns how many were claimed.

    claim()   - calling thread. Next item, or None when the queue has no due work.
    compute() - worker thread. Must not use the caller's SQLite connection.
    settle()  - calling thread. Receives the result or the exception `compute`
                raised. Returning False stops claiming (provider is down); items
                already in flight are still settled.
    """
    workers = max(1, concurrency)
    if workers == 1:
        return _drain_serial(claim, compute, settle, limit)

    claimed = 0
    accepting = True
    in_flight: dict[Future, Item] = {}
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="queue-drain") as pool:
        while True:
            while accepting and claimed < limit and len(in_flight) < workers:
                item = claim()
                if item is None:
                    accepting = False
                    break
                claimed += 1
                in_flight[pool.submit(compute, item)] = item
            if not in_flight:
                return claimed
            finished, _ = wait(in_flight, return_when=FIRST_COMPLETED)
            for future in finished:
                item = in_flight.pop(future)
                error = future.exception()
                if isinstance(error, Exception):
                    keep_going = settle(item, None, error)
                elif error is not None:
                    raise error
                else:
                    keep_going = settle(item, future.result(), None)
                accepting = accepting and keep_going


def _drain_serial(claim: ClaimFn, compute: ComputeFn, settle: SettleFn, limit: int) -> int:
    claimed = 0
    while claimed < limit:
        item = claim()
        if item is None:
            break
        claimed += 1
        try:
            result = compute(item)
        except Exception as error:  # noqa: BLE001 - settle decides: retry, defer or fail
            keep_going = settle(item, None, error)
        else:
            keep_going = settle(item, result, None)
        if not keep_going:
            break
    return claimed
