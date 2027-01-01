import asyncio, os, sys, tempfile, threading
from http.server import BaseHTTPRequestHandler, HTTPServer
sys.path.insert(0, "/tmp")
import pre  # noqa
import config
from services import aaru

SEEN = {}

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        SEEN["auth"] = self.headers.get("Authorization")
        if self.path.startswith("/health") or self.path.startswith("/ready"):
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers(); self.wfile.write(b"{}"); return
        if self.headers.get("Authorization") != "Bearer goodkey":
            self.send_response(401); self.end_headers(); return
        if "notfound" in self.path.replace("_", "").lower() or "video_id=nnnnnnnnnnn" in self.path:
            self.send_response(404); self.end_headers(); return
        self.send_response(200); self.send_header("Content-Type", "audio/mpeg"); self.end_headers(); self.wfile.write(b"x" * 50000)

def test_aaru_download_notfound_badkey():
    srv = HTTPServer(("127.0.0.1", 0), H); threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}"
    config.CACHE_DIR = tempfile.mkdtemp(); config.AARU_URL = config.AARU_KEY = ""
    aaru.EXTRA[:] = [{"name": "good", "url": url, "key": "goodkey"}]
    async def go():
        p = await aaru.fetch("abcdefghijk")
        assert p and p.endswith("a_abcdefghijk.mp3") and os.path.getsize(p) == 50000 and SEEN["auth"] == "Bearer goodkey"
        assert not [f for f in os.listdir(config.CACHE_DIR) if f.endswith(".part")]
        assert await aaru.fetch("nnnnnnnnnnn") is None and aaru.usable()          # 404: not the node's fault
        assert await aaru.fetch("bad") is None                                    # not a video id
        aaru.EXTRA[:] = [{"name": "bad", "url": url, "key": "wrongkey"}]
        assert await aaru.fetch("abcdefghijk") is None and not aaru.usable()      # rejected key: node rests
        assert "goodkey" not in aaru.describe()
        aaru.EXTRA[:] = [{"name": "good", "url": url, "key": "goodkey"}]; aaru._state.clear()
        assert "test song downloaded" in await aaru.test()
    asyncio.run(go())

if __name__ == "__main__":
    test_aaru_download_notfound_badkey(); print("ok test_aaru_download_notfound_badkey")
