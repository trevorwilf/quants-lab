"""Best-effort process-tree RSS sampling; never interpreted as unique memory."""
from __future__ import annotations

import sys
import threading


def rss_peak_gib() -> float:
    try:
        import resource
        value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return float(value) * (1 if sys.platform == "darwin" else 1024) / 2**30
    except ImportError:
        try:
            import psutil
            return psutil.Process().memory_info().rss / 2**30
        except Exception:
            return 0.0


class ProcessTreeMemory:
    """Sample simultaneous parent+descendant RSS, not a sum of separate peaks.

    Shared mappings are counted in each process's RSS. This is a diagnostic,
    not a replacement for the launch memory guard or container accounting.
    """

    def __init__(self, interval: float = 1.0):
        self.peak_bytes = 0
        self.samples = 0
        self.error = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(interval,), daemon=True)
        self._thread.start()

    def _sample(self):
        try:
            import psutil
            parent = psutil.Process()
            total = 0
            for proc in [parent, *parent.children(recursive=True)]:
                try:
                    total += proc.memory_info().rss
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
            self.peak_bytes = max(self.peak_bytes, total)
            self.samples += 1
        except Exception as exc:
            self.error = type(exc).__name__

    def _run(self, interval):
        self._sample()
        while not self._stop.wait(interval):
            self._sample()

    def finish(self) -> dict:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self._sample()
        return {
            "process_tree_rss_peak_gib": self.peak_bytes / 2**30 if self.samples else None,
            "process_tree_samples": self.samples,
            "process_tree_error": self.error,
            "process_tree_rss_caveat": "Sampled sum of RSS; shared pages counted per process; not unique RAM.",
        }
