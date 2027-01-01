"""Can this server get the sound of a stream that's still live, from before now? "Catch me up" needs that.

    python yousnr.py live-check VIDEO     (also /api/live-check/VIDEO, for streams that showed the "still live" page)

Tries each way yt-dlp has for a few seconds and says how much of the stream it got. Nothing is kept or transcribed."""
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import correct

WAYS = (("from the start", None, True), ("from the start, android_vr", "android_vr", True),
        ("from the start, web_safari", "web_safari", True), ("from the start, tv", "tv", True),
        ("from the start, mweb", "mweb", True), ("from the start, web_embedded", "web_embedded", True))
HLS = (None, "web_safari", "mweb", "tv", "android_vr", "web_embedded")
SECONDS = 25


def _net(opts):
    a = []
    if opts.get("proxy"):
        a += ["--proxy", opts["proxy"]]
    if opts.get("source_address"):
        a += ["--source-address", opts["source_address"]]
    return a


def _audio_seconds(path):
    """How many seconds of sound are in a half-finished download."""
    p = subprocess.run([correct.ffmpeg(), "-hide_banner", "-i", str(path), "-vn", "-f", "null", "-"],
                       capture_output=True, text=True, timeout=120)
    m = re.findall(r"time=(\d+):(\d+):(\d+)", p.stderr)
    return int(m[-1][0]) * 3600 + int(m[-1][1]) * 60 + int(m[-1][2]) if m else 0


def from_start(vid, client, net):
    tmp = Path(tempfile.mkdtemp(prefix="livecheck"))
    try:
        args = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--newline", "--live-from-start", "-N", "8", "-f", "ba/b",
                "--no-part", "-o", str(tmp / "a.%(ext)s"), *_net(net)]
        if client:
            args += ["--extractor-args", f"youtube:player_client={client}"]
        t0 = time.time()
        p = subprocess.Popen(args + [f"https://www.youtube.com/watch?v={vid}"], stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True)
        try:
            out, _ = p.communicate(timeout=SECONDS + 20)
        except subprocess.TimeoutExpired:
            p.terminate()
            try:
                out, _ = p.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                out, _ = p.communicate()
        took = time.time() - t0
        files = [f for f in tmp.glob("*") if f.suffix != ".ytdl"]
        big = max(files, key=lambda f: f.stat().st_size, default=None)
        lines = [x for x in (out or "").splitlines() if x.strip()]
        errors = [x for x in lines if "ERROR" in x]
        return {"took": round(took), "bytes": sum(f.stat().st_size for f in files),
                "audio_seconds": _audio_seconds(big) if big and big.stat().st_size > 20000 else 0,
                "said": (errors or lines[-1:] or [""])[0][:220]}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def hls_window(vid, client, net, get):
    """How far back the stream's own playlist goes, in seconds."""
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, **net}
    if client:
        opts["extractor_args"] = {"youtube": {"player_client": [client]}}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False, process=False)
    formats = list(info.get("formats") or [])
    m3u8 = [f for f in formats if "m3u8" in (f.get("protocol") or "")]
    r = {"formats": len(formats), "hls": len(m3u8)}
    if m3u8:
        text = get(min(m3u8, key=lambda f: f.get("tbr") or f.get("height") or 0)["url"]).decode("utf-8", "replace")
        r["seconds_back"] = round(sum(float(x) for x in re.findall(r"#EXTINF:([\d.]+)", text)))
    return r


def check(vid, net, get, say=lambda r: None):
    r = {"video": vid, "at": time.strftime("%Y-%m-%d %H:%M:%S"), "done": False, "ways": {}}
    for client in HLS:
        name = f"playlist, {client or 'default'}"
        try:
            r["ways"][name] = hls_window(vid, client, net, get)
        except Exception as e:
            r["ways"][name] = {"error": f"{e.__class__.__name__}: {e}"[:220]}
        say(r)
    for name, client, _ in WAYS:
        try:
            r["ways"][name] = from_start(vid, client, net)
        except Exception as e:
            r["ways"][name] = {"error": f"{e.__class__.__name__}: {e}"[:220]}
        say(r)
    r["done"] = True
    say(r)
    return r


if __name__ == "__main__":
    print(json.dumps(check(sys.argv[1], {}, lambda u: b""), indent=1))
