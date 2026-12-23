"""Quota-aware manager for YouTube Data API keys.

A search costs 100 units and a key allows 10,000 a day. The manager keeps a running count per key, hands out the
least-used key first, stops using a key the moment Google says its quota is gone (until the daily reset, 08:05 UTC),
never touches an invalid key, and remembers all of this across restarts."""
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

SEARCH_COST = 100
OTHER_COST = 1


def next_reset(now: datetime | None = None) -> float:
    """Quota resets at midnight Pacific; 08:05 UTC is safely after that all year."""
    now = now or datetime.now(timezone.utc)
    t = now.replace(hour=8, minute=5, second=0, microsecond=0)
    if t <= now:
        t += timedelta(days=1)
    return t.timestamp()


class KeyManager:
    def __init__(self, keys: list[str], daily_units: int = 10000, state_file: str = ""):
        self.daily = daily_units
        self.state_file = state_file
        self._lock = threading.Lock()
        self.keys: dict[str, dict] = {k: {"units": 0, "exhausted_until": 0.0, "invalid": False} for k in dict.fromkeys(keys) if k}
        self.reset_at = next_reset()
        self._load()

    # ---- persistence -------------------------------------------------------------------------------
    def _load(self):
        if not self.state_file or not os.path.exists(self.state_file):
            return
        try:
            with open(self.state_file) as f:
                data = json.load(f)
        except Exception:  # noqa: BLE001
            return
        if data.get("reset_at", 0) <= time.time():
            return  # the saved day is over: start fresh
        self.reset_at = data["reset_at"]
        for k, st in (data.get("keys") or {}).items():
            if k in self.keys:
                self.keys[k].update({x: st[x] for x in ("units", "exhausted_until", "invalid") if x in st})

    def _save(self):
        if not self.state_file:
            return
        try:
            tmp = self.state_file + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"reset_at": self.reset_at, "keys": self.keys}, f)
            os.replace(tmp, self.state_file)
        except Exception:  # noqa: BLE001
            pass

    def _roll(self):
        if time.time() >= self.reset_at:
            for st in self.keys.values():
                st["units"], st["exhausted_until"] = 0, 0.0
            self.reset_at = next_reset()

    # ---- use -----------------------------------------------------------------------------------------
    def usable(self) -> list[str]:
        """Keys that may be used right now, the least-used first (spreads the load evenly)."""
        with self._lock:
            self._roll()
            now = time.time()
            ok = [(st["units"], k) for k, st in self.keys.items()
                  if not st["invalid"] and st["exhausted_until"] <= now and st["units"] + SEARCH_COST <= self.daily]
            return [k for _, k in sorted(ok)]

    def add_units(self, key: str, n: int):
        with self._lock:
            if key in self.keys:
                self.keys[key]["units"] += n
                self._save()

    def mark_exhausted(self, key: str):
        with self._lock:
            if key in self.keys:
                self.keys[key]["exhausted_until"] = self.reset_at
                self.keys[key]["units"] = max(self.keys[key]["units"], self.daily)
                self._save()

    def mark_invalid(self, key: str):
        with self._lock:
            if key in self.keys:
                self.keys[key]["invalid"] = True
                self._save()

    def remaining_units(self) -> int:
        with self._lock:
            self._roll()
            now = time.time()
            return sum(max(0, self.daily - st["units"]) for st in self.keys.values()
                       if not st["invalid"] and st["exhausted_until"] <= now)

    def status(self) -> list[dict]:
        with self._lock:
            self._roll()
            now = time.time()
            return [{"key": "…" + k[-4:], "units": st["units"], "invalid": st["invalid"],
                     "state": "invalid" if st["invalid"] else "exhausted" if st["exhausted_until"] > now else "active",
                     "back_at": datetime.fromtimestamp(st["exhausted_until"], timezone.utc).isoformat() if st["exhausted_until"] > now else ""}
                    for k, st in self.keys.items()]
