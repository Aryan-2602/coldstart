"""Parallel steps with a time budget: 8 workers, a per-step deadline after which the remaining items are
skipped (and reported), progress lines, and a stop flag so workers quit between requests on Ctrl-C."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeout

WORKERS = 8
BUDGET = 90.0


class Budget:
    def __init__(self, seconds, clock=time.monotonic, stop=None):
        self.clock = clock
        self.deadline = clock() + seconds
        self.stop = stop or threading.Event()

    def expired(self):
        return self.stop.is_set() or self.clock() >= self.deadline

    def left(self):
        return max(0.0, self.deadline - self.clock())


def run(items, fn, *, label, key=str, workers=WORKERS, budget=BUDGET, out=print, clock=time.monotonic):
    """fn(item, budget) for each item in parallel. Returns (results {key: value}, failed {key: error},
    skipped [keys not finished within the budget])."""
    b = Budget(budget, clock)
    results, failed = {}, {}
    n = len(items)
    if not n:
        return results, failed, []
    ex = ThreadPoolExecutor(max_workers=workers)
    futs = {ex.submit(fn, it, b): key(it) for it in items}
    done = 0
    try:
        for f in as_completed(futs, timeout=b.left()):
            k = futs[f]
            done += 1
            try:
                results[k] = f.result()
            except Exception as e:                       # one company's failure doesn't stop the step
                failed[k] = f"{type(e).__name__}: {str(e)[:120]}"
            out(f"  {label} {done}/{n} {k}" + (f"  ({failed[k]})" if k in failed else ""))
    except FuturesTimeout:
        pass
    except KeyboardInterrupt:
        b.stop.set()
        raise
    finally:
        b.stop.set()                                     # workers stop between requests
        ex.shutdown(wait=False, cancel_futures=True)
    skipped = [k for f, k in futs.items() if k not in results and k not in failed]
    if skipped:
        out(f"  {label}: time budget ({budget:.0f}s) spent; skipped {len(skipped)}: {', '.join(skipped[:8])}"
            + (" ..." if len(skipped) > 8 else ""))
    return results, failed, skipped
