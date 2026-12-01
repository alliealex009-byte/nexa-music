"""Check a song file for quality problems:  python tools/audiocheck.py data/cache/a_XXXX.m4a

Prints codec, bitrate, sample rate and flags clipping (distortion), a hot start (click) and silence gaps.
Needs ffmpeg + ffprobe (both are in the bot's Docker image):
  sudo docker compose exec nexa-music python tools/audiocheck.py /app/data/cache/<file>
"""
import json
import re
import subprocess
import sys


def probe(path: str) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                          "stream=codec_name,sample_rate,channels,bit_rate:format=duration,bit_rate",
                          "-of", "json", path], capture_output=True, text=True, check=True).stdout
    d = json.loads(out)
    s = (d.get("streams") or [{}])[0]
    kbps = int(s.get("bit_rate") or d.get("format", {}).get("bit_rate") or 0) // 1000
    return {"codec": s.get("codec_name"), "sample_rate": int(s.get("sample_rate") or 0),
            "channels": s.get("channels"), "kbps": kbps, "duration": float(d.get("format", {}).get("duration") or 0)}


def _astats(path: str, extra: list[str] | None = None) -> dict:
    cmd = ["ffmpeg", "-v", "info", "-nostats", *(extra or []), "-i", path, "-af",
           "astats=metadata=0:reset=0", "-f", "null", "-"]
    text = subprocess.run(cmd, capture_output=True, text=True).stderr
    overall = text.split("Overall")[-1]
    def num(key):
        m = re.search(key + r":\s*(-?[\d.]+|-?inf)", overall)
        return float(m.group(1)) if m else None
    return {"peak_db": num("Peak level dB"), "peak_count": num("Peak count"), "flat": num("Flat factor"),
            "rms_db": num("RMS level dB")}


def analyze(path: str) -> dict:
    info = probe(path)
    whole = _astats(path)
    start = _astats(path, ["-t", "0.25"])
    silences = re.findall(r"silence_duration:\s*([\d.]+)", subprocess.run(
        ["ffmpeg", "-v", "info", "-i", path, "-af", "silencedetect=noise=-50dB:d=1.5", "-f", "null", "-"],
        capture_output=True, text=True).stderr)
    problems = []
    if whole["peak_db"] is not None and whole["peak_db"] >= -0.1 and (whole["flat"] or 0) > 1:
        problems.append("clipping: the song is mastered too hot (peaks at 0 dB) - it sounds distorted")
    if start["rms_db"] is not None and whole["rms_db"] is not None and start["rms_db"] > whole["rms_db"] + 6:
        problems.append("hot start: the first 0.25 s is much louder than the song (click/distortion at the beginning)")
    if info["kbps"] and info["kbps"] < 96:
        problems.append(f"low bitrate: only {info['kbps']} kbps")
    if info["sample_rate"] and info["sample_rate"] < 44100:
        problems.append(f"low sample rate: {info['sample_rate']} Hz")
    if silences:
        problems.append(f"{len(silences)} silent gap(s) longer than 1.5 s inside the file")
    return {**info, **{"peak_db": whole["peak_db"], "flat_factor": whole["flat"]}, "problems": problems}


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    r = analyze(sys.argv[1])
    for k, v in r.items():
        if k != "problems":
            print(f"{k:12} {v}")
    print("RESULT       " + ("OK - the file itself is clean" if not r["problems"] else ""))
    for p in r["problems"]:
        print(" -", p)
