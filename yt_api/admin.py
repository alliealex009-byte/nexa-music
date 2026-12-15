"""Manage API keys without HTTP:   python -m yt_api.admin add NAME [--daily 500] [--rpm 30]
                                  python -m yt_api.admin list | disable ID | enable ID | delete ID | limits ID --daily N --rpm N"""
import argparse
import os
import sys
import time

from yt_api.store import Store


def main(argv=None):
    ap = argparse.ArgumentParser(prog="yt_api.admin")
    ap.add_argument("cmd", choices=["add", "list", "disable", "enable", "delete", "limits"])
    ap.add_argument("arg", nargs="?", help="NAME for add, ID for the others")
    ap.add_argument("--daily", type=int)
    ap.add_argument("--rpm", type=int)
    a = ap.parse_args(argv)
    data = os.getenv("YTAPI_DATA", "/data")
    store = Store(os.path.join(data, "keys.db"))
    if a.cmd == "add":
        key = store.create_key(a.arg or "unnamed", a.daily or 500, a.rpm or 30)
        print(f"API key (shown once, copy it now):\n{key}")
    elif a.cmd == "list":
        for k in store.list_keys():
            state = "DISABLED" if k["disabled"] else "active"
            print(f"#{k['id']} {k['name']:<20} {k['prefix']}…  {k['used_today']}/{k['daily_limit']} today  {store.usage_total(k['id'])} total  {k['rpm']}/min  {state}  "
                  f"created {time.strftime('%Y-%m-%d', time.localtime(k['created']))}")
    else:
        if not (a.arg or "").isdigit():
            sys.exit("give the key number, e.g.  python -m yt_api.admin disable 3")
        kid = int(a.arg)
        ok = {"disable": lambda: store.set_disabled(kid, True), "enable": lambda: store.set_disabled(kid, False),
              "delete": lambda: store.delete_key(kid), "limits": lambda: store.set_limits(kid, a.daily, a.rpm)}[a.cmd]()
        print("done" if ok else "no such key")


if __name__ == "__main__":
    main()
