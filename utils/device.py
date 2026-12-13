"""Device profile for assistant accounts.

Telegram's session list shows device name, system and app version. Python clients show up as
"CPython 3.11 / Linux x.y-oracle", which stands out. Each account gets ONE realistic Android phone
profile that never changes (chosen from the account's session text), so its login looks like a normal
phone. This only changes the labels; it does not hide the IP address or the app name of the API id."""
import hashlib

import config

_PHONES = [
    ("Samsung Galaxy A55 5G", "SDK 34"), ("Samsung Galaxy S23", "SDK 34"), ("Samsung Galaxy A34 5G", "SDK 34"),
    ("Xiaomi Redmi Note 12 Pro", "SDK 33"), ("Xiaomi POCO X5 Pro", "SDK 33"), ("OnePlus Nord CE 3", "SDK 34"),
    ("realme 11 Pro", "SDK 33"), ("vivo V29", "SDK 34"), ("OPPO Reno10 5G", "SDK 33"),
    ("Google Pixel 7", "SDK 34"), ("Motorola Edge 40", "SDK 33"), ("iQOO Neo 7", "SDK 33"),
]
_IPHONES = [
    ("iPhone 15 Pro", "iOS 17.5.1"), ("iPhone 15", "iOS 17.6"), ("iPhone 14 Pro Max", "iOS 17.5.1"),
    ("iPhone 14", "iOS 17.4.1"), ("iPhone 13", "iOS 17.6"), ("iPhone 12", "iOS 17.5"), ("iPhone 11", "iOS 17.4"),
]
_APPS = ["10.14.5", "11.0.2", "11.2.3", "11.3.1"]


def profile(seed: str) -> dict:
    """Stable per-account Client kwargs. Empty when DEVICE_SPOOF is off."""
    if not config.DEVICE_SPOOF:
        return {}
    h = int(hashlib.sha256((seed or "x").encode()).hexdigest(), 16)
    mode = config.DEVICE_SPOOF_MODE
    pool = _PHONES if mode == "android" else _IPHONES if mode == "ios" else _PHONES + _IPHONES  # "mixed" = both
    model, system = pool[h % len(pool)]
    return {"device_model": model, "system_version": system, "app_version": _APPS[(h >> 8) % len(_APPS)],
            "lang_code": "en"}
