"""Shows, for THIS machine, what each route to YouTube Charts answers (no secrets are printed):
  docker compose -f docker-compose.worker.yml exec vault-worker python -m tools.chartcheck
"""
import asyncio
import json
import urllib.parse

import aiohttp

from services import charts


async def one(label, url, headers, payload):
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as s:
            async with s.post(url, headers=headers, json=payload) as r:
                text = await r.text()
                found = 0
                try:
                    found = len(charts.harvest(json.loads(text)))
                except Exception:  # noqa: BLE001
                    pass
                print(f"{label}: HTTP {r.status}, {len(text)} bytes, songs found: {found}")
                if r.status != 200 or not found:
                    print("   starts with:", text[:160].replace("\n", " "))
    except Exception as e:  # noqa: BLE001
        print(f"{label}: {type(e).__name__}: {str(e)[:80]}")


async def main():
    import os

    secret = os.getenv("CF_PROXY_SECRET", "")
    print("relays configured:", len(charts.relays()), "| secret set:", bool(secret))
    hdr = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124 Safari/537.36", "Origin": "https://charts.youtube.com",
           "Referer": "https://charts.youtube.com/"}
    for u in charts.urls():
        c = charts.parse_url(u)
        if not c:
            continue
        print("chart", charts.chart_key(c))
        for ver in charts.VERSIONS:
            for i, r in enumerate(charts.relays(), 1):
                url = r + ("&" if "?" in r else "?") + "url=" + urllib.parse.quote(charts.api(), safe="")
                await one(f"  relay {i} v{ver}", url, dict(hdr, **{"X-Proxy-Secret": secret}), charts.body(c, ver))
            await one(f"  direct  v{ver}", charts.api(), hdr, charts.body(c, ver))
        break


asyncio.run(main())
