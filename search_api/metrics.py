"""Prometheus metrics in the plain text exposition format (no client library needed)."""
import os
import time

BUCKETS = (0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20)


def _lbl(labels: dict) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{k}="{str(v).replace(chr(92), "").replace(chr(34), "")}"' for k, v in sorted(labels.items())) + "}"


class Metrics:
    def __init__(self):
        self.started = time.time()
        self._counters: dict[tuple, float] = {}
        self._help: dict[str, str] = {}
        self._hist: dict[tuple, list] = {}  # (name, labels) -> [bucket counts..., sum, count]
        self._gauges: dict[str, object] = {}  # name -> callable returning float | list[(labels, value)]
        self._set: dict[tuple, float] = {}

    def describe(self, name: str, text: str):
        self._help[name] = text

    def inc(self, name: str, labels: dict | None = None, n: float = 1):
        k = (name, tuple(sorted((labels or {}).items())))
        self._counters[k] = self._counters.get(k, 0) + n

    def set(self, name: str, value: float, labels: dict | None = None):
        self._set[(name, tuple(sorted((labels or {}).items())))] = float(value)

    def gauge_fn(self, name: str, fn, text: str = ""):
        self._gauges[name] = fn
        if text:
            self._help[name] = text

    def observe(self, name: str, seconds: float, labels: dict | None = None):
        k = (name, tuple(sorted((labels or {}).items())))
        h = self._hist.setdefault(k, [0] * len(BUCKETS) + [0.0, 0])
        for i, b in enumerate(BUCKETS):
            if seconds <= b:
                h[i] += 1
        h[-2] += seconds
        h[-1] += 1

    def value(self, name: str, labels: dict | None = None) -> float:
        return self._counters.get((name, tuple(sorted((labels or {}).items()))), 0)

    def total(self, name: str) -> float:
        return sum(v for (n, _), v in self._counters.items() if n == name)

    def render(self) -> str:
        out: list[str] = []
        seen = set()

        def head(name, kind):
            if name in seen:
                return
            seen.add(name)
            if name in self._help:
                out.append(f"# HELP {name} {self._help[name]}")
            out.append(f"# TYPE {name} {kind}")

        for (name, lab), v in sorted(self._counters.items()):
            head(name, "counter")
            out.append(f"{name}{_lbl(dict(lab))} {v:g}")
        for (name, lab), v in sorted(self._set.items()):
            head(name, "gauge")
            out.append(f"{name}{_lbl(dict(lab))} {v:g}")
        for name, fn in sorted(self._gauges.items()):
            try:
                val = fn()
            except Exception:  # noqa: BLE001
                continue
            head(name, "gauge")
            if isinstance(val, list):
                for lab, v in val:
                    out.append(f"{name}{_lbl(lab)} {float(v):g}")
            else:
                out.append(f"{name} {float(val):g}")
        for (name, lab), h in sorted(self._hist.items()):
            head(name, "histogram")
            labels = dict(lab)
            for i, b in enumerate(BUCKETS):
                out.append(f"{name}_bucket{_lbl({**labels, 'le': b})} {h[i]}")
            out.append(f"{name}_bucket{_lbl({**labels, 'le': '+Inf'})} {h[-1]}")
            out.append(f"{name}_sum{_lbl(labels)} {h[-2]:g}")
            out.append(f"{name}_count{_lbl(labels)} {h[-1]}")
        out.append("# TYPE process_uptime_seconds gauge")
        out.append(f"process_uptime_seconds {time.time() - self.started:.0f}")
        out.append("# TYPE process_cpu_seconds_total counter")
        out.append(f"process_cpu_seconds_total {time.process_time():.2f}")
        rss = _rss_bytes()
        if rss:
            out.append("# TYPE process_resident_memory_bytes gauge")
            out.append(f"process_resident_memory_bytes {rss}")
        return "\n".join(out) + "\n"


def _rss_bytes() -> int:
    try:
        with open("/proc/self/statm") as f:
            return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE")
    except Exception:  # noqa: BLE001
        return 0
