"""Worker machines: put a YouTube cookies.txt (Netscape export of a SPARE Google account) into THIS machine's own cookie store, so the worker
downloads from YouTube with its own account instead of going through the main server's YouTube API.

  1. On the worker:  nano ~/bots/Nexa-Worker/worker-data/cookies1.txt     (paste the cookies INTO THE SERVER terminal, save)
  2. Run:            docker compose -f docker-compose.worker.yml exec vault-worker python -m tools.addcookies /app/data/cookies1.txt
  3. The file is deleted after it is stored. Repeat with cookies2.txt ... for more accounts (up to 9; they take turns, a blocked one rests).
"""
import asyncio
import os
import sys


async def main(path: str) -> int:
    from database import credentials as cred, init_db
    from services import cookie_manager

    await init_db()
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        raw = f.read()
    saved = await cookie_manager.youtube_services()
    service = cookie_manager.next_youtube_slot(saved)
    content = cookie_manager.normalize(raw, service)
    await cred.set_cookies(service, content)
    count, domains = cookie_manager.summarize(content)
    os.remove(path)
    print(f"stored as {cookie_manager.yt_label(service)}: {count} cookies ({', '.join(domains[:4])}); file deleted. "
          f"{len(saved) + 1} YouTube account(s) on this machine now.")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(1)
    sys.exit(asyncio.run(main(sys.argv[1])))
