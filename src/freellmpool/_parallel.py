"""Bounded parallel calls with ordered results and no replay on worker shortage."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from typing import TypeVar

_T = TypeVar("_T")
_R = TypeVar("_R")


def ordered_calls(
    call: Callable[[_T], _R],
    items: Sequence[_T],
    workers: int,
    *,
    notify: Callable[[int, _R], bool] | None = None,
) -> list[_R]:
    """Report completions serially, return results in input order."""
    if not items:
        return []
    count = min(workers, len(items))
    if count == 1:
        results = []
        for i, item in enumerate(items, 1):
            result = call(item)
            results.append(result)
            if notify is not None and not notify(i, result):
                notify = None
        return results

    futures: list[Future[_R]] = [Future() for _ in items]
    pending = deque(zip(items, futures, strict=True))

    def drain(tick: Callable[[int, _R], bool] | None = None) -> None:
        done = 0
        while True:
            try:
                item, future = pending.popleft()
            except IndexError:
                return
            try:
                result = call(item)
            except BaseException as exc:
                future.set_exception(exc)
            else:
                future.set_result(result)
            if tick is not None:
                done += 1
                if not tick(done, future.result()):
                    tick = None

    # submit() may enqueue work *before* it fails to start a thread. Submit
    # workers, not individual remote calls: each atomic popleft claims one item.
    # Existing workers drain the rest, or the caller does if none could start.
    with ThreadPoolExecutor(max_workers=count) as executor:
        for started in range(count):
            if not pending:
                break
            try:
                executor.submit(drain)
            except RuntimeError:
                if not started:
                    drain(notify)
                    notify = None
                break
        if notify is not None:
            for done, future in enumerate(as_completed(futures), 1):
                if not notify(done, future.result()):
                    break
        return [future.result() for future in futures]
