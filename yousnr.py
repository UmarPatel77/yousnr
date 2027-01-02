#!/usr/bin/env python3
"""
YouSNR (yousnr.com) — static YouTube-style transcript pages for GitHub Pages.

  python yousnr.py add <url-or-id> [more ...] [--lang en]   fetch from YouTube, save, build
  python yousnr.py paste <url-or-id> [file.txt]             build from a transcript copied off YouTube
                                                             (no file = read the clipboard)
  python yousnr.py build                                    rebuild every page from data/
  python yousnr.py serve [--port 8787]                      on-demand server: any video, fetched on first visit
  python yousnr.py remove <url-or-id> [more ...]            delete videos from the site
  python yousnr.py signin                                   sign YouSNR's browser in to YouTube (optional)
  python yousnr.py correct <video> [--full]                 fix likely mistakes with speech recognition
  python yousnr.py speakers <video> [--show]                work out who says what (the Speakers tab)
  python yousnr.py usage | bakeoff <video>                  spending this month | compare the engines
  python yousnr.py upgrade [--dry-run]                      bring older videos up to the current checking rules
  python yousnr.py autostart on|off                         always on: start with Windows, no window
  python yousnr.py start | stop | status                    turn the background server on / off / check it
  python yousnr.py check-youtube [video]                    can this computer reach YouTube? (cloud servers)

Data lives in data/<ID>.json; the site is generated into docs/ (GitHub Pages source).
Run `add` from your own computer: YouTube blocks most cloud/CI IPs, including GitHub Actions.
"""
import argparse, collections, datetime, html, itertools, json, os, re, subprocess, sys, threading, time, urllib.parse, urllib.request
from pathlib import Path

try:
    import correct as acc                      # accuracy layer (correct.py next to this file)
except Exception:                              # pragma: no cover
    acc = None
import excerpt                                 # "In their words" (excerpt.py next to this file)
import frames                                  # video frames for each line (frames.py)
import catchup                                 # Catch me up: paid catch-ups on live streams (catchup.py)
import card                                    # share cards: link previews show the excerpt (card.py)
import speakers                                # who says what in a conversation: the Speakers tab (speakers.py)

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DOCS = ROOT / "docs"
TEMPLATES = ROOT / "templates"
SITE = "https://yousnr.com"
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

NOWIN = 0x08000000 if os.name == "nt" else 0      # CREATE_NO_WINDOW: helper programs never flash a black window
RUN = ROOT / "run"                                # process IDs and the stop signal for background mode (not committed)
LOG = ROOT / "yousnr.log"                         # what background mode would have printed


def write_atomic(path, text):
    """Write a file so a reader (or a sudden power-off) never sees half of it."""
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    for i in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:          # Windows: another thread is reading it this instant
            time.sleep(0.05 * (i + 1))
    path.write_text(text, encoding="utf-8")
    tmp.unlink(missing_ok=True)


class LogFile:
    """Stands in for the screen when YouSNR runs in the background: every line goes to yousnr.log
    with the date and time. The file is opened and closed for each line, so you can open it in
    Notepad any time, and it's renamed to yousnr.log.old when it passes 5 MB."""
    closed = False
    encoding = "utf-8"

    def __init__(self, path=LOG, max_bytes=5_000_000):
        self.path, self.max, self.buf, self.lock = Path(path), max_bytes, "", threading.Lock()

    def write(self, s):
        with self.lock:
            self.buf += s
            if "\n" not in self.buf:
                return len(s)
            *lines, self.buf = self.buf.split("\n")
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            text = "".join(f"{stamp}  {l.rstrip()}\n" if l.strip() else "\n" for l in lines)
            try:
                if self.path.exists() and self.path.stat().st_size > self.max:
                    os.replace(self.path, self.path.with_name(self.path.name + ".old"))
            except OSError:
                pass
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    f.write(text)
            except OSError:
                pass
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return False

    def fileno(self):
        import io
        raise io.UnsupportedOperation("fileno")


def use_log_file(path=LOG):
    sys.stdout = sys.stderr = LogFile(path)


def load_windows_user_env():
    """Keys saved with `setx` live in the registry. A window opened earlier, or a program started by
    Windows at sign-in, may not have them yet, so read them from there when they're missing."""
    if os.name != "nt":
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
            i = 0
            while True:
                try:
                    name, value, kind = winreg.EnumValue(k, i)
                except OSError:
                    break
                i += 1
                if (name.upper().startswith("YOUSNR_") or name.upper().endswith("_API_KEY")) and name not in os.environ:
                    os.environ[name] = os.path.expandvars(value) if kind == winreg.REG_EXPAND_SZ else str(value)
    except Exception:
        pass


def load_env_file():
    """On a Linux server the keys live in ~/.config/yousnr.env (private, outside the project); the service
    reads it, and so do commands you type, like `status` or `correct`."""
    f = Path(os.environ.get("YOUSNR_ENV_FILE") or Path.home() / ".config" / "yousnr.env")
    try:
        lines = f.read_text(encoding="utf-8").splitlines()
    except Exception:
        return
    for line in lines:
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            k, v = k.strip(), v.strip().strip('"').strip("'")
            if k and v and k not in os.environ:
                os.environ[k] = v


def read_pid(f):
    try:
        return int(Path(f).read_text(encoding="utf-8").split()[0])
    except Exception:
        return None


def process_name(pid):
    """What's running under this process ID ('python.exe', 'cloudflared.exe', a command line on Linux), or None."""
    if not pid:
        return None
    if os.name == "nt":
        try:
            r = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                               capture_output=True, text=True, timeout=20, creationflags=NOWIN)
        except Exception:
            return None
        m = re.match(r'"([^"]+)","(\d+)"', r.stdout.strip())
        return m.group(1).lower() if m and int(m.group(2)) == pid else None
    try:
        cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode("utf-8", "replace").strip()
        return cmd or None
    except Exception:
        return None


def alive(pidfile, looks_like):
    """The process ID in pidfile, if that process is still running and is the kind we expect."""
    pid = read_pid(pidfile)
    name = process_name(pid)
    return pid if name and any(w in name for w in looks_like) else None


def kill(pid, tree=False):
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/F"] + (["/T"] if tree else []),
                       capture_output=True, timeout=30, creationflags=NOWIN)
    else:
        import signal
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass


# ---------------------------------------------------------------- helpers

def video_id(s):
    """Accept a bare ID or any common YouTube / yousnr / yoursnr URL form."""
    s = s.strip()
    if ID_RE.match(s):
        return s
    u = urllib.parse.urlparse(s if "://" in s else "https://" + s)
    q = urllib.parse.parse_qs(u.query).get("v")
    if q and ID_RE.match(q[0]):
        return q[0]
    for part in reversed([p for p in u.path.split("/") if p]):
        if ID_RE.match(part):
            return part
    sys.exit(f"Can't find an 11-character video ID in: {s}")


def ts(seconds):
    """YouTube transcript-panel style: floored, m:ss under an hour, h:mm:ss after."""
    t = int(seconds)
    h, m, s = t // 3600, t % 3600 // 60, t % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def parse_ts(s):
    parts = [int(p) for p in s.split(":")]
    total = 0
    for p in parts:
        total = total * 60 + p
    return total


def clean(text):
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def chapters_from_description(desc):
    """YouTube's own rules: first stamp is 0:00, at least 3, each at least 10s long."""
    out = []
    for line in (desc or "").splitlines():
        m = re.match(r"^\s*[\[(]?((?:\d+:)?\d{1,2}:\d{2})[\])]?\s*[-–—:|.]?\s*(.+?)\s*$", line)
        if m:
            out.append({"start": parse_ts(m.group(1)), "title": m.group(2)})
    if len(out) < 3 or out[0]["start"] != 0:
        return []
    starts = [c["start"] for c in out]
    if any(b - a < 10 for a, b in zip(starts, starts[1:])):
        return []
    return out


# ---------------------------------------------------------------- fetching

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36")


def yt_proxy():
    """YOUSNR_PROXY sends only the YouTube traffic through a proxy, e.g. Cloudflare WARP on a cloud
    server (socks5://127.0.0.1:40000), because YouTube blocks data-centre addresses. The speech
    APIs, GitHub and the Cloudflare Tunnel still go direct. Empty (the default) = no proxy."""
    return os.environ.get("YOUSNR_PROXY", "").strip()


def yt_ipv4():
    """YOUSNR_PROXY_IPV4=1: reach YouTube over IPv4 through the proxy (WARP's IPv4 and IPv6 exits can be
    treated differently by YouTube; `check-youtube` shows which works)."""
    return os.environ.get("YOUSNR_PROXY_IPV4", "").strip().lower() in ("1", "true", "yes", "on")


WARP_ROTATE_EVERY = 20 * 60     # at most one new WARP address per 20 minutes
_warp = {"lock": threading.Lock(), "last": 0.0}


def warp_exit():
    """(address YouTube sees, "on" when it's a WARP address), through YOUSNR_PROXY."""
    try:
        import requests
        r = requests.get("https://www.cloudflare.com/cdn-cgi/trace", proxies=yt_requests_proxies(), timeout=15)
        kv = dict(line.split("=", 1) for line in r.text.splitlines() if "=" in line)
        return kv.get("ip"), kv.get("warp")
    except Exception:
        return None, None


def rotate_warp(fetcher=None, log=print):
    """YouTube's bot check is mostly about the address it sees. Cloudflare WARP (proxy mode, so SSH is never
    touched) gets a new one when it reconnects. At most once per WARP_ROTATE_EVERY, and never in the middle of
    a YouTube fetch. Returns True if YouTube now sees a different address."""
    import shutil
    p = yt_proxy() or ""
    if "127.0.0.1" not in p or not shutil.which("warp-cli"):
        return False
    with _warp["lock"]:
        if time.time() - _warp["last"] < WARP_ROTATE_EVERY:
            return False
        _warp["last"] = time.time()
        lock = getattr(fetcher, "lock", None)
        if lock is not None and not lock.acquire(timeout=300):
            return False
        try:
            old, _ = warp_exit()
            for step in ("disconnect", "connect"):
                subprocess.run(["warp-cli", "--accept-tos", step], capture_output=True, timeout=30)
                time.sleep(2)
            new, on = None, None
            for _ in range(15):
                new, on = warp_exit()
                if on == "on":
                    break
                time.sleep(2)
            if on == "on":
                log(f"      · new WARP connection: YouTube sees {new} (was {old or '?'})")
            else:
                log("      ! WARP didn't come back after reconnecting; check with: warp-cli status")
            return bool(on == "on" and new and new != old)
        finally:
            if lock is not None:
                lock.release()


def yt_requests_proxies():
    p = yt_proxy()
    if p and not yt_ipv4():
        p = p.replace("socks5://", "socks5h://", 1)           # socks5h: the proxy looks up names too
    return {"http": p, "https": p} if p else {}             # socks5: names looked up here, IPv4 only


def yt_dlp_net_opts():
    """Network options for yt-dlp: the proxy, and IPv4 if asked."""
    o = {}
    if yt_proxy():
        o["proxy"] = yt_proxy()
    if yt_ipv4():
        o["source_address"] = "0.0.0.0"
    return o


def transcript_api():
    from youtube_transcript_api import YouTubeTranscriptApi
    px = yt_requests_proxies()
    if not px:
        return YouTubeTranscriptApi()
    from youtube_transcript_api.proxies import GenericProxyConfig
    return YouTubeTranscriptApi(proxy_config=GenericProxyConfig(http_url=px["http"], https_url=px["https"]))


def _json_after(page, marker):
    i = page.find(marker)
    if i < 0:
        return None
    try:
        return json.JSONDecoder().raw_decode(page, page.index("{", i))[0]
    except ValueError:
        return None


def meta_from_player(pr):
    """Title, channel, date, length, category and music flag from YouTube's player data."""
    vd = (pr or {}).get("videoDetails") or {}
    if not vd.get("title"):
        return {}
    mf = ((pr or {}).get("microformat") or {}).get("playerMicroformatRenderer") or {}
    m = dict(title=vd["title"], channel=vd.get("author", ""),
             published=(mf.get("publishDate") or mf.get("uploadDate") or "")[:10].replace("-", ""),
             description=vd.get("shortDescription", ""), duration=int(vd.get("lengthSeconds") or 0),
             category=mf.get("category", ""), music_type=vd.get("musicVideoType", ""))
    m["chapters"] = chapters_from_description(m["description"])
    sb = (((pr or {}).get("storyboards") or {}).get("playerStoryboardSpecRenderer") or {}).get("spec") or (pr or {}).get("sb")
    if sb:
        m["storyboard_spec"] = sb                # YouTube's preview frames (frames.py)
    return m


BROWSER_META = {}     # filled by fetch_browser: what the real browser saw, for when plain requests are blocked


def fetch_metadata(vid):
    """Title, channel, date, chapters. One plain request to the watch page; yt-dlp only if that fails.
    Where YouTube blocks plain requests (cloud servers), the browser fills these in later."""
    global PLAIN_REFUSED_UNTIL
    meta = {"id": vid, "title": "", "channel": "", "published": "", "description": "", "chapters": []}
    bot_check, paused = False, time.time() < PLAIN_REFUSED_UNTIL
    try:
        if paused:                    # the browser fills in the rest, as it would have after another refusal
            raise RuntimeError("YouTube refuses plain requests from here")
        import requests
        sess = requests.Session()
        sess.headers.update({"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"})
        sess.cookies.set("SOCS", "CAI", domain=".youtube.com")
        sess.proxies.update(yt_requests_proxies())
        sess.cookies.set("PREF", f"hl=en&gl={os.environ.get('YOUSNR_YT_REGION', 'US')}", domain=".youtube.com")
        page = sess.get(f"https://www.youtube.com/watch?v={vid}&hl=en&gl={os.environ.get('YOUSNR_YT_REGION', 'US')}",
                        timeout=20).text
        m = meta_from_player(_json_after(page, "ytInitialPlayerResponse = ") or {})
        if m:
            meta.update(m)
            return meta
        bot_check = "confirm you" in page and "not a bot" in page
    except Exception:
        pass
    try:
        if paused:
            raise RuntimeError("YouTube refuses plain requests from here")
        if bot_check:                 # yt-dlp would get the same "not a bot" page: skip straight to oEmbed
            raise RuntimeError("YouTube asked to confirm we're not a bot")
        import yt_dlp
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, **yt_dlp_net_opts()}
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
        meta.update(
            title=info.get("title") or "",
            channel=info.get("channel") or info.get("uploader") or "",
            published=info.get("upload_date") or "",
            description=info.get("description") or "",
            duration=info.get("duration"),
            chapters=[{"start": int(c["start_time"]), "title": c["title"]} for c in info.get("chapters") or []],
            category=(info.get("categories") or [""])[0],
            music_type="MUSIC_VIDEO_TYPE" if info.get("track") and info.get("artist") else "",
        )
    except Exception as e:  # last resort: oEmbed gives title + channel
        if "not a bot" in str(e).replace("’", "'"):
            PLAIN_REFUSED_UNTIL = time.time() + 3600
        if not paused:
            print(f"  metadata via yt-dlp failed ({e.__class__.__name__}); trying oEmbed", file=sys.stderr)
        try:
            import requests
            url = "https://www.youtube.com/oembed?format=json&url=" + urllib.parse.quote(
                f"https://www.youtube.com/watch?v={vid}")
            o = requests.get(url, timeout=15, proxies=yt_requests_proxies()).json()
            meta.update(title=o.get("title", ""), channel=o.get("author_name", ""))
        except Exception as e2:
            print(f"  oEmbed failed too ({e2.__class__.__name__})", file=sys.stderr)
    if not meta["chapters"]:
        meta["chapters"] = chapters_from_description(meta["description"])
    return meta


DIRECT_BLOCKED_UNTIL = 0.0
PLAIN_REFUSED_UNTIL = 0.0       # YouTube asked a plain request if it's a bot: until then, only ask for the title
FETCHING = {}         # video ID -> what's known so far while its transcript is being fetched (link previews use it)
_STEPS = {"t0": 0.0, "now": [], "last": None}     # where a new video's time goes; /api/health shows the last one


def step(what):
    _STEPS["now"].append([what, round(time.time() - _STEPS["t0"], 1)])


class DirectDownloadPaused(Exception):
    pass


class TranscriptNotLoaded(RuntimeError):
    """YouTube showed the video but no way we tried gave us its transcript. Not a "slow down": other
    videos still work, so this pauses only this video for a while instead of all new videos."""


class NobodyTalks(Exception):
    """Only background music, which YouTube's captions took for a few words."""


class MusicVideo(Exception):
    pass


class TranscriptsDisabled(Exception):
    """This video has no captions."""


class LiveVideo(Exception):
    """A livestream or premiere with no finished recording to read. reason: "live", "not_started", "just_ended" or
    "no_recording" (REASONS); started: when it went live, in Unix time, or 0."""
    def __init__(self, reason, started=0):
        super().__init__({"live": "it's still live", "not_started": "it hasn't started yet",
                          "no_recording": "YouTube kept no recording of it"}.get(
            reason, "it just ended, and YouTube is still captioning it"))
        self.reason, self.started = reason, started


class VideoUnavailable(Exception):
    """YouTube doesn't show this video to someone who isn't signed in: it doesn't exist, it's private..."""


# ---- Music: YouSNR is for talking ------------------------------------------------------------------------
# YouTube's labels only hint. Two settle it: an official music video or a song's "Art Track" (and the "- Topic"
# channels those live on). The others (the uploader's Music category, a video YouTube Music knows, a video that
# credits a song) also cover session breakdowns, interviews, lessons and reactions on music channels, so for
# those the transcript decides: a song's is [Music] tags, sung lines and a chorus that repeats word for word.
MUSIC_RULES = 2              # bump when these change: videos skipped under older rules are looked at again
SURE_MUSIC = {"MUSIC_VIDEO_TYPE_ATV", "MUSIC_VIDEO_TYPE_OMV"}
TALK_TITLE = re.compile(
    r"\b(break(s|ing)?[ -]?down|tutorial|interview|podcast|explain(s|ed|ing)?|how (i|to|we|he|she|they)|making of|"
    r"behind the|session|lessons?|masterclass|master class|reacts?|reaction|review|analysis|talks?|q ?& ?a|vlog|"
    r"documentary|commentary|deep dive|walk-?through|studio tour|in the studio|producer|production|mixing|mastering|"
    r"sound design|tips|teardown|story of|recreat(e|ing)|remake|from scratch|workflow|discuss(es|ing|ion)?)\b", re.I)
SONG_TITLE = re.compile(
    r"official (music )?(video|audio)|\bm/?v\b|lyrics?\b|visuali[sz]er|[(\[](audio|lyric|lyrics)[)\]]|music video|"
    r"\bft\.|\bfeat\.|\bprod\. ?by\b|\bremix\b|\bcover\b|\blive (at|from|in)\b|\bacoustic\b", re.I)
_SOUND_LINE = re.compile(r"^\W*[\[(][^\])]{0,40}[\])]\W*$")   # a line that's only [Music], (applause) ...


def music_hint(meta):
    """What YouTube's data says about music: (why, sure). sure: skip without looking. (None, False): nothing."""
    mt = meta.get("music_type") or ""
    if mt in SURE_MUSIC:
        return f"YouTube flags it as {mt}", True
    if (meta.get("channel") or "").endswith(" - Topic"):
        return "a '- Topic' music channel", True
    if mt and "PODCAST" not in mt:                     # podcasts on YouTube Music are flagged too: those are talk
        return f"YouTube flags it as {mt}", False
    if (meta.get("category") or "").lower() == "music":
        return "category: Music", False
    return None, False


def song_like(meta, segs):
    """Does this transcript read like a song rather than someone talking? Why, or None for talk."""
    lines = [(s.get("text") or "").strip() for s in segs or []]
    lines = [x for x in lines if x]
    said = [x for x in lines if not _SOUND_LINE.match(x)]
    words = re.findall(r"[^\W_]+(?:'[^\W_]+)?", " ".join(said).replace("♪", " ").lower())
    dur = float(meta.get("duration") or 0) or ((segs[-1].get("start") or 0) + (segs[-1].get("dur") or 0) if segs else 0)
    minutes = max(dur / 60, 0.5)
    if len(words) / minutes < 25:
        return f"hardly any words ({len(words)} in {minutes:.0f} min)"
    if sum("♪" in x for x in lines) >= 0.25 * len(lines):
        return "sung lines (♪)"
    # A chorus comes back after a verse: count runs of 5 words heard before, 40+ words earlier. (Captions that
    # write each line twice, and chants, repeat straight away, so they don't count.)
    last, back = {}, 0
    for i in range(len(words) - 4):
        g = " ".join(words[i:i + 5])
        if g in last and i - last[g] >= 40:
            back += 1
        last[g] = i
    repeat = back / max(1, len(words) - 4)
    if repeat >= 0.15:                                 # talk: under 4% (the site's 61 videos, Dec 2026)
        return f"a chorus: {repeat:.0%} of it repeats"
    title = meta.get("title") or ""
    if TALK_TITLE.search(title):
        return None
    if SONG_TITLE.search(title) and minutes <= 12:
        return "a song's title"
    if repeat >= 0.06 and minutes <= 8:
        return f"short, and {repeat:.0%} of it repeats"
    return None


# What YouTube's captions make of music when nobody talks: "Hey, hey, hey. Heat. Heat."
_NOISE = set("hey heat oh ooh ah uh um yeah yo woo whoa ha hmm mm la na da down up go baby everybody music applause".split())


def nobody_talks(segs):
    """True if the only words are the few that YouTube hears in background music."""
    said = re.findall(r"[^\W_]+", " ".join(re.sub(r"\[[^\[\]]*\]", " ", s.get("text") or "") for s in segs or []).lower())
    return len(said) >= 10 and sum(w in _NOISE for w in said) >= .95 * len(said)


def music_check(meta, segs=None):
    """Raise MusicVideo for a song. Without segs, only the sure signs count (it's checked again with them)."""
    why, sure = music_hint(meta)
    if not why:
        return
    if sure:
        raise MusicVideo(f"music video, skipped ({why})")
    if segs is None:
        return
    song = song_like(meta, segs)
    if song:
        raise MusicVideo(f"music video, skipped ({why}; {song})")
    print(f"  {why}, but it's someone talking, so it's kept")


def get_transcript(vid, lang="en", browser=True, show=False, player=False, allow_music=False):
    """Fetch one video end to end and save it. Returns the saved record."""
    meta = FETCHING[vid] = fetch_metadata(vid)
    step("title")
    try:
        return _get_transcript(vid, meta, lang, browser, show, player, allow_music)
    except Exception as e:
        if not getattr(e, "published", ""):
            try:
                e.published = meta.get("published") or (BROWSER_META.get(vid) or {}).get("published") or ""
                e.title = meta.get("title") or (BROWSER_META.get(vid) or {}).get("title") or ""
                e.category = meta.get("category") or (BROWSER_META.get(vid) or {}).get("category") or ""
            except Exception:
                pass
        BROWSER_META.pop(vid, None)
        LANG_INFO.pop(vid, None)
        raise
    finally:
        FETCHING.pop(vid, None)


def _get_transcript(vid, meta, lang, browser, show, player, allow_music):
    if not allow_music:
        music_check(meta)                      # official music videos and songs: no need to look further
    chapters, segs, track = [], None, None
    if browser:
        # An off-screen window; the same again, giving the page 15 seconds to settle first; then fully hidden.
        for attempt, patient in ([(False, False)] if show else [(True, False), (True, True), (False, True)]):
            try:
                segs, chapters, track, how = fetch_browser(vid, show=show, offscreen=attempt, patient=patient)
                print(f"  transcript: {how}, {len(segs)} lines (exactly YouTube's transcript panel)")
                break
            except ImportError:
                print("  (the transcript-panel method needs:  python -m pip install --user playwright)")
                break
            except (TranscriptsDisabled, VideoUnavailable, LiveVideo):
                raise                              # YouTube's own answer: there's nothing else to try
            except Exception as e:
                print(f"  transcript panel {'(off-screen window) ' if attempt else ''}failed: "
                      f"{e.__class__.__name__}: {str(e).splitlines()[0] if str(e) else ''}")
        if not segs:
            print("  falling back to the caption file")
    if not segs:
        global DIRECT_BLOCKED_UNTIL
        try:
            if player:
                raise DirectDownloadPaused("using the video player (--player)")
            if time.time() < DIRECT_BLOCKED_UNTIL:
                raise DirectDownloadPaused("direct downloads paused after YouTube refused one")
            segs, track = fetch_captions_fallback(vid, [lang, "en"])
            print(f"  transcript: caption file grouped like YouTube's panel ({len(segs)} lines)")
        except Exception as e:
            name = e.__class__.__name__
            if name in NO_TRANSCRIPT or name in UNAVAILABLE:
                raise
            # Usually YouTube refusing scripted caption downloads (429). A real browser playing the
            # video still gets them, so ask the video player for the captions instead.
            if name != "DirectDownloadPaused":
                DIRECT_BLOCKED_UNTIL = time.time() + 3600
                print(f"  direct caption download refused ({name}); using the video player for the next hour")
            try:
                segs, track = fetch_player_captions(vid, show=show)
                print(f"  transcript: video player captions grouped like YouTube's panel ({len(segs)} lines)")
            except ImportError:
                print("  (the player method needs:  python -m pip install --user playwright)")
                raise e
            except Exception as e2:
                if isinstance(e2, LiveVideo) or e2.__class__.__name__ in NO_TRANSCRIPT | UNAVAILABLE:
                    raise
                why2 = str(e2).splitlines()[0] if str(e2) else ""
                print(f"  player method failed too: {e2.__class__.__name__}: {why2}")
                try:                                   # last resort: the caption file through yt-dlp
                    segs, track = ytdlp_captions(vid, [lang, "en"])
                    print(f"  transcript: caption file via yt-dlp, grouped like YouTube's panel ({len(segs)} lines)")
                except Exception as e3:
                    print(f"  yt-dlp captions failed too: {e3.__class__.__name__}: "
                          f"{str(e3).splitlines()[0][:150] if str(e3) else ''}")
                    if "didn't play the video" in why2:  # the browser itself was turned away: a real block
                        raise RuntimeError("429 Too Many Requests (direct and player both refused)") \
                            if name == "DirectDownloadPaused" else e
                    # The browser got the video fine, so this isn't YouTube saying "slow down" (on a cloud
                    # server, plain caption downloads are always refused). Don't pause every new video.
                    raise TranscriptNotLoaded("no transcript from the panel, the player or the caption file") from None
    segs, track = ensure_original_language(vid, segs, track)
    plain = plain_captions(segs)
    if plain is not segs:
        print(f"  styled captions: kept each one once ({len(plain)} lines)")
        segs = plain
    seen = BROWSER_META.pop(vid, None)        # what the browser saw fills gaps a blocked plain request left
    if seen:
        for k, v in seen.items():
            if v and not meta.get(k):
                meta[k] = v
    if not allow_music:
        music_check(meta, segs)                # a Music-category video: the transcript decides
        if nobody_talks(segs):
            raise NobodyTalks("only background music")
    d = meta
    d["description"] = (d.get("description") or "")[:5000]
    if chapters:
        d["chapters"] = chapters
    d.update(segments=segs, track=track, source="youtube")
    save(d)
    try:
        frames.from_video(d)
    except Exception:
        pass
    write_page(d)
    write_indexes()
    step("saved")
    return d


# ---- YouTube's own transcript panel ("Show transcript") -------------------
# The panel doesn't show the caption file. It asks YouTube for a pre-grouped transcript
# (~6 s per line for auto captions, YouTube's own timestamp labels, chapter headings in
# between). Since 2026 YouTube only answers that request for a real browser
# (FAILED_PRECONDITION otherwise), so we open the video in a hidden Chrome/Edge,
# press "Show transcript", and read the browser's own copy of the answer.

DEBUG_DIR = None
BASE = os.environ.get("YOUSNR_YT_BASE", "https://www.youtube.com")   # overridable for tests
UI_LABELS = {"in this video", "chapters", "transcript", "show transcript", "search transcript",
             "search in video", "key concepts", "sync to video time"}


def _dump(name, obj):
    if DEBUG_DIR:
        DEBUG_DIR.mkdir(exist_ok=True)
        data = obj if isinstance(obj, (str, bytes)) else json.dumps(obj, indent=1)
        (DEBUG_DIR / name).write_bytes(data if isinstance(data, bytes) else data.encode("utf-8"))


def _walk(o):
    """Yield (key, value) for every dict entry, at any depth."""
    if isinstance(o, dict):
        for k, v in o.items():
            yield k, v
            yield from _walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from _walk(v)


def _text(o):
    if o is None:
        return ""
    if isinstance(o, str):
        return o
    if not isinstance(o, dict):
        return ""
    if "simpleText" in o:
        return o["simpleText"]
    if "runs" in o:
        return "".join(r.get("text", "") for r in o["runs"])
    if isinstance(o.get("content"), str):
        return o["content"]
    for k in ("snippet", "headline", "title", "sectionHeaderViewModel", "sectionHeader", "text"):
        if k in o:
            t = _text(o[k])
            if t:
                return t
    return ""


PROFILE = ROOT / "browser-profile"     # YouSNR's own browser profile (cookies, optional YouTube sign-in)


class _Session:
    """A browser window for one job: .ctx is the context, .close() shuts everything down."""
    def __init__(self, ctx, browser, name):
        self.ctx, self.browser, self.name = ctx, browser, name

    def close(self):
        for x in (self.ctx, self.browser):
            try:
                if x is not None:
                    x.close()
            except Exception:
                pass


SANDBOX_FILE = RUN / "browser-sandbox.txt"     # for `status`: did the browser last run sandboxed, and if not why
_SANDBOX = {}                                    # this process: works=True/False once tried, why=reason it didn't


def sandbox_setting():
    """YOUSNR_BROWSER_SANDBOX: on (default; if this computer can't give Chromium its sandbox, run without
    it and warn), required (never run the browser without it), off."""
    v = os.environ.get("YOUSNR_BROWSER_SANDBOX", "on").strip().lower()
    if v in ("0", "off", "no", "false"):
        return "off"
    if v in ("required", "require", "strict"):
        return "required"
    return "on"


def _sandbox_error(e):
    s = str(e).lower()
    return "sandbox" in s or "user namespace" in s


def _sandbox_why(e):
    s = str(e)
    if "No usable sandbox" in s:
        return "No usable sandbox: Ubuntu blocks the user namespaces Chromium needs"
    if "as root" in s:
        return "running as root"
    line = next((l.strip() for l in s.splitlines() if "sandbox" in l.lower()), s.strip().splitlines()[0] if s.strip() else "")
    return line[:160]


def _sandbox_fix(why):
    if "namespace" in why and sys.platform.startswith("linux"):
        return "  Fix: bash deploy/browser-sandbox.sh"
    if "root" in why:
        return "  Fix: run YouSNR as a normal user, not root"
    return ""


def _note_sandbox(on, why=""):
    try:
        RUN.mkdir(exist_ok=True)
        write_atomic(SANDBOX_FILE, ("on" if on else "off" + (f": {why}" if why else "")) + "\n" + time.strftime("%Y-%m-%d %H:%M") + "\n")
    except Exception:
        pass


def _start_sandboxed(start):
    """start(sandbox) launches one browser; returns (it, sandboxed). Chromium's sandbox keeps a page that
    exploits a browser bug shut away from this computer's files and keys. Playwright leaves it off unless
    asked, so ask; if this computer can't provide it, fall back (once per run, with a warning)."""
    mode = sandbox_setting()
    if mode != "off" and _SANDBOX.get("works") is not False:
        try:
            it = start(True)
        except Exception as e:
            if mode == "required" or not _sandbox_error(e):
                raise
            _SANDBOX.update(works=False, why=_sandbox_why(e))
            print(f"    ! browser sandbox unavailable ({_SANDBOX['why']}); running without it." + _sandbox_fix(_SANDBOX["why"]))
        else:
            _SANDBOX["works"] = True
            _note_sandbox(True)
            return it, True
    it = start(False)
    _note_sandbox(False, "turned off by YOUSNR_BROWSER_SANDBOX=off" if mode == "off" else _SANDBOX.get("why", ""))
    return it, False


def _launch(p, show, offscreen=False):
    """Open Chrome/Edge looking like a normal browser rather than an automated one, inside Chromium's
    sandbox when this computer allows it (see _start_sandboxed).
    offscreen: a normal (non-headless) window parked off the screen.
    Uses YouSNR's saved profile only after `signin`; otherwise a fresh throwaway profile each time,
    so a stray Chrome left open can never block it."""
    args = ["--mute-audio", "--autoplay-policy=user-gesture-required", "--disable-blink-features=AutomationControlled"]
    if offscreen and not show:
        args += ["--window-position=-32000,-32000", "--window-size=1280,900"]
    headless = not (show or offscreen)
    common = dict(headless=headless, ignore_default_args=["--enable-automation"], args=args)
    if yt_proxy():                                   # Playwright wants the login apart from the address
        u = urllib.parse.urlsplit(yt_proxy())
        common["proxy"] = {"server": f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")}
        if u.username:
            common["proxy"].update(username=urllib.parse.unquote(u.username),
                                   password=urllib.parse.unquote(u.password or ""))
    view = dict(locale="en-US", viewport={"width": 1280, "height": 900})
    channels = ("chrome", "msedge", None)              # your installed Chrome, else Edge, else Playwright's
    tag = lambda sandboxed: ", sandboxed" if sandboxed else ", no sandbox"

    if (PROFILE / ".signed-in").exists():
        for channel in channels:
            def start(sb, channel=channel):
                ctx = p.chromium.launch_persistent_context(
                    str(PROFILE), **common, **view, chromium_sandbox=sb, **({"channel": channel} if channel else {}))
                try:
                    ctx.pages[0].evaluate("1") if ctx.pages else ctx.new_page().close()   # make sure it's alive
                except Exception:
                    ctx.close()
                    raise
                return ctx
            try:
                ctx, sb = _start_sandboxed(start)
                return _Session(ctx, None, (channel or "chromium") + ", signed-in profile" + tag(sb))
            except Exception:
                continue
        print("    · signed-in profile is busy or broken; using a fresh one")

    last = None
    for channel in channels:
        try:
            browser, sb = _start_sandboxed(lambda sb, channel=channel: p.chromium.launch(
                **common, chromium_sandbox=sb, **({"channel": channel} if channel else {})))
            return _Session(browser.new_context(**view), browser, (channel or "chromium") + tag(sb))
        except Exception as e:
            last = e
    if offscreen and not show:                       # no screen to put a window on: go fully hidden
        return _launch(p, False, False)
    if last is not None and _sandbox_error(last) and sandbox_setting() == "required":
        why = _sandbox_why(last)
        raise RuntimeError(f"browser sandbox unavailable ({why}) and YOUSNR_BROWSER_SANDBOX=required." + _sandbox_fix(why))
    raise RuntimeError(f"no browser found: install Chrome, or run  python -m playwright install chromium ({last})")


def signin():
    """Open YouSNR's saved browser profile so you can sign in to YouTube once; later runs reuse it."""
    from playwright.sync_api import sync_playwright
    PROFILE.mkdir(exist_ok=True)
    with sync_playwright() as p:
        ctx = None
        for channel in ("chrome", "msedge", None):
            try:
                ctx, _ = _start_sandboxed(lambda sb, channel=channel: p.chromium.launch_persistent_context(
                    str(PROFILE), headless=False, ignore_default_args=["--enable-automation"], chromium_sandbox=sb,
                    args=["--disable-blink-features=AutomationControlled"], **({"channel": channel} if channel else {})))
                break
            except Exception:
                continue
        if ctx is None:
            sys.exit("Couldn't open Chrome or Edge.")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://accounts.google.com/ServiceLogin?service=youtube&continue=https://www.youtube.com/")
        print("Sign in to YouTube in the window that opened, then close that window.")
        try:
            while ctx.pages:
                ctx.pages[0].wait_for_timeout(1000)
        except Exception:
            pass
        try:
            ctx.close()
        except Exception:
            pass
    (PROFILE / ".signed-in").write_text("1", encoding="utf-8")
    print("Saved. YouSNR will use this signed-in profile from now on (delete the browser-profile folder to undo).")


# Timestamps that are NOT transcript lines: video length on thumbnails, the player clock, chapter
# lists, timestamps in the description and comments. Ignore those everywhere.
_STAMPS_JS = r"""
const SKIP = '#movie_player, .html5-video-player, #related, ' +
  'ytd-watch-next-secondary-results-renderer, #comments, ytd-comments, ytd-thumbnail, yt-thumbnail-view-model, ' +
  'ytd-thumbnail-overlay-time-status-renderer, ytd-macro-markers-list-renderer, ytd-macro-markers-list-item-renderer, ' +
  '[target-id*="macro-markers"], [target-id*="chapters"], #description, ytd-text-inline-expander, ' +
  'ytd-structured-description-content-renderer, ytd-watch-metadata';
function transcriptStamps() {
  const re = /^(\d+:)?\d{1,2}:\d{2}$/, out = [];
  const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  for (let n; (n = walk.nextNode());) {
    const el = n.parentElement;
    if (el && re.test(n.nodeValue.trim()) && el.getClientRects().length && !el.closest(SKIP)) out.push(el);
  }
  const inPanel = out.filter(e => e.closest('ytd-engagement-panel-section-list-renderer'));
  return inPanel.length >= 3 ? inPanel : out;
}
"""

# Find the transcript on screen without relying on YouTube's element names: the smallest container
# holding most of the remaining timestamps is the transcript list. Read it.
_DOM_JS = "() => {" + _STAMPS_JS + r"""
  const stamps = transcriptStamps();
  if (stamps.length < 3) return {count: stamps.length, text: ''};
  const counts = new Map();
  for (const st of stamps) for (let e = st; e && e !== document.body; e = e.parentElement) counts.set(e, (counts.get(e) || 0) + 1);
  const need = Math.max(3, Math.floor(stamps.length * 0.7));
  let best = null, bestDepth = -1;
  for (const [e, c] of counts) {
    if (c < need) continue;
    let d = 0; for (let x = e; x; x = x.parentElement) d++;
    if (d > bestDepth) { best = e; bestDepth = d; }
  }
  return {count: stamps.length, text: best ? best.innerText : ''};
}"""

_COUNT_JS = "() => {" + _STAMPS_JS + " return transcriptStamps().length; }"

# YouTube picks dubbed audio and the transcript language partly from where it thinks the viewer is.
# Through a VPN like Cloudflare WARP that guess can be anywhere (it once served an English video's
# Arabic auto-dub transcript), so say outright: English interface, this region.
YT_REGION = os.environ.get("YOUSNR_YT_REGION", "US")


def yt_watch_url(vid):
    return f"{BASE}/watch?v={vid}&hl=en&gl={YT_REGION}"


def yt_cookies():
    return [{"name": "SOCS", "value": "CAI", "domain": ".youtube.com", "path": "/"},
            {"name": "PREF", "value": f"hl=en&gl={YT_REGION}", "domain": ".youtube.com", "path": "/"}]


_PLAYER_INFO_JS = r"""() => { try {
  const r = window.ytInitialPlayerResponse; if (!r) return null;
  const seen = {}, audio = [];
  for (const f of ((r.streamingData || {}).adaptiveFormats || [])) {
    const a = f.audioTrack;
    if (a && !seen[a.id]) { seen[a.id] = 1;
      audio.push({id: a.id || '', name: a.displayName || '', isDefault: !!a.audioIsDefault, dubbed: !!a.isAutoDubbed}); }
  }
  const ct = ((r.captions || {}).playerCaptionsTracklistRenderer || {}).captionTracks || [];
  let c = null; try { c = window.ytcfg && ytcfg.get('INNERTUBE_CONTEXT').client; } catch (e) {}
  return {videoDetails: r.videoDetails || null, microformat: r.microformat || null, audio: audio,
          captions: ct.map(x => ({code: x.languageCode || '', kind: x.kind || '',
                                  name: x.name ? (x.name.simpleText || (x.name.runs || []).map(t => t.text).join('')) : ''})),
          gl: c ? (c.gl || '') : '', hl: c ? (c.hl || '') : '',
          sb: ((r.storyboards || {}).playerStoryboardSpecRenderer || {}).spec || ''};
} catch (e) { return null } }"""

# Can this video be watched, and does it have captions? From the page itself and, once it's loaded, the player.
_STATE_JS = r"""() => { try {
  const p = document.getElementById('movie_player'), rs = [window.ytInitialPlayerResponse];
  try { rs.push(p && p.getPlayerResponse && p.getPlayerResponse()); } catch (e) {}
  const r0 = rs[0] || rs[1] || {}, s = r0.playabilityStatus || {}, v = r0.videoDetails || {};
  const b = (((r0.microformat || {}).playerMicroformatRenderer || {}).liveBroadcastDetails) || {};
  const at = x => Math.round(Date.parse(x || '') / 1000) || 0;
  return {status: s.status || '', reason: s.reason || '', live: !!(v.isLive || b.isLiveNow), upcoming: !!v.isUpcoming,
    was: !!v.isLiveContent, dvr: !!v.isPostLiveDvr, started: at(b.startTimestamp), ended: at(b.endTimestamp), tracks: Math.max(0, ...rs.map(r =>
    ((((r || {}).captions || {}).playerCaptionsTracklistRenderer || {}).captionTracks || []).length))};
} catch (e) { return null } }"""


JUST_ENDED = 2 * 86400        # how long after a stream YouTube may still be working on its recording and captions


def settled(state, known):
    """The answer YouTube's page already gives, as an exception to raise, or None: go and look for the transcript.
    known: YouTube gave us this video's title, so it exists."""
    state = state or {}
    status, why = state.get("status") or "", (state.get("reason") or "").replace("’", "'")
    started, ended = state.get("started") or 0, state.get("ended") or 0
    # First, because a stream can have live captions: a transcript made from those would stop in the middle, for good.
    if state.get("live") and not state.get("upcoming") and status in ("OK", "LIVE_STREAM_OFFLINE"):
        return LiveVideo("live", started)
    if status == "LIVE_STREAM_OFFLINE":
        return LiveVideo("just_ended" if ended or state.get("dvr") else "not_started", started)
    if status == "OK":
        recent = time.time() - ended < JUST_ENDED if ended else bool(state.get("dvr"))
        if recent and (state.get("dvr") or state.get("was") and not state["tracks"]):
            return LiveVideo("just_ended", started)
        return None if state["tracks"] else TranscriptsDisabled("this video has no captions")
    if re.search(r"(stream|event) recording is(n't| not) available", why, re.I):
        return LiveVideo("no_recording", started)
    if re.search(r"processing this video", why, re.I):        # for good, if the stream was too long to keep
        if not (started or ended or state.get("was") or state.get("dvr")):
            return TranscriptsDisabled(why)                   # an upload YouTube isn't done with
        over = ended or started
        return LiveVideo("no_recording" if over and time.time() - over > 7 * JUST_ENDED else "just_ended", started)
    # "Confirm you're not a bot" and "try again later" are about us, not the video. So might a bare "Video
    # unavailable" be, for a video that exists.
    if not status or re.search(r"not a bot|try again later|unusual traffic|went wrong|error occurred", why, re.I):
        return None
    if not known or re.search(r"private|your age|members|your country|removed|deleted|terminated|no longer", why, re.I):
        return VideoUnavailable(why or status)
    # Any other reason YouTube gives for not playing it is about this video. Trying on would end in a refusal that
    # looks like "slow down", and pause every new video for 15 minutes (Jan 1, 2027).
    if status == "UNPLAYABLE" and why and not re.fullmatch(r"(this )?video (is )?(unavailable|not available)\.?", why.strip(), re.I):
        return VideoUnavailable(why)
    return None


# Switch the player to the original audio track. YouTube's audio-track objects aren't documented, so
# match on any of their values (the track id like "en-US.4" or a name containing "original").
_ORIGINAL_AUDIO_JS = r"""(want) => {
  const p = document.getElementById('movie_player');
  if (!p || !p.getAvailableAudioTracks || !p.setAudioTrack) return 'no audio-track controls';
  const ts = p.getAvailableAudioTracks() || [];
  const desc = t => { const out = [], seen = new Set();
    const walk = (o, d) => { if (!o || d > 2 || seen.has(o)) return; seen.add(o);
      for (const k of Object.keys(o)) { const v = o[k];
        if (['string', 'number', 'boolean'].includes(typeof v)) out.push(String(v));
        else if (v && typeof v === 'object') walk(v, d + 1); } };
    walk(t, 0); return out.join(' '); };
  const ds = ts.map(desc);
  let i = want ? ds.findIndex(x => x.includes(want)) : -1;
  if (i < 0) i = ds.findIndex(x => /original/i.test(x));
  if (i < 0) return 'original track not found among ' + ts.length;
  try { p.setAudioTrack(ts[i]); } catch (e) { return 'switch failed: ' + e; }
  return 'switched to the original audio';
}"""

LANG_INFO = {}        # filled by fetch_browser: audio and caption tracks, for the language check


def audio_tracks(info):
    """(original, the one YouTube picked for this visitor) from the player's audio tracks, or Nones."""
    audio = (info or {}).get("audio") or []
    orig = next((a for a in audio if "original" in a["name"].lower()), None) \
        or next((a for a in audio if a["id"].endswith(".4")), None)
    picked = next((a for a in audio if a["isDefault"]), None)
    return orig, picked


def lang_code(track_id):
    return (track_id or "").split(".")[0].split("-")[0].lower()


_SCRIPTS = [("Arabic", "[\u0600-\u06ff\u0750-\u077f]"), ("Cyrillic", "[\u0400-\u04ff]"),
            ("CJK", "[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]"), ("Devanagari", "[\u0900-\u097f]"),
            ("Hebrew", "[\u0590-\u05ff]"), ("Greek", "[\u0370-\u03ff]"), ("Thai", "[\u0e00-\u0e7f]"),
            ("Latin", "[A-Za-z\u00c0-\u024f]")]
_LANG_SCRIPT = {"ar": "Arabic", "fa": "Arabic", "ur": "Arabic", "ps": "Arabic", "ru": "Cyrillic", "uk": "Cyrillic",
                "bg": "Cyrillic", "sr": "Cyrillic", "be": "Cyrillic", "kk": "Cyrillic", "mk": "Cyrillic",
                "mn": "Cyrillic", "zh": "CJK", "ja": "CJK", "ko": "CJK", "hi": "Devanagari", "mr": "Devanagari",
                "ne": "Devanagari", "he": "Hebrew", "iw": "Hebrew", "yi": "Hebrew", "el": "Greek", "th": "Thai"}


def script_of(text):
    counts = {name: len(re.findall(rx, text)) for name, rx in _SCRIPTS}
    name, n = max(counts.items(), key=lambda kv: kv[1])
    return name if n >= 20 else None


def language_score(text, code):
    """Share of words that are among the language's 300 most common: ~0.4+ for that language, low otherwise."""
    try:
        from wordfreq import top_n_list
        common = set(top_n_list(code, 300))
    except Exception:
        return None
    words = re.findall(r"[^\W\d_]+", text.lower())[:400]
    return sum(w in common for w in words) / len(words) if words else None


def wrong_language(segs, code, other_codes=()):
    """Why the transcript isn't in the video's original language `code`, or None if it looks right."""
    text = " ".join(s["text"] for s in segs[:80])
    want, got = _LANG_SCRIPT.get(code, "Latin"), script_of(text)
    if got and got != want:
        return f"it's in {got} script, but the original audio is {code}"
    if got == "Latin" and want == "Latin":
        own = language_score(text, code)
        if own is not None and own < 0.4:             # ~0.7 when it really is that language
            for other in other_codes:
                if other != code and _LANG_SCRIPT.get(other, "Latin") == "Latin":
                    sc = language_score(text, other)
                    if sc is not None and sc > max(0.35, 2 * own):
                        return f"it reads as {other}, but the original audio is {code}"
    return None


def fetch_original_captions(vid, code):
    """The original-language caption file, grouped like the panel: via youtube-transcript-api, else yt-dlp."""
    try:
        tl = transcript_api().list(vid)
        tr = next((t for t in tl if lang_code(t.language_code) == code and not t.is_generated), None) \
            or next((t for t in tl if lang_code(t.language_code) == code), None)
        if tr:
            raw = [(x.start, x.duration, clean(x.text)) for x in tr.fetch().snippets if clean(x.text)]
            if raw:
                return group_cues(raw), {"language": tr.language, "language_code": tr.language_code,
                                         "generated": tr.is_generated, "source": "captions-grouped"}
    except Exception:
        pass
    return ytdlp_captions(vid, [code], original_first=False)


def ytdlp_captions(vid, codes, original_first=True):
    """A caption file through yt-dlp (it goes through YOUSNR_PROXY, over IPv4 if asked), grouped like the
    panel. original_first: try the video's own language before `codes`. Manual captions before automatic."""
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, **yt_dlp_net_opts()}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
        own = lang_code(info.get("language") or "") if original_first else ""
        auto = info.get("automatic_captions") or {}
        if original_first and not own:                 # YouTube's own speech recognition is in the spoken language
            own = next((lang_code(k[:-5]) for k in auto if k.endswith("-orig")), "")
        for code in dict.fromkeys(c for c in [own, *codes] if c):
            for pool, generated in (("subtitles", False), ("automatic_captions", True)):
                tracks = info.get(pool) or {}
                key = next((k for k in tracks if k == f"{code}-orig"), None) \
                    or next((k for k in tracks if lang_code(k) == code), None)
                if not key or not tracks[key]:
                    continue
                fmt = next((f for f in tracks[key] if f.get("ext") == "json3"), tracks[key][0])
                body = y.urlopen(fmt["url"]).read().decode("utf-8", "replace")
                raw = parse_caption_body(body)
                if raw:
                    return group_cues(raw), {"language": key, "language_code": key, "generated": generated,
                                             "source": "yt-dlp-captions-grouped"}
    raise RuntimeError(f"no {'/'.join(c for c in [own, *codes] if c)} captions found")


def ensure_original_language(vid, segs, track):
    """If YouTube handed us a dubbed-language transcript, swap in the original-language captions."""
    info = LANG_INFO.pop(vid, None)
    orig, _ = audio_tracks(info)
    if not orig or len((info or {}).get("audio") or []) < 2:
        return segs, track                        # one audio track: nothing to mix up
    code = lang_code(orig["id"])
    others = {lang_code(a["id"]) for a in info["audio"]} | {lang_code(c["code"]) for c in info.get("captions") or []}
    why = wrong_language(segs, code, sorted(others - {code}))
    if not why:
        if track is not None:
            track.setdefault("language_code", code)
        return segs, track
    print(f"  transcript is in the wrong language ({why}); getting the original {code} captions instead")
    try:
        segs, track = fetch_original_captions(vid, code)
    except Exception as e:
        raise RuntimeError(f"YouTube gave a dubbed-language transcript and the original {code} captions "
                           f"couldn't be fetched ({e.__class__.__name__}: {str(e)[:120]})") from None
    print(f"  transcript: original {code} captions grouped like YouTube's panel ({len(segs)} lines)")
    return segs, track

_DURATION_JS = r"""() => { try { const r = window.ytInitialPlayerResponse || document.getElementById('movie_player').getPlayerResponse();
  return +r.videoDetails.lengthSeconds || 0; } catch (e) { const v = document.querySelector('video'); return v && isFinite(v.duration) ? v.duration : 0; } }"""

_OPEN_JS = r"""() => {
  const p = document.querySelector('ytd-engagement-panel-section-list-renderer[target-id="engagement-panel-searchable-transcript"]');
  if (p) { p.setAttribute('visibility', 'ENGAGEMENT_PANEL_VISIBILITY_EXPANDED'); return true; }
  return false;
}"""


# "Show transcript" is in the page even when the description isn't unfolded or something covers it.
_SHOW_JS = r"""() => {
  const b = [...document.querySelectorAll('ytd-watch-metadata button, ytd-video-description-transcript-section-renderer button')]
    .find(b => /show transcript/i.test(b.getAttribute('aria-label') || b.textContent || ''));
  if (b) b.click();
  return !!b;
}"""


def why_not(e):
    """Why a click didn't happen, in a few words, from Playwright's long message."""
    m = re.search(r"<([\w-]+)[^\n]* intercepts pointer events", str(e))
    return f"covered by {m[1]}" if m else "hidden" if "resolved to hidden" in str(e) else "not there"


def fetch_browser(vid, show=False, offscreen=False, patient=False):
    """The transcript from YouTube's own panel. patient: give the page far longer to settle before touching it."""
    from playwright.sync_api import sync_playwright
    replies, parsed, log = [], [], []

    def say(msg):
        log.append(msg)
        print(f"    · {msg}")

    with sync_playwright() as p:
        browser = _launch(p, show, offscreen)
        ctx = browser.ctx
        say(f"opened {browser.name}" + ("" if show else " (off-screen window)" if offscreen else " (hidden)"))
        step("browser open")
        try:
            if BASE.startswith("https://www.youtube.com"):
                ctx.add_cookies(yt_cookies())
            page = ctx.new_page()
        except Exception:
            browser.close()
            raise RuntimeError("the browser closed as soon as it opened") from None
        closed = []
        page.on("close", lambda *_: closed.append(True))
        page.on("crash", lambda *_: say("the YouTube tab crashed"))

        def on_response(r):
            if "/youtubei/" in r.url and r.request.method == "POST":
                try:
                    replies.append((r.url.split("?")[0].rsplit("/", 1)[-1], r.json()))
                except Exception:
                    pass
        page.on("response", on_response)

        def snapshot(tag):
            if DEBUG_DIR and not closed:
                try:
                    DEBUG_DIR.mkdir(exist_ok=True)
                    page.screenshot(path=str(DEBUG_DIR / f"{vid}.browser{tag}.png"))
                    _dump(f"{vid}.browser{tag}.html", page.content())
                except Exception:
                    pass

        def count():
            try:
                return page.evaluate(_COUNT_JS)
            except Exception:
                return -1

        best, dom, base_stamps, duration = ([], [], ""), None, 0, 0
        try:
            def ask(js):
                try:
                    return page.evaluate(js) or {}
                except Exception:
                    return {}

            page.goto(yt_watch_url(vid), wait_until="domcontentloaded", timeout=60000)
            step("page")
            info, state = ask(_PLAYER_INFO_JS), ask(_STATE_JS)
            if state.get("status") == "OK" and not state["tracks"] and not state.get("live"):
                page.wait_for_timeout(2500)          # the player may know of captions the page didn't mention
                state = ask(_STATE_JS)
            m = meta_from_player(info)
            if m:
                BROWSER_META[vid] = m
            if state.get("status") not in ("OK", "", None):
                step(f"YouTube says {state['status']}: {state['reason'][:80]}")
            no = settled(state, bool((FETCHING.get(vid) or {}).get("title")))
            if no:
                say(f"YouTube says: {state['status']} {state['reason']}".rstrip() + f", {state['tracks']} caption tracks")
                raise no
            try:
                # Not "#description": the first one on YouTube's page is an icon that never shows, and waiting for it
                # took the full 20 seconds, for every video (until Dec 24, 2026).
                page.wait_for_selector("ytd-watch-metadata:visible", timeout=20000)
                say("video page loaded")
            except Exception:
                say("video page loaded, but no description box found")
            page.wait_for_timeout(15000 if patient else 400)
            step("description")
            page.evaluate("() => { const v = document.querySelector('video'); if (v) v.pause(); }")
            info = info or ask(_PLAYER_INFO_JS)
            m = meta_from_player(info)
            if m:
                BROWSER_META[vid] = m
            if info:
                LANG_INFO[vid] = info
                orig, picked = audio_tracks(info)
                if len(info.get("audio") or []) > 1:
                    say(f"{len(info['audio'])} audio tracks; YouTube picked {picked['name'] if picked else '?'} "
                        f"(original: {orig['name'] if orig else '?'}; region {info.get('gl') or '?'})")
                    if orig and picked and orig["id"] != picked["id"]:
                        try:
                            for _ in range(20):                      # the player takes a moment to be ready
                                did = page.evaluate(_ORIGINAL_AUDIO_JS, orig["id"])
                                if did.startswith("switch"):
                                    break
                                page.wait_for_timeout(400)
                            say(did)
                            page.wait_for_timeout(1500)
                        except Exception as e:
                            say(f"couldn't switch the audio ({e.__class__.__name__})")
            base_stamps = max(count(), 0)
            try:
                duration = page.evaluate(_DURATION_JS) or 0
            except Exception:
                duration = 0

            def heard():                                 # YouTube's reply with the transcript is here
                while len(parsed) < len(replies):        # (read each reply once: some are big)
                    parsed.append(_parse_panel(replies[len(parsed)][1]))
                return any(x[0] for x in parsed)

            def opened():
                if heard():
                    return True
                if count() < base_stamps + 3:
                    return False
                for _ in range(12):                      # new timestamps on screen: their reply should be close
                    page.wait_for_timeout(250)
                    if heard():
                        return True
                return count() >= base_stamps + 3

            def click(target, secs):
                """Click it like a person would; if something's in the way, from the page itself. Returns a note."""
                target.first.wait_for(state="visible", timeout=secs * 1000)
                try:
                    target.first.click(timeout=2000)
                    return ""
                except Exception as e:
                    target.first.evaluate("e => e.click()")
                    return f" ({why_not(e)})"

            def run(js):
                if not page.evaluate(js):
                    raise RuntimeError("not there")

            def role(kind, name):
                return page.get_by_role(kind, name=re.compile(name, re.I))

            unfolded = False
            steps = [
                # ":visible" matters: YouTube keeps hidden copies of these around, often before the real one
                ('"...more"', lambda: click(page.locator("ytd-watch-metadata #expand:visible"), 5)),
                ('"Show transcript"', lambda: click(role("button", r"show transcript"), 5 if unfolded else 1)),
                ('"Show transcript" from the page', lambda: run(_SHOW_JS)),
                ('"Transcript" tab', lambda: click(role("tab", r"^transcript$"), 2)),
                ("transcript panel (direct)", lambda: run(_OPEN_JS)),
                ('"Transcript" button', lambda: click(role("button", r"^transcript$"), 2)),
            ]
            for name, press in steps:
                if closed or opened():
                    break
                try:
                    did, note = "clicked", press() or ""
                except Exception as e:
                    did, note = "no", f" ({why_not(e)})"
                say(f"{did} {name}{note}")
                step(f"{did} {name}{note}")
                if name == '"...more"':                      # the description itself has timestamps:
                    unfolded = did == "clicked"
                    page.wait_for_timeout(300)                # don't mistake those for the transcript
                    base_stamps = max(count(), base_stamps)
                    continue
                for _ in range(24 if did == "clicked" else 1):
                    if closed or opened():
                        break
                    page.wait_for_timeout(250)

            for _ in range(10):
                if closed or opened():
                    break
                page.wait_for_timeout(500)
            step("transcript")
            if not closed:
                page.wait_for_timeout(800)
                say(f"timestamps on screen: {count()} (before: {base_stamps}); YouTube replies: "
                    f"{', '.join(sorted({n for n, _ in replies})) or 'none'}")
            snapshot("")
            if DEBUG_DIR:
                for i, (name, body) in enumerate(replies):
                    _dump(f"{vid}.reply{i:02d}.{name}.json", body)

            heard()
            best = max(parsed, key=lambda r: len(r[0]), default=([], [], ""))
            at = next((i for i, r in enumerate(parsed) if r is best), None)
            if best[0] and not closed and (lines_lost(replies[at][1]) or hole(best[0]) is not None):
                was, n, lost = len(best[0]), len(replies), lines_lost(replies[at][1])
                for _ in range(2):
                    page.evaluate(_AGAIN_JS, vid)
                    page.wait_for_timeout(300)
                    heard()
                    for r in parsed[n:]:
                        best = fuller(best, r)
                    if len(best[0]) > was:
                        break
                say(f"lines seemed to be missing ({lost} by YouTube's count); asked again: {was} -> {len(best[0])} lines")
                step(f"asked again: {was} -> {len(best[0])} lines")
            if not best[0] and not closed:
                dom = page.evaluate(_DOM_JS)
        except (TranscriptsDisabled, VideoUnavailable):
            raise
        except Exception as e:
            snapshot(".error")
            if closed or "closed" in str(e).lower():
                raise RuntimeError("the browser window closed before the transcript was read "
                                   "(don't close it while it works; it closes itself)") from None
            raise
        finally:
            try:
                browser.close()
            except Exception:
                pass

    segs, chapters, label = best
    how = "browser (YouTube panel reply)"
    if not segs and dom:
        how = "browser (read from the panel on screen)"
        segs, chapters = parse_pasted(dom.get("text", ""))
        last = segs[-1]["start"] if segs else 0
        if segs and (len(chapters) > max(3, len(segs) // 2) or (duration > 120 and last < duration * 0.5)):
            raise RuntimeError(f"what's on screen doesn't look like the transcript ({len(segs)} lines up to "
                               f"{ts(last)} of {ts(duration)}, {len(chapters)} headings)")
        for s in segs:
            s["label"] = ts(s["start"])
    if not segs:
        raise RuntimeError("couldn't open the transcript panel (try --show to watch, --debug to save what happened)")
    track = {"language": label, "generated": "auto-generated" in label.lower() if label else None,
             "source": "youtube-panel"}
    return segs, chapters, track, how


def _parse_get_panel(resp):
    """YouTube's 2026 transcript panel ("In this video" → Transcript), delivered by youtubei/v1/get_panel:
    sections of macroMarkersPanelItemViewModel → timelineItemViewModel → transcriptSegmentViewModel,
    each section headed by a timelineChapterViewModel."""
    segs, chapters = [], []
    sections = [v for k, v in _walk(resp) if k == "itemSectionRenderer" and isinstance(v, dict)]
    for sec in sections:
        hdr = None
        for k, v in _walk(sec.get("header") or {}):
            if k == "timelineChapterViewModel" and isinstance(v, dict):
                hdr = clean(_text(v.get("title")))
                break
        first = True
        for it in sec.get("contents") or []:
            m = (it or {}).get("macroMarkersPanelItemViewModel") or {}
            tl = (m.get("item") or {}).get("timelineItemViewModel") or {}
            we = next((v for k, v in _walk(m.get("onTap") or {}) if k == "watchEndpoint" and isinstance(v, dict)), {})
            for ci in tl.get("contentItems") or []:
                t = (ci or {}).get("transcriptSegmentViewModel")
                if not t:
                    continue
                text = clean(_text(t.get("simpleText")) or _text(t.get("text")) or _text(t))
                label = t.get("timestamp") or tl.get("timestamp") or ""
                if not text:
                    continue
                if "startTimeSeconds" in we:
                    start = float(we["startTimeSeconds"])
                elif re.fullmatch(r"(\d+:)?\d{1,2}:\d{2}", label):
                    start = float(parse_ts(label))
                else:
                    continue
                if hdr and first:
                    chapters.append({"start": int(start), "title": hdr})
                    first = False
                segs.append({"start": start, "dur": None, "text": text, "label": label or ts(start)})
    segs.sort(key=lambda x: x["start"])
    for a, b in zip(segs, segs[1:]):
        a["dur"] = round(b["start"] - a["start"], 3)
    return segs, chapters


def lines_lost(resp):
    """How many of the panel's lines a reply is missing: YouTube numbers them from 0, headings included. Lines that
    came in a shape _parse_get_panel can't read count too."""
    items = [v for k, v in _walk(resp) if k == "macroMarkersPanelItemViewModel" and isinstance(v, dict)]
    known = [v for v in items if any(k in ("transcriptSegmentViewModel", "timelineChapterViewModel") for k, _ in _walk(v))]
    nums = {v["index"] for v in known if isinstance(v.get("index"), int)}
    return max(nums) + 1 - len(nums) if nums else 0


def hole(segs):
    """The first line that lasts far too long for its words and stops in the middle of a sentence, or None: the line
    after it is probably missing. (Now and then it's just someone pausing.)"""
    size = [len(s["text"].split()) for s in segs]
    lasts = [b["start"] - a["start"] for a, b in zip(segs, segs[1:])]
    for i, g in enumerate(lasts):
        if g <= 11 or not segs[i]["text"][-1:].isalpha():
            continue
        near = sorted(size[j] / max(.5, lasts[j]) for j in range(max(0, i - 6), min(len(lasts), i + 7)) if j != i)
        if len(near) >= 6 and near[len(near) // 2] > 2 and size[i] / g < .62 * near[len(near) // 6]:
            return i
    return None


# Ask YouTube for the panel's lines again, from its own page. (On Dec 28 and 29, 2026, its reply was missing 1 to 4
# lines from the middle of three videos; asked later, it gave them all.)
_AGAIN_JS = r"""async (vid) => { try {
  await fetch('/youtubei/v1/get_panel?prettyPrint=false', {method: 'POST', headers: {'content-type': 'application/json'},
    body: JSON.stringify({context: ytcfg.get('INNERTUBE_CONTEXT'), panelId: 'PAmodern_transcript_view',
      params: btoa('\xaa\x09\x0f\x0a\x0b' + vid + '\x18\x01')})});
  return true; } catch (e) { return false; } }"""


def fuller(first, second):
    """The second reply, if it's the same transcript as the first with more lines in it. Otherwise the first."""
    have, now = {s["text"] for s in first[0]}, {s["text"] for s in second[0]}
    return second if len(second[0]) > len(first[0]) and len(have & now) >= .8 * len(have) else first


def _parse_panel(resp):
    segs, chapters, label = [], [], ""
    if any(k == "transcriptSegmentViewModel" for k, _ in _walk(resp)):
        segs, chapters = _parse_get_panel(resp)
        if segs:
            return segs, chapters, label
    lists = [v for k, v in _walk(resp) if k == "initialSegments" and isinstance(v, list)]
    items = [next(iter(i.items())) for i in (lists[0] if lists else []) if isinstance(i, dict) and i]
    if not items:   # unknown newer layout: any object carrying startMs + text
        items = [(k, v) for k, v in _walk(resp) if isinstance(v, dict) and "startMs" in v
                 and any(x in v for x in ("snippet", "text", "title", "headline"))]
    for kind, r in items:
        if not isinstance(r, dict):
            continue
        if "Header" in kind:                                    # chapter heading in the panel
            t = clean(_text(r.get("snippet")) or _text(r))
            if t and "startMs" in r:
                chapters.append({"start": int(r["startMs"]) // 1000, "title": t})
            continue
        if "startMs" not in r:
            continue
        text = clean(_text(r.get("snippet")) or _text(r.get("text")))
        if not text:
            continue
        start, end = int(r["startMs"]) / 1000, int(r.get("endMs") or r["startMs"]) / 1000
        segs.append({"start": round(start, 3), "dur": round(end - start, 3), "text": text,
                     "label": _text(r.get("startTimeText")) or None})
    for k, v in _walk(resp):                                   # selected language, e.g. "English (auto-generated)"
        if k == "subMenuItems" and isinstance(v, list):
            sel = [i for i in v if i.get("selected")]
            if sel:
                label = _text(sel[0].get("title"))
                break
    return segs, chapters, label


# ---- captions through the real video player --------------------------------
# When YouTube rate-limits plain caption downloads from your IP, it usually still serves them to
# a real browser playing the video (those requests carry the player's own proof-of-origin token).
# So: open the video in a hidden Chrome/Edge, switch CC on, and keep the caption file the player loads.

def parse_caption_body(body):
    """Caption file (json3, srv3 or srv1) -> [(start_s, dur_s, text)], one entry per cue."""
    body = body.strip()
    cues = []
    if body.startswith("{"):
        for e in json.loads(body).get("events", []):
            if "segs" not in e:
                continue
            t = clean("".join(x.get("utf8", "") for x in e["segs"]))
            if t:
                cues.append((e["tStartMs"] / 1000, e.get("dDurationMs", 0) / 1000, t))
    elif 'format="3"' in body[:300]:
        for m in re.finditer(r"<p\b([^>]*)>(.*?)</p>", body, re.S):
            a = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
            t = clean(re.sub(r"<[^>]+>", "", m.group(2)))
            if t and "t" in a:
                cues.append((int(a["t"]) / 1000, int(a.get("d", 0)) / 1000, t))
    else:
        for m in re.finditer(r"<text\b([^>]*)>(.*?)</text>", body, re.S):
            a = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
            t = clean(html.unescape(re.sub(r"<[^>]+>", "", m.group(2))))
            if t and "start" in a:
                cues.append((float(a["start"]), float(a.get("dur", 0)), t))
    return cues


_CC_API_JS = r"""() => {
  const p = document.getElementById('movie_player'); if (!p) return 'no player';
  try { p.mute && p.mute(); } catch (e) {}
  try { p.loadModule && p.loadModule('captions'); } catch (e) {}
  try { p.toggleSubtitlesOn && p.toggleSubtitlesOn(); } catch (e) {}
  try { p.setOption && p.setOption('captions', 'reload', true); } catch (e) {}
  return 'ok';
}"""

_PLAY_JS = r"""() => { const p = document.getElementById('movie_player');
  try { p.mute(); p.playVideo(); } catch (e) { const v = document.querySelector('video'); if (v) { v.muted = true; v.play(); } } }"""

_TRACKS_JS = r"""() => { try {
  const r = window.ytInitialPlayerResponse || (document.getElementById('movie_player').getPlayerResponse());
  if (!r) return null;
  const ps = r.playabilityStatus || {};
  if (ps.status && ps.status !== 'OK') return {blocked: ps.status + ' ' + (ps.reason || '')};
  const t = ((r.captions || {}).playerCaptionsTracklistRenderer || {}).captionTracks;
  return (t || []).map(x => ({code: x.languageCode, kind: x.kind || '',
                              name: x.name ? (x.name.simpleText || (x.name.runs || []).map(r => r.text).join('')) : ''}));
} catch (e) { return null } }"""


def fetch_player_captions(vid, show=False, save_raw=False):
    from playwright.sync_api import sync_playwright
    got = []

    def say(msg):
        print(f"    · {msg}")

    with sync_playwright() as p:
        browser = _launch(p, show, offscreen=not show)
        ctx = browser.ctx
        try:
            if BASE.startswith("https://www.youtube.com"):
                ctx.add_cookies(yt_cookies())
            page = ctx.new_page()

            def on_response(r):
                if "/api/timedtext" in r.url and f"v={vid}" in r.url and r.status == 200:
                    try:
                        body = r.text()
                        if body.strip():
                            got.append((r.url, body))
                    except Exception:
                        pass
            page.on("response", on_response)

            page.goto(yt_watch_url(vid), wait_until="domcontentloaded", timeout=60000)
            try:
                page.wait_for_selector("#movie_player, .html5-video-player", timeout=20000)
            except Exception:
                say("no video player on the page")
            no = settled(page.evaluate(_STATE_JS), bool((FETCHING.get(vid) or {}).get("title")))
            if no:
                raise no
            tracks = page.evaluate(_TRACKS_JS)
            if isinstance(tracks, dict):                  # a bot check or error page, not "no captions"
                raise RuntimeError(f"YouTube didn't play the video for the browser ({tracks.get('blocked', '')[:120]})")
            if tracks == []:
                raise TranscriptsDisabled("this video has no captions")

            steps = [("CC button", lambda: page.locator(".ytp-subtitles-button").first.click(timeout=5000, force=True)),
                     ("player captions API", lambda: page.evaluate(_CC_API_JS)),
                     ("play muted", lambda: page.evaluate(_PLAY_JS)),
                     ("CC button again", lambda: page.locator(".ytp-subtitles-button").first.click(timeout=5000, force=True))]
            for name, act in steps:
                if got:
                    break
                try:
                    act()
                    say(f"tried {name}")
                except Exception:
                    say(f"couldn't use {name}")
                for _ in range(20):
                    if got:
                        break
                    page.wait_for_timeout(500)
            if not got:                                   # maybe an ad is playing first
                say("waiting for the video to start (ads?)")
                for _ in range(60):
                    if got:
                        break
                    try:
                        skip = page.locator(".ytp-skip-ad-button, .ytp-ad-skip-button, .ytp-ad-skip-button-modern")
                        if skip.count() and skip.first.is_visible():
                            skip.first.click(timeout=2000)
                            say("skipped an ad")
                        cc = page.locator(".ytp-subtitles-button[aria-pressed='false']")
                        if cc.count() and not page.locator(".ad-showing").count():
                            cc.first.click(timeout=2000, force=True)
                    except Exception:
                        pass
                    page.wait_for_timeout(1000)
        finally:
            try:
                browser.close()
            except Exception:
                pass

    if not got:
        raise RuntimeError("the video player didn't load any captions")
    if save_raw:
        out = ROOT / "debug" / "raw"
        out.mkdir(parents=True, exist_ok=True)
        for i, (u, b) in enumerate(got):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(u).query)
            tag = f"{vid}.player{i}.{(q.get('lang') or ['x'])[0]}{'.auto' if (q.get('kind') or [''])[0] == 'asr' else ''}"
            fmt = (q.get("fmt") or ["default"])[0]
            (out / f"{tag}.{fmt}.txt").write_text(b, encoding="utf-8")
            (out / f"{tag}.url.txt").write_text(re.sub(r"(pot|signature|sparams|ei|key)=[^&]+", r"\1=…", u), encoding="utf-8")
            say(f"saved debug/raw/{tag}.{fmt}.txt ({len(b):,} chars)")
    url, body = max(got, key=lambda g: len(g[1]))
    cues = parse_caption_body(body)
    if not cues:
        raise RuntimeError("the player's caption file was empty")
    q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    code, kind = (q.get("lang") or [""])[0], (q.get("kind") or [""])[0]
    name = next((t["name"] for t in (tracks or []) if t["code"] == code and t["kind"] == kind), "") or code
    say(f"got {len(cues)} caption cues ({name})")
    return group_cues(cues), {"language": name, "language_code": code, "generated": kind == "asr",
                              "source": "player-captions-grouped"}


def fetch_captions_fallback(vid, langs):
    """Plan B: the caption file (finer-grained than the panel), regrouped to roughly match it."""
    from youtube_transcript_api import YouTubeTranscriptApi
    tl = transcript_api().list(vid)
    try:
        tr = tl.find_manually_created_transcript(langs)
    except Exception:
        try:
            tr = tl.find_generated_transcript(langs)
        except Exception:
            tr = next(iter(tl))
    raw = [(s.start, s.duration, clean(s.text)) for s in tr.fetch().snippets if clean(s.text)]
    return group_cues(raw), {"language": tr.language, "language_code": tr.language_code,
                             "generated": tr.is_generated, "source": "captions-grouped"}


PANEL_MIN_CHARS = 100


def group_cues(raw, min_chars=PANEL_MIN_CHARS):
    """Rebuild the panel's lines from caption cues: YouTube glues whole cues together until a line
    reaches ~100 characters (matches every panel line checked so far, auto and creator captions)."""
    segs, cur = [], None
    for start, dur, text in raw:
        if cur and len(cur["text"]) < min_chars:
            cur["text"] += " " + text
            cur["dur"] = round(start + dur - cur["start"], 3)
        else:
            cur = {"start": round(start, 3), "dur": round(dur, 3), "text": text}
            segs.append(cur)
    for s in segs:
        s["label"] = ts(s["start"])
    return segs


# Styled captions (outlined, coloured, moving: MrBeast's, say) are made with YTSubConverter. It writes a caption once
# for every shadow it has, all at the same moment, and pads each row of words with zero-width spaces. As plain text
# that's every caption two or more times in a row, and that's how YouTube's own panel shows it.
_CAPTION_START = "\u200b\u200b\u200b \u200b"
_PADDING = re.compile(r" *\u200b(?: *\u200b)+ *")


def plain_captions(segs):
    """The lines of styled captions as plain text: every caption once, without the padding. Words said twice, in two
    captions, stay twice. Any other lines come back untouched."""
    if not any(_CAPTION_START in s["text"] for s in segs):
        return segs
    said = []                                          # (line, caption), every copy
    for i, s in enumerate(segs):
        for c in s["text"].split(_CAPTION_START):
            c = _PADDING.sub(" ", c).replace("\u200b", "").strip()
            if c:
                said.append((i, c))
    runs = [list(g) for _, g in itertools.groupby(said, key=lambda x: x[1])]
    often = collections.Counter(len(r) for r in runs if len(r) > 1)      # how many copies there usually are
    copies = often.most_common(1)[0][0] if often and sum(often.values()) * 10 >= len(runs) else 1
    lines = [[] for _ in segs]
    for r in runs:
        for i, c in r[::copies]:
            lines[i].append(c)
    out = []
    for s, words in zip(segs, lines):
        if words:
            out.append(dict(s, text=" ".join(words)))
        elif out and out[-1].get("dur") is not None:   # nothing but copies of what's above: that line runs on
            out[-1]["dur"] = round(s["start"] + (s.get("dur") or 0) - out[-1]["start"], 3)
    return out or segs


def dump_raw(vid, lang="en"):
    """Save the caption track in every format YouTube offers, to work out how the panel groups lines."""
    from youtube_transcript_api import YouTubeTranscriptApi
    tl = transcript_api().list(vid)
    out = ROOT / "debug" / "raw"
    out.mkdir(parents=True, exist_ok=True)
    tracks = list(tl)
    print("  tracks: " + ", ".join(f"{t.language_code}{'(auto)' if t.is_generated else ''}" for t in tracks))
    picks = [t for t in tracks if t.language_code.startswith(lang)] or tracks[:1]
    for tr in picks:
        tag = f"{vid}.{tr.language_code}{'.auto' if tr.is_generated else ''}"
        base = tr._url
        for fmt in ("default", "srv1", "srv2", "srv3", "json3", "vtt"):
            url = base if fmt == "default" else f"{base}&fmt={fmt}"
            try:
                r = tr._http_client.get(url)
                (out / f"{tag}.{fmt}.txt").write_text(r.text, encoding="utf-8")
                print(f"  saved debug/raw/{tag}.{fmt}.txt ({len(r.text):,} chars, HTTP {r.status_code})")
            except Exception as e:
                print(f"  {fmt}: {e.__class__.__name__}")


def read_clipboard():
    try:
        import tkinter
        root = tkinter.Tk()
        root.withdraw()
        text = root.clipboard_get()
        root.destroy()
        return text
    except Exception:
        pass
    import subprocess
    for cmd in (["powershell", "-NoProfile", "-Command", "Get-Clipboard -Raw"], ["pbpaste"],
                ["xclip", "-selection", "clipboard", "-o"]):
        try:
            return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=10, creationflags=NOWIN).stdout
        except Exception:
            continue
    sys.exit("Couldn't read the clipboard. Save the transcript to a .txt file and pass its name instead.")


def parse_pasted(text):
    """Turn text copied out of YouTube's transcript panel back into segments + chapters.

    The panel copies as: [chapter title] / timestamp / caption line / timestamp / caption line ...
    A line that isn't a timestamp and isn't directly after one is a chapter heading.
    """
    spoken = re.compile(r"^\d+ (hours?|minutes?|seconds?)(,? \d+ (hours?|minutes?|seconds?))*$", re.I)
    lines = [l.strip() for l in text.splitlines() if l.strip() and not spoken.match(l.strip())]
    segs, chapters, pending_titles, i = [], [], [], 0
    stamp = re.compile(r"^(?:\d+:)?\d{1,2}:\d{2}$")
    while i < len(lines):
        if stamp.match(lines[i]):
            start = parse_ts(lines[i])
            for t in pending_titles:
                chapters.append({"start": start, "title": t})
            pending_titles = []
            body = lines[i + 1] if i + 1 < len(lines) and not stamp.match(lines[i + 1]) else ""
            segs.append({"start": start, "dur": None, "text": clean(body)})
            i += 2 if body else 1
        else:
            if lines[i].lower() not in UI_LABELS:
                pending_titles.append(lines[i])
            i += 1
    for a, b in zip(segs, segs[1:]):
        a["dur"] = b["start"] - a["start"]
    return segs, chapters


# ---------------------------------------------------------------- rendering

def render_page(d):
    e = html.escape
    vid = d["id"]
    chapters = sorted(d.get("chapters") or [], key=lambda c: c["start"])
    fixed = (d.get("corrected") or {}).get("lines") or {}
    nfix = fix_count(d)
    checking = not d.get("corrected") and acc is not None and bool(acc.available())   # word check still to come
    pg = pangram_result(vid)

    def text_html(i, s):
        pieces = fixed.get(str(i))
        if not pieces:
            return e(s["text"])
        out = []
        for shown, orig in pieces:
            if orig is None:
                out.append(e(shown))
            else:
                tip = f'YouTube: {orig}' if orig else "YouTube's transcript leaves this out"
                out.append(f'<span class="fix" data-o="{e(orig)}" title="{e(tip)}">{e(shown)}</span>')
        return " ".join(out)

    rows, ci = [], 0
    for i, s in enumerate(d["segments"]):
        while ci < len(chapters) and chapters[ci]["start"] <= s["start"]:
            rows.append(f'<h2 class="ch" id="ch{ci}">{e(chapters[ci]["title"])}</h2>')
            ci += 1
        t = int(s["start"])
        rows.append(
            f'<a class="seg" href="https://www.youtube.com/watch?v={vid}&amp;t={t}s" target="_blank" rel="noopener" '
            f'data-s="{s["start"]}" data-d="{s.get("dur") or ""}">'
            f'<span class="ts">{e(s.get("label") or ts(s["start"]))}</span><span class="tx">{text_html(i, s)}</span></a>')
    toc = "".join(
        f'<a class="chap" href="#ch{i}" data-ch="{i}"><span class="ct">{e(c["title"])}</span>'
        f'<span class="ts">{ts(c["start"])}</span></a>' for i, c in enumerate(chapters))

    title = d.get("title") or vid
    plain = " ".join(s["text"] for s in d["segments"])
    desc = (plain[:155] + "…") if len(plain) > 155 else plain
    cut = excerpt.plain(vid)
    if cut:                                    # link previews show the video in its own words
        desc = "“" + ((cut[:197] + "…") if len(cut) > 200 else cut) + "”"
    ck = card.current(DOCS, vid)               # ... and, as the picture, the excerpt typeset (card.py)
    og = ((f"{SITE}/{vid}/card.png?v={ck}", 1200, 630, f"In their words: {cut}") if ck else
          (f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg", 480, 360, title))
    pub = d.get("published") or ""
    if re.fullmatch(r"\d{8}", pub):
        dt = datetime.date(int(pub[:4]), int(pub[4:6]), int(pub[6:]))
        pub = f"{dt:%b} {dt.day}, {dt.year}"
    lang = d.get("track", {})
    track = lang.get("language") or ""
    if lang.get("generated") and "auto-generated" not in track.lower():
        track += " (auto-generated)"

    tpl = (TEMPLATES / "page.html").read_text(encoding="utf-8")
    talk = speakers.page_json(vid, d)          # "null" unless it's a conversation whose speakers are worked out
    return (tpl.replace("{{TITLE}}", e(title))
               .replace("{{DESC}}", e(desc))
               .replace("{{ID}}", vid)
               .replace("{{CANON}}", f"{SITE}/{vid}/")
               .replace("{{OGIMG}}", e(og[0]))
               .replace("{{OGW}}", str(og[1]))
               .replace("{{OGH}}", str(og[2]))
               .replace("{{OGALT}}", e(og[3]))
               .replace("{{CHANNEL}}", e(d.get("channel") or ""))
               .replace("{{PUBLISHED}}", e(pub))
               .replace("{{TRACK}}", e(track))
               .replace("{{TOC}}", toc)
               .replace("{{TOC_CLASS}}", "" if chapters else "hidden")
               .replace("{{FIXNOTE}}", (f'<span class="fixnote"> · {nfix} word{"s" if nfix != 1 else ""} corrected</span>'
                                         if nfix else CHECKING_NOTE if checking else ""))
               .replace("{{FIXCLASS}}", "" if nfix else "hidden")
               .replace("{{PGCLASS}}", "" if (pg or pangram_settings()["key"]) else "hidden")
               .replace("{{PGWORDS}}", str(int(pangram_settings()["words"])))
               .replace("{{PGSEL}}", pangram_pick_json(d) if (pangram_settings()["key"] or pg) else "null")
               .replace("{{CUT}}", excerpt.html(vid, e))
               .replace("{{DONATE}}", donate_links())
               .replace("{{METERS_CSS}}", meters_part("css"))
               .replace("{{METERS_JS}}", meters_part("js"))
               .replace("{{STREAMS}}", streams_part())
               .replace("{{FRAMES}}", frames.page_json(vid))
               .replace("{{SPEAKERS}}", talk)
               .replace("{{SPCLASS}}", "hidden" if talk == "null" else "")
               .replace("{{ADDED}}", e(d.get("added") or ""))
               .replace("{{PANGRAM}}", json.dumps(pg, ensure_ascii=False).replace("</", "<\\/"))
               .replace("{{ROWS}}", "\n".join(rows)))


def index_entry(d):
    e = {"title": d.get("title", ""), "channel": d.get("channel", ""), "added": d.get("added", "")}
    if acc is not None:
        e.update(v=acc.version_of(d), bleeps=acc.bleep_count(d), dur=d.get("duration") or 0)
    return e


def ensure_index_fields():
    """One-time: fill in rule version / bleep count for videos saved before the upgrade queue existed."""
    if acc is None:
        return _load_index()
    index, changed = _load_index(), 0
    for vid, e in index.items():
        if "v" in e and "bleeps" in e:
            continue
        f = DATA / f"{vid}.json"
        if f.exists():
            index[vid] = dict(e, **{k: v for k, v in index_entry(json.loads(f.read_text(encoding="utf-8"))).items()
                                   if k in ("v", "bleeps", "dur")})
            changed += 1
    if changed:
        with _save_lock:                       # re-read, so a video saved meanwhile isn't dropped
            now = _load_index()
            for vid, e in index.items():
                if vid in now:
                    now[vid] = dict(now[vid], **{k: e[k] for k in ("v", "bleeps", "dur") if k in e})
            write_atomic(INDEX, json.dumps(now, ensure_ascii=False, indent=0))
            index = now
    return index


def run_upgrade(vid, log=print):
    """Bring one video up to the current checking rules, paying only for what the new rules need.
    Returns 'stamped' (nothing to pay for), the correction summary, or None."""
    if acc is None:
        return None
    f = DATA / f"{vid}.json"
    if not f.exists():
        return None
    d = json.loads(f.read_text(encoding="utf-8"))
    before = excerpt.lines_of(d)                       # the words as they read before this check
    entry = {"v": acc.version_of(d), "bleeps": acc.bleep_count(d)}
    rules = acc.pending(entry)
    if not rules:
        if entry["v"] < acc.CURRENT and d.get("corrected"):
            d["corrected"]["version"] = acc.CURRENT
            relaid = acc.relayout(d)                   # free: saved fixes laid out with the current rules
            save(d, quiet=True)
            if relaid:
                excerpt_follows(vid, before, d, log)
                write_page(d)
                log(f"  {vid}: fixes laid out again (free)")
                return "relaid"
            return "stamped"
        return None
    if not acc.available():
        return None
    reasons = acc.reasons_for(rules)
    log(f"  upgrade: {'; '.join(r['what'] for r in rules)}")
    r = acc.correct(d, mode="selective", meta=d, log=log, only_reasons=reasons if d.get("corrected") else None)
    save(d, quiet=True)
    excerpt_follows(vid, before, d, log)
    write_page(d)
    log(f"  upgraded to rules v{acc.CURRENT}: {r['fixes']} fix(es) in total; this run cost "
        f"${acc.spent_this_month():.2f} of ${acc.settings()['budget']:.2f} used this month")
    return r


def excerpt_follows(vid, before, d, log=print):
    """After a word check: "In their words" takes the corrected words too (its share card and its line on /recent
    with it), so it never quotes a word the transcript below has since fixed. The caller rewrites the page."""
    try:
        changed = excerpt.follow(vid, before, excerpt.lines_of(d))
        if changed:
            write_indexes()
            log(f"  {vid}: 'In their words' took the corrected words: "
                + "; ".join(f'"{a}" -> "{b}"' for a, b in changed))
    except Exception as e:
        log(f"  {vid}: couldn't bring its excerpt up to date: {e.__class__.__name__}: {e}")


def engines_line():
    """The word-check engines for status lines ("elevenlabs, assemblyai"), marking one that's out of credits."""
    out = []
    for e in acc.configured():
        o = acc.out_of_credits(e)
        if o:
            d = datetime.datetime.fromisoformat(o["since"])
            e += f" (out of credits since {d:%b} {d.day}; tried again every {acc.RETRY_OUT // 3600} h)"
        out.append(e)
    return ", ".join(out)


def fix_count(d):
    """How many words the word checks changed (the "N words corrected" under the title)."""
    lines = (d.get("corrected") or {}).get("lines") or {}
    return sum(1 for pieces in lines.values() for _, o in pieces if o is not None)


def run_correction(vid, mode="selective", engines=None, log=print):
    """Correct one saved video and republish its page. Returns the summary, or None if not possible."""
    if acc is None or not acc.available():
        return None
    f = DATA / f"{vid}.json"
    if not f.exists():
        raise RuntimeError(f"{vid} isn't on the site yet")
    d = json.loads(f.read_text(encoding="utf-8"))
    before = excerpt.lines_of(d)                       # the words as they read before this check
    r = acc.correct(d, mode=mode, engines=engines, meta=d, log=log)
    save(d)
    excerpt_follows(vid, before, d, log)
    write_page(d)
    log(f"  corrections ({mode}): {r['fixes']} word change(s); checked {r['checked_seconds']:.0f}s of audio "
        f"with {', '.join(r['engines']) or 'no engine'}; cost ${r['usd']:.3f} "
        f"(this month ${acc.spent_this_month():.2f} of ${acc.settings()['budget']:.2f})")
    return r


INDEX = DATA / "_index.json"
CHECKING_NOTE = ('<span class="fixnote"> · double-checking words with speech recognition; '
                 'reload in a few minutes for the corrected version</span>')


def _load_index():
    try:
        return json.loads(INDEX.read_text(encoding="utf-8"))
    except Exception:
        return {}


_page_lock = threading.Lock()   # the word check, the excerpt, the frames and the speakers each rewrite a page when
                                # they're done, from their own threads: one at a time, so the last has them all


def write_page(d):
    out = DOCS / d["id"]
    out.mkdir(parents=True, exist_ok=True)
    with _page_lock:
        try:                                   # the share card first, so the page can point to it
            card.ensure(DOCS, d["id"], d.get("title") or d["id"], d.get("channel") or "",
                        (excerpt.result(d["id"]) or {}).get("fragments") or [])
        except Exception as ex:
            print(f"  share card for {d['id']}: {ex}")
        (out / "index.html").write_text(render_page(d), encoding="utf-8")


def recent_page(items):
    """yousnr.com/recent: every video on the site, newest first, with its "In their words" line."""
    rows = []
    for d in items:
        vid, title, channel = d["id"], d.get("title") or d["id"], d.get("channel") or ""
        said, added, dur = excerpt.plain(vid), d.get("added") or "", int(d.get("dur") or 0)
        try:
            dt = datetime.datetime.fromisoformat(added)
            when = f"{dt:%b} {dt.day}, {dt.year}"
        except ValueError:
            when = ""
        rows.append(
            f'    <li class="item"><a href="/{vid}/"><span class="thumb"><img src="https://i.ytimg.com/vi/{vid}/mqdefault.jpg" alt="" '
            f'loading="lazy" decoding="async">' + (f'<span class="dur">{ts(dur)}</span>' if dur else "") + "</span>"
            f'<span class="info"><span class="t">{html.escape(title)}</span><span class="c">{html.escape(channel)}'
            + (" · " if channel and when else "") + (f'<time datetime="{html.escape(added)}">{when}</time>' if when else "")
            + "</span>" + (f'<span class="x">{html.escape(said)}</span>' if said else "") + "</span></a></li>")
    page = (TEMPLATES / "recent.html").read_text(encoding="utf-8").replace("{{COUNT}}", f"{len(items):,}") \
        .replace("{{DONATE}}", donate_links()).replace("{{METERS_CSS}}", meters_part("css")) \
        .replace("{{METERS_JS}}", meters_part("js")).replace("{{STREAMS}}", streams_part())
    return page.replace("{{LIST}}", "\n".join(rows))


def write_indexes(index=None):
    """Home page, /recent, ids.json, sitemap and the fixed files. Cheap: data/_index.json and the excerpts."""
    index = _load_index() if index is None else index
    items = sorted(({"id": k, **v} for k, v in index.items()), key=lambda d: d.get("added") or "", reverse=True)
    DOCS.mkdir(exist_ok=True)
    home = (TEMPLATES / "home.html").read_text(encoding="utf-8").replace("{{DONATE}}", donate_links()) \
        .replace("{{METERS_CSS}}", meters_part("css")).replace("{{METERS_JS}}", meters_part("js")) \
        .replace("{{STREAMS}}", streams_part())                                                 # the list is on /recent
    (DOCS / "index.html").write_text(home, encoding="utf-8")
    (DOCS / "recent").mkdir(exist_ok=True)
    (DOCS / "recent" / "index.html").write_text(recent_page(items), encoding="utf-8")
    (DOCS / "404.html").write_text((TEMPLATES / "404.html").read_text(encoding="utf-8").replace(
        "{{REASONS}}", json.dumps(REASONS, ensure_ascii=False)).replace("{{PRICE}}", f"${catchup.PRICE_CENTS / 100:g}")
        .replace("{{HOURS}}", str(catchup.HOURS)), encoding="utf-8")
    (DOCS / "pricing").mkdir(exist_ok=True)
    (DOCS / "pricing" / "index.html").write_text((TEMPLATES / "pricing.html").read_text(encoding="utf-8")
        .replace("{{PRICE}}", f"${catchup.PRICE_CENTS / 100:g}").replace("{{HOURS}}", str(catchup.HOURS))
        .replace("{{EACH}}", f"${catchup.PRICE_CENTS / 100 / catchup.HOURS:.2f}"), encoding="utf-8")
    (DOCS / "CNAME").write_text("yousnr.com\n", encoding="utf-8")
    (DOCS / ".nojekyll").write_text("", encoding="utf-8")
    (DOCS / "ids.json").write_text(json.dumps([d["id"] for d in items]), encoding="utf-8")
    urls = [f"{SITE}/", f"{SITE}/recent/", f"{SITE}/pricing/"] + [f"{SITE}/{d['id']}/" for d in items]
    (DOCS / "sitemap.xml").write_text(
        '<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        + "".join(f"  <url><loc>{u}</loc></url>\n" for u in urls) + "</urlset>\n", encoding="utf-8")
    (DOCS / "robots.txt").write_text(f"User-agent: *\nAllow: /\nSitemap: {SITE}/sitemap.xml\n", encoding="utf-8")
    return len(items)


def build():
    """Rebuild every page and the index from data/."""
    index = {}
    for f in sorted(DATA.glob("*.json")):
        if not ID_RE.match(f.stem):           # _index.json etc. (video IDs can start with _ too, so match the ID)
            continue
        d = json.loads(f.read_text(encoding="utf-8"))
        write_page(d)
        index[d["id"]] = index_entry(d)
    DATA.mkdir(exist_ok=True)
    write_atomic(INDEX, json.dumps(index, ensure_ascii=False, indent=0))
    n = write_indexes(index)
    print(f"Built {n} page(s) into docs/")


_save_lock = threading.Lock()


def save(d, quiet=False):
    DATA.mkdir(exist_ok=True)
    f = DATA / f"{d['id']}.json"
    if f.exists():
        d.setdefault("added", json.loads(f.read_text(encoding="utf-8")).get("added"))
    if not d.get("added"):
        d["added"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
    write_atomic(f, json.dumps(d, ensure_ascii=False, indent=1))
    with _save_lock:
        index = _load_index()
        index[d["id"]] = index_entry(d)
        write_atomic(INDEX, json.dumps(index, ensure_ascii=False, indent=0))
    if not quiet:
        print(f"  saved data/{d['id']}.json  ({len(d['segments'])} lines, {len(d.get('chapters', []))} chapters)")


# ---------------------------------------------------------------- server
# `serve` runs on your own computer. yousnr.com (GitHub Pages) asks it for videos it doesn't
# have yet, through a Cloudflare Tunnel at api.yousnr.com. Each video is fetched from YouTube
# once; after that it's a static page for everyone.

ALLOWED_ORIGINS = {"https://yousnr.com", "https://www.yousnr.com", "https://yoursnr.com", "https://www.yoursnr.com"}
PER_VISITOR_PER_HOUR = 20     # new (uncached) videos one visitor can trigger per hour
MIN_GAP_SECONDS = 3           # pause between YouTube fetches
JOB_WAIT = 45                 # a page's request waits this long, then hears "still working" and asks again
                              # (Cloudflare cuts requests at 100 s, which the page would show as "offline")
USUAL_SECONDS = 12            # what a new video takes, until this run has measured a few
JOB_KEEP = 60                 # keep a finished fetch's answer this long for the page that's waiting on it
MAX_JOBS = 8                  # new videos waiting their turn at once, at most
BLOCK_COOLDOWN = 15 * 60      # back off this long if YouTube says "too many requests"
MISSING_RETRY = 6 * 3600      # re-check unavailable videos after this
NO_CAPTIONS_RETRY = 3 * 3600  # captions can appear later (new uploads get them within hours): re-check sooner
LIVE_RETRY = 10 * 60          # is that stream over yet?
NEW_UPLOAD_RETRY = 30 * 60    # ...and much sooner for videos from the last two days
NOT_LOADED_RETRY = 30 * 60    # YouTube showed the video but not its transcript: try that video again after this
PUSH_EVERY = 5 * 60           # publish new pages to GitHub at most this often
PUSH_SOON = 60                # ...but a new video's excerpt after just a minute
PAGES_BUILDS_PER_HOUR = 9     # GitHub Pages: a soft limit of 10 builds an hour
MISSING = DATA / "_missing.json"
NOT_VIDEOS = {"wp-includes", "server-info", "credentials"}    # 11 letters like a video ID, but it's someone probing the site

# Why there's no transcript to show. 404.html says it to people; plain_page() writes it out for everything else.
REASONS = {
    "no_captions": ("No captions yet", "YouTube didn’t have captions for this video when we checked. New uploads usually "
                    "get them within a few hours, so try again later."),
    "live": ("This stream is still live", "The full transcript can be made once the stream is over and YouTube has "
             "captioned the recording. Come back then. It’s free."),
    "not_started": ("This hasn’t started yet", "The transcript can be made once it’s over and YouTube has captioned the "
                    "recording."),
    "just_ended": ("This stream just ended", "YouTube is still captioning the recording. That can take a few hours, and "
                   "longer for a long stream, so try again later."),
    "no_recording": ("There’s no recording of this stream", "It’s over, and YouTube doesn’t have a recording to make a "
                     "transcript from. That’s common for streams over 12 hours."),
    "music": ("Music videos aren’t on YouSNR", "YouSNR is for talking: podcasts, interviews, essays, explainers."),
    "no_talk": ("Nobody talks in this video", "YouSNR is for talking: podcasts, interviews, essays, explainers."),
    "unavailable": ("This video isn’t available", "It may be private, removed, age-restricted or region-locked."),
    "busy": ("Busy right now", "YouTube asked us to slow down. Try again in about {mins}."),
    "full": ("Busy right now", "Other new videos are ahead of this one. Try again in about {mins}."),
    "slow_down": ("That’s a lot of new videos", "You’ve opened many new videos in a short time. Try again in a bit."),
    "not_loaded": ("YouTube didn’t give us this transcript", "YouTube showed the video but its transcript wouldn’t load. "
                   "Try again in about 30 minutes."),
    "offline": ("The transcript server is offline", "New videos can’t be fetched right now. Videos already on YouSNR still "
                "work. Try again later."),
    "failed": ("Something went wrong", "Couldn’t get this transcript. Try again in a minute."),
    "not_here": ("Not on YouSNR yet", "A video’s transcript is made the first time someone opens it."),
}

LONGEST_KEPT = 12 * 3600      # YouTube only promises to keep a stream's recording up to this length


def live_answer(miss):
    """What a page is told about a video that's "live": the reason, how long it's been on, and in words."""
    on = int(time.time() - miss["started"]) if miss.get("started") else 0
    text = REASONS["live"][1]
    if on >= 120:
        n, unit = (on // 86400, "day") if on >= 2 * 86400 else (round(on / 3600), "hour") if on >= 5400 else (on // 60, "minute")
        for_ = f"{n} {unit}{'s' if n != 1 else ''}"
        text = (f"It’s been going for about {for_}. A transcript needs the finished recording, and YouTube may not keep "
                "one of a stream that runs over 12 hours." if on > LONGEST_KEPT else f"It started about {for_} ago. {text}")
    return {"error": "live", "on": max(0, on), "text": text, "pay": catchup.mode(), "title": miss.get("title") or "",
            "music": (miss.get("category") or "").lower() == "music"}


class LiveWanted:
    """Would people pay to catch up on a stream that's still going? Counts, per stream, who saw the "still live" page
    and who pressed "Catch me up". Each visitor counts once per stream; that's kept in memory only, never written down."""
    FILE = DATA / "_live_wanted.json"

    def __init__(self):
        self.lock, self.counted = threading.Lock(), set()
        try:
            self.streams = json.loads(self.FILE.read_text(encoding="utf-8"))
        except Exception:
            self.streams = {}

    def count(self, what, vid, ip, title=""):
        with self.lock:
            if (what, vid, ip) in self.counted:
                return
            if len(self.counted) > 50000:
                self.counted.clear()
            self.counted.add((what, vid, ip))
            s = self.streams.setdefault(vid, {"title": title, "seen": 0, "wanted": 0})
            s[what] += 1
            s["last"] = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")
            write_atomic(self.FILE, json.dumps(self.streams, ensure_ascii=False))

    def totals(self):
        with self.lock:
            return {"streams": len(self.streams), **{k: sum(s[k] for s in self.streams.values()) for k in ("seen", "wanted")}}


NO_TRANSCRIPT = {"TranscriptsDisabled", "NoTranscriptFound", "NoTranscriptAvailable"}
UNAVAILABLE = {"VideoUnavailable", "VideoUnplayable", "AgeRestricted", "InvalidVideoId", "NotTranslatable"}
BLOCKED = {"RequestBlocked", "IpBlocked", "TooManyRequests", "PoTokenRequired"}


class Corrector:
    """Background worker. In order of priority:
      1. new videos: selective check
      2. videos someone is reading that were checked with older rules: upgrade, jumps the queue
      3. popular videos: full re-transcription
      4. idle time: upgrade older videos a few per hour, most-viewed first
    Never goes over the monthly budget; when it's used up, background upgrades wait for next month."""
    VIEWS = DATA / "_views.json"

    def __init__(self, fetcher):
        self.fetcher = fetcher
        self.jobs, self.queued = [], set()
        self.cv = threading.Condition()
        self.failed, self.done_this_hour, self.hour = {}, 0, int(time.time() // 3600)
        self.paused_until = 0.0
        self.stopping, self.busy = False, None
        self.after_check = None    # called with a new video's ID once its first word check is over
        self.after_any = None      # called with a video's ID after any word check (its audio is still here)
        try:
            self.views = json.loads(self.VIEWS.read_text(encoding="utf-8"))
        except Exception:
            self.views = {}
        self.enabled = acc is not None and bool(acc.configured())
        self.per_hour = int(os.environ.get("YOUSNR_UPGRADES_PER_HOUR", "6"))
        if self.enabled:
            threading.Thread(target=self.loop, daemon=True).start()
            threading.Thread(target=self.backfill, daemon=True).start()

    def enqueue(self, vid, mode, front=False):
        if not self.enabled or (vid, mode) in self.queued:
            return
        with self.cv:
            self.queued.add((vid, mode))
            (self.jobs.insert(0, (vid, mode)) if front else self.jobs.append((vid, mode)))
            self.cv.notify()

    def viewed(self, vid):
        f = DATA / f"{vid}.json"
        if not f.exists():
            return
        n = self.views[vid] = self.views.get(vid, 0) + 1
        write_atomic(self.VIEWS, json.dumps(self.views))
        if not self.enabled or time.time() < self.paused_until:
            return
        e = _load_index().get(vid) or {}
        if e and acc.pending(e) and self.failed.get(vid, 0) < time.time() - 86400:
            self.enqueue(vid, "upgrade", front=True)          # someone's reading an outdated page
        if n >= acc.settings()["full_at"]:
            try:
                mode = (json.loads(f.read_text(encoding="utf-8")).get("corrected") or {}).get("mode")
            except Exception:
                mode = None
            if mode != "full":
                self.enqueue(vid, "full")

    def backfill(self):
        time.sleep(20)
        ensure_index_fields()
        while True:
            try:
                self._backfill_once()
            except Exception as e:
                print(f"  upgrade scan failed: {e.__class__.__name__}: {e}")
            time.sleep(60)

    def _backfill_once(self):
        hour = int(time.time() // 3600)
        if hour != self.hour:
            self.hour, self.done_this_hour = hour, 0
        if self.jobs or time.time() < self.paused_until:
            return
        index = _load_index()
        stamped = 0
        for vid, e in index.items():                          # free: rule changes that don't affect a video
            if e.get("v", 0) < acc.CURRENT and e.get("v", 0) > 0 and not acc.pending(e) and stamped < 200:
                r = run_upgrade(vid)
                if r in ("stamped", "relaid"):
                    stamped += 1
                if r == "relaid":
                    self.fetcher.pending.append(vid)
        if self.done_this_hour >= self.per_hour:
            return
        todo = [vid for vid, e in index.items() if acc.pending(e)
                and self.failed.get(vid, 0) < time.time() - 86400 and (vid, "upgrade") not in self.queued]
        if todo:
            todo.sort(key=lambda v: (-self.views.get(v, 0), index[v].get("added") or ""), reverse=False)
            self.done_this_hour += 1
            self.enqueue(todo[0], "upgrade")

    def finish(self, timeout):
        """Turning off: start nothing new, and give a paid check that's under way time to finish."""
        with self.cv:
            self.stopping = True
            self.cv.notify_all()
        if self.busy:
            print(f"  finishing the word check on {self.busy} first (up to {timeout // 60} min)…")
        end = time.time() + timeout
        while self.busy and time.time() < end:
            time.sleep(0.5)

    def loop(self):
        while True:
            with self.cv:
                while not self.jobs and not self.stopping:
                    self.cv.wait()
                if self.stopping:
                    return
                vid, mode = self.jobs.pop(0)
                self.busy = vid
            try:
                if time.time() < self.paused_until:
                    continue
                print(f"{time.strftime('%H:%M:%S')}  {vid}  checking words ({mode})")
                r = run_upgrade(vid, log=print) if mode == "upgrade" else run_correction(vid, mode, log=print)
                if r and r != "stamped":
                    self.fetcher.pending.append(vid)            # "relaid" or a real correction
            except Exception as e:
                if e.__class__.__name__ == "OverBudget":
                    now = datetime.date.today()
                    nxt = datetime.date(now.year + (now.month == 12), now.month % 12 + 1, 1)
                    self.paused_until = time.mktime(nxt.timetuple())
                    print(f"  monthly budget reached: corrections pause until {nxt} ({e})")
                elif e.__class__.__name__ == "BotCheck":     # YouTube's bot check: usually passes later
                    self.failed[vid] = time.time() - 86400 + 3600
                    print(f"  correction skipped: {e} (trying again in about an hour)")
                else:
                    self.failed[vid] = time.time()
                    print(f"  correction skipped: {e.__class__.__name__}: {str(e)[:200]}")
            finally:
                self.queued.discard((vid, mode))
                self.busy = None
                for hook in (self.after_check if mode == "selective" else None, self.after_any):
                    try:
                        if hook:
                            hook(vid)
                    except Exception:
                        pass


class Fetcher:
    def __init__(self, lang="en", browser=True):
        self.lang = lang
        self.browser = browser
        self.lock = threading.Lock()                 # one YouTube fetch at a time
        self.jobs, self.jobs_lock = {}, threading.Lock()   # video ID -> fetch in progress (or just finished)
        self.last_fetch = 0.0
        self.cooldown_until = 0.0
        self.visitors = {}
        self.pending = []          # IDs fetched since the last push
        self.push_soon = False     # publish without waiting the usual PUSH_EVERY (a new video's excerpt)
        self.on_new = None         # called with a new video's ID when there's no word check to wait for
        self.took = []             # how long the last few new videos took, in seconds
        self.missing, self.missing_mtime = {}, 0
        self._reload_missing()

    def _reload_missing(self):
        """Pick up `python yousnr.py forget <video>` (it edits the file) without a restart."""
        try:
            mt = MISSING.stat().st_mtime
            if mt != self.missing_mtime:
                self.missing, self.missing_mtime = json.loads(MISSING.read_text(encoding="utf-8")), mt
        except Exception:
            pass

    def _visitor_ok(self, ip):
        now = time.time()
        hits = [t for t in self.visitors.get(ip, []) if now - t < 3600]
        self.visitors[ip] = hits
        if len(hits) >= PER_VISITOR_PER_HOUR:
            return False
        hits.append(now)
        return True

    def ready_in(self, vid):
        """About how many seconds until a video that's being fetched is ready, going by how long the last few took."""
        each = sorted(self.took)[len(self.took) // 2] if self.took else USUAL_SECONDS
        with self.jobs_lock:
            job = self.jobs.get(vid)
            ahead = sum(not j["done"].is_set() and j["start"] < job["start"] for j in self.jobs.values()) if job else 0
        so_far = time.time() - self.last_fetch if self.lock.locked() else 0
        return max(8, each * (ahead + 1) - so_far)

    def page(self, vid, ip, poll=False, wait=None):
        """Returns (status, content_type, body, seconds). A new video is fetched in the background; with
        poll=True this answers 202 ("still working") after JOB_WAIT seconds (or `wait`) instead of keeping the
        request open, because Cloudflare cuts any request that takes over 100 s (the page then just asks again).
        seconds = how long the answer took to make (the whole fetch, for a fetched video)."""
        t0 = time.time()
        if vid in NOT_VIDEOS:
            return 404, "application/json", json.dumps({"error": "unavailable"}), 0.0
        f = DATA / f"{vid}.json"
        if f.exists():
            return 200, "text/html; charset=utf-8", render_page(json.loads(f.read_text(encoding="utf-8"))), time.time() - t0
        with self.jobs_lock:
            now = time.time()
            for k in [k for k, j in self.jobs.items() if j["done"].is_set() and now - j["end"] > JOB_KEEP]:
                del self.jobs[k]
            job = self.jobs.get(vid)
        if job is None:
            self._reload_missing()
            miss = self.missing.get(vid)
            if miss:
                limit = miss.get("retry") or {"music": 30 * 86400, "no_captions": NO_CAPTIONS_RETRY,
                                              "not_loaded": NOT_LOADED_RETRY}.get(
                    miss.get("reason"), MISSING_RETRY)
                if miss.get("reason") == "music" and miss.get("rules", 1) < MUSIC_RULES:
                    limit = 0                            # skipped under older music rules: look again
                if time.time() - miss.get("at", 0) < limit:
                    return 404, "application/json", json.dumps(
                        live_answer(miss) if miss["reason"] == "live" else {"error": miss["reason"]}), time.time() - t0
            if time.time() < self.cooldown_until:
                return (503, "application/json",
                        json.dumps({"error": "busy", "retry": int(self.cooldown_until - time.time())}), time.time() - t0)
            with self.jobs_lock:
                job = self.jobs.get(vid)                     # someone else may have just started it
                if job is None:
                    if sum(not j["done"].is_set() for j in self.jobs.values()) >= MAX_JOBS:
                        return 503, "application/json", json.dumps({"error": "full", "retry": 60}), time.time() - t0
                    if not self._visitor_ok(ip):
                        return 429, "application/json", json.dumps({"error": "slow_down"}), time.time() - t0
                    job = self.jobs[vid] = {"done": threading.Event(), "result": None, "start": time.time(), "end": 0}
                    threading.Thread(target=self._run_job, args=(vid, job), daemon=True).start()
        if job["done"].wait(wait if wait is not None else JOB_WAIT if poll else 15 * 60):
            return (*job["result"], job["end"] - job["start"])
        return 202, "application/json", json.dumps({"working": True, "secs": int(time.time() - job["start"])}), time.time() - t0

    def _run_job(self, vid, job):
        try:
            job["result"] = self._fetch(vid)
        except Exception as e:                               # never leave a page waiting forever
            print(f"  failed: {e.__class__.__name__}: {str(e).splitlines()[0] if str(e) else ''}")
            job["result"] = (502, "application/json", json.dumps({"error": "failed"}))
        finally:
            job["end"] = time.time()
            job["done"].set()

    def _fetch(self, vid):
        """Fetch one new video (one at a time). Returns (status, content_type, body)."""
        f = DATA / f"{vid}.json"
        self.lock.acquire()
        try:
            if f.exists():                                  # someone else fetched it while we waited
                return 200, "text/html; charset=utf-8", render_page(json.loads(f.read_text(encoding="utf-8")))
            if time.time() < self.cooldown_until:
                return 503, "application/json", json.dumps({"error": "busy", "retry": int(self.cooldown_until - time.time())})
            wait = MIN_GAP_SECONDS - (time.time() - self.last_fetch)
            if wait > 0:
                time.sleep(wait)
            self.last_fetch = time.time()
            _STEPS.update(t0=self.last_fetch, now=[])
            result = "ok"
            try:
                d = get_transcript(vid, self.lang, browser=self.browser)
                self.took = [*self.took[-4:], time.time() - self.last_fetch]
            except Exception as e:
                name = result = e.__class__.__name__
                msg = str(e)
                if name in BLOCKED or "429" in msg or "Too Many Requests" in msg:
                    self.cooldown_until = time.time() + BLOCK_COOLDOWN
                    print(f"  YouTube says slow down ({name}); pausing new fetches for {BLOCK_COOLDOWN // 60} min")
                    return 503, "application/json", json.dumps({"error": "busy", "retry": BLOCK_COOLDOWN})
                reason = ("music" if name == "MusicVideo" else "no_talk" if name == "NobodyTalks"
                          else e.reason if isinstance(e, LiveVideo) else "no_captions" if name in NO_TRANSCRIPT
                          else "unavailable" if name in UNAVAILABLE else "not_loaded" if name == "TranscriptNotLoaded"
                          else None)
                if reason:
                    retry = 30 * 86400 if reason in ("music", "no_talk") else NOT_LOADED_RETRY if reason == "not_loaded" else MISSING_RETRY
                    if isinstance(e, LiveVideo):
                        retry = {"live": LIVE_RETRY, "no_recording": MISSING_RETRY}.get(reason, NEW_UPLOAD_RETRY)
                    if reason == "no_captions":
                        published = getattr(e, "published", "") or ""
                        fresh = published and time.strftime("%Y%m%d", time.gmtime(time.time() - 2 * 86400)) <= published
                        retry = NEW_UPLOAD_RETRY if fresh else NO_CAPTIONS_RETRY
                    print(f"  {vid}: {reason} ({name}: {msg.splitlines()[0][:150] if msg else ''}); "
                          f"will check again in {retry // 60} min")
                    self.missing[vid] = {"reason": reason, "at": time.time(), "retry": retry}
                    if reason == "music":
                        self.missing[vid]["rules"] = MUSIC_RULES
                    if reason == "live":
                        self.missing[vid].update(started=e.started, title=getattr(e, "title", "") or "",
                                                 category=getattr(e, "category", "") or "")
                    write_atomic(MISSING, json.dumps(self.missing))
                    try:
                        self.missing_mtime = MISSING.stat().st_mtime
                    except Exception:
                        pass
                    return 404, "application/json", json.dumps(
                        live_answer(self.missing[vid]) if reason == "live" else {"error": reason})
                print(f"  failed: {name}: {msg.splitlines()[0] if msg else ''}")
                return 502, "application/json", json.dumps({"error": "failed"})
            finally:
                _STEPS["last"] = {"secs": round(time.time() - self.last_fetch, 1), "result": result, "steps": _STEPS["now"]}
            self.pending.append(vid)
            c = getattr(self, "corrector", None)
            if c and c.enabled:
                c.enqueue(vid, "selective", front=True)   # new videos first: their excerpt waits on it
            elif self.on_new:
                self.on_new(vid)
            return 200, "text/html; charset=utf-8", render_page(d)
        finally:
            self.lock.release()


# ---------------------------------------------------------------- opened without a script
# yousnr.com/ID for a new video is a waiting screen whose script asks the server for the transcript. AI tools, link
# previews and old browsers don't run it, so Cloudflare sends them to /api/open/ID instead (deploy/worker.js). A new
# transcript takes around ten seconds, longer in a queue, and some of them give up sooner: hold on for the ones that
# can wait, and tell the others when to come back.
HTML = "text/html; charset=utf-8"
OPEN_FIRST = 3                # an answer that's there within this many seconds goes out as it is
OPEN_WAIT = 55                # hold on this long for a new transcript (many tools give up after a minute)
OPEN_BEAT = 2                 # ...sending a blank line this often, so the other end knows it's still coming
HASTY = {"ChatGPT-User", "Perplexity-User"}      # known to give up after 5-8 seconds, so they're never held

_PREVIEWS = re.compile(r"discord|slack|twitterbot|facebookexternalhit|facebot|telegram|whatsapp|linkedin|reddit|skype|"
                       r"bluesky|cardyb|mastodon|embedly|iframely|snapchat|viber", re.I)
_FOR_SOMEONE = re.compile(r"-user\b|duckassist", re.I)       # reading one page because a person asked
_CRAWLERS = re.compile(r"bot\b|crawl|spider|slurp|externalagent", re.I)


def visitor(agent):
    """(name, kind) from a User-Agent, for something that doesn't run scripts. kind: "preview" (a link was shared),
    "crawler" (reads the whole web by itself) or "reader" (AI tools, scripts, old browsers)."""
    a = re.sub(r"\+?https?://\S+|\S+@\S+", " ", agent or "")      # their own links and addresses would confuse it
    m = (re.search(r"[\w.-]*(?:bot|crawl|spider|slurp|-user|external|assist)[\w.-]*", a, re.I)
         or re.match(r"\s*(?!Mozilla)[\w.-]+", a))
    name = m[0].strip()[:40] if m else "a browser" if "Mozilla" in a else "unnamed"
    kind = ("preview" if _PREVIEWS.search(a) else "reader" if _FOR_SOMEONE.search(a)
            else "crawler" if _CRAWLERS.search(a) else "reader")
    return name, kind


def about(secs):
    """25 -> "25 seconds", 130 -> "2 minutes"."""
    if secs < 55:
        return f"{max(5, 5 * round(secs / 5))} seconds"
    n = round(secs / 60) or 1
    return f"{n} minute" + ("s" if n != 1 else "")


def plain_page(vid, why=None, retry=None, secs=None, text=None):
    """What 404.html's script would show, written out: why there's no transcript (a REASONS key), or, with secs,
    that it's being made and is ready in about that long. That one carries a preview of the video, too."""
    e = html.escape
    page = (TEMPLATES / "404.html").read_text(encoding="utf-8")
    page = re.sub(r"<script>.*?</script>\n?", "", page, flags=re.S)
    if secs is None:
        head, usual = REASONS.get(why) or REASONS["failed"]
        text, more = e((text or usual).replace("{mins}", about(retry or 300))), ""
        title, tags = f"{head} — YouSNR", ""
    else:
        seen = {**(FETCHING.get(vid) or {}), **(BROWSER_META.get(vid) or {})}
        name, by = seen.get("title") or "", seen.get("channel") or ""
        head = "Getting the transcript…"
        text = (("“" + e(name) + "”" + (f" by {e(by)}" if by else "") if name else "This video")
                + " isn’t here yet. This is the first time anyone has opened it on YouSNR, so its transcript is being "
                  f"made now. Open this same address again in about {about(secs)} to read it.")
        more = ('<p class="mute">Reading this with a tool, and still getting this message after that? '
                "It may be showing a saved copy: add ?2 to the end of the address.</p>")
        title = (f"{name} — Transcript" if name else "YouTube transcript")
        desc = (f"{by}. " if by else "") + "Read this video as a transcript, with timestamps and chapters."
        img = f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg"
        tags = "".join(f'\n<meta {k}="{n}" content="{e(v)}">' for k, n, v in (
            ("name", "description", desc), ("property", "og:site_name", "YouSNR"), ("property", "og:title", title),
            ("property", "og:description", desc), ("property", "og:type", "article"),
            ("property", "og:url", f"{SITE}/{vid}/"), ("property", "og:image", img), ("property", "og:image:width", "480"),
            ("property", "og:image:height", "360"), ("name", "twitter:card", "summary_large_image")))
        tags += f'\n<meta http-equiv="refresh" content="{int(secs) + 3}">'
        title += " | YouSNR"
    body = (f'<a class="brand" href="{SITE}/"><span class="you">You</span><span class="snr">SNR</span></a><h2>{e(head)}</h2>'
            f'<p>{text}</p>{more}<p><a href="https://www.youtube.com/watch?v={vid}">Watch it on YouTube</a> · '
            f'<a href="{SITE}/recent/">Browse transcripts</a></p>')
    page = page.replace("<title>YouSNR</title>", f"<title>{e(title)}</title>" + tags, 1)
    return re.sub(r'(<div class="wrap" id="msg">).*?(</div>)', lambda m: m[1] + body + m[2], page, count=1, flags=re.S)


_publish_lock = threading.Lock()


# ---------------------------------------------------------------- Pangram (AI-text detection)
# A visitor can ask Pangram whether a transcript reads as AI-written. Each video is checked once, on the
# first ~1,500 words (Pangram charges per word); the result is saved in data/pangram/ID.json, shown on the
# page with a link to Pangram's own report, and published like any page. Its own monthly budget.
PANGRAM_API = "https://text.external-api.pangram.com"
PG_DIR = DATA / "pangram"
PG_USAGE = DATA / "_pangram_usage.json"          # this month's spending (kept on this computer only)
PG_PER_VISITOR_PER_HOUR = 3


def pangram_settings():
    e = os.environ.get
    return {"key": (e("PANGRAM_API_KEY") or "").strip(), "model": e("YOUSNR_PANGRAM_MODEL") or "pangram-4",
            "words": int(e("YOUSNR_PANGRAM_WORDS") or 400), "budget": float(e("YOUSNR_PANGRAM_BUDGET") or 5),
            "price": float(e("YOUSNR_PANGRAM_PRICE_PER_100_WORDS") or 0.05)}


def pangram_result(vid):
    try:
        return json.loads((PG_DIR / f"{vid}.json").read_text(encoding="utf-8"))
    except Exception:
        return None


def pangram_spent():
    try:
        u = json.loads(PG_USAGE.read_text(encoding="utf-8"))
        return float(u.get("spent", 0)) if u.get("month") == time.strftime("%Y-%m") else 0.0
    except Exception:
        return 0.0


PG_FILLER = re.compile(r"\b(?:u+m+|u+h+|e+r+m+|hm+|uh-huh|you know|i mean)\b", re.I)
PG_AD = re.compile(r"\b(?:sponsor(?:ed|s|ship)?|promo code|use code|discount code|link (?:is )?(?:down )?(?:below|in the description)"
                   r"|brought to you by|smash (?:that|the) like|hit (?:that|the) (?:like|subscribe)|subscribe|patreon|merch)\b", re.I)
PG_ABBR = re.compile(r"^(?:mr|mrs|ms|dr|prof|sr|jr|st|vs|etc|e\.g|i\.e|u\.s|u\.k|a\.m|p\.m|no|inc|ltd|co|approx|[a-z])\.$", re.I)


def _pg_words(d):
    """Every word the page shows (corrections in, [tags] out), with its line index."""
    fixed = (d.get("corrected") or {}).get("lines") or {}
    out = []
    for i, s in enumerate(d["segments"]):
        pieces = fixed.get(str(i))
        t = " ".join(p for p, _ in pieces if p) if pieces else s["text"]
        t = re.sub(r"[\s\u200b-\u200d\ufeff]+", " ", re.sub(r"\[[^\[\]]{0,60}\]", " ", t)).strip()
        out += [(w, i) for w in t.split()]
    return out


def _pg_ends_sentence(w, nxt):
    if not re.search(r"[.!?…]['\"”’)\]]*$", w):
        return False
    if PG_ABBR.match(re.sub(r"['\"”’)\]]+$", "", w)):
        return False
    c = re.sub(r"^['\"“‘(\[]+", "", nxt or "")[:1]
    return not c or c.isdigit() or c.upper() == c          # a capital, or a script without capitals


def _pg_score(ws, n_units, punctuated, start, max_words):
    """How much a stretch reads like written prose, the kind Pangram is built for: full sentences, few
    um/uh/you-know, few stumbles (the the), not a back-and-forth of questions, no sponsor read or intro."""
    n = len(ws)
    text = " ".join(w for w, _ in ws)
    norm = [re.sub(r"\W+", "", w.lower()) for w, _ in ws]
    per100 = 100 / max(1, n)
    fillers = len(PG_FILLER.findall(text)) * per100
    stumbles = sum(1 for k in range(1, n) if norm[k] and norm[k] == norm[k - 1]) * per100
    questions = text.count("?") * per100
    score = 2.0 * n / max_words                              # use the words paid for
    score -= 0.6 * fillers + 0.4 * stumbles + 0.4 * questions
    if punctuated:
        score -= abs(min(n / max(1, n_units), 40) - 18) / 18  # very choppy or run-on sentences
    if PG_AD.search(text):
        score -= 5                                           # sponsor reads are someone else's script
    if start < 20:
        score -= 1                                           # the hook and intro
    return score


def pangram_lifetime():
    try:
        u = json.loads(PG_USAGE.read_text(encoding="utf-8"))
        return float(u.get("total", u.get("spent", 0)))
    except Exception:
        return 0.0


def pangram_text(d, max_words):
    """What to send to Pangram: about max_words words of the transcript as the page shows it, from the
    stretch that reads most like written prose (whole sentences), since that's what Pangram is built for and
    where a script written with AI would show. A short transcript is sent whole.
    Returns (text, words, [(char offset, line index)], whole transcript?)."""
    ws = _pg_words(d)
    segs = d["segments"]
    if len(ws) > max_words:
        ends = [k for k in range(len(ws)) if _pg_ends_sentence(ws[k][0], ws[k + 1][0] if k + 1 < len(ws) else "")]
        punctuated = len(ends) >= max(3, len(ws) / 60)        # a sentence end at least every ~60 words
        if punctuated:                                       # units: whole sentences
            starts = [0] + [k + 1 for k in ends if k + 1 < len(ws)]
        else:                                                # no punctuation: whole lines
            starts = [k for k in range(len(ws)) if k == 0 or ws[k][1] != ws[k - 1][1]]
        bounds = starts + [len(ws)]
        best = None
        for a in range(len(starts)):
            b = a
            while b + 1 < len(bounds) and bounds[b + 1] - bounds[a] <= max_words:
                b += 1
            n = bounds[b] - bounds[a]
            if b == a or n < min(150, max_words * 0.6):
                continue
            sc = _pg_score(ws[bounds[a]:bounds[b]], b - a, punctuated, float(segs[ws[bounds[a]][1]]["start"]), max_words)
            if best is None or sc > best[0]:
                best = (sc, bounds[a], bounds[b])
        picked, whole = (ws[best[1]:best[2]] if best else ws[:max_words]), False
    else:
        picked, whole = ws, True
    parts, offsets, pos, last = [], [], 0, None
    for w, li in picked:
        if li != last:
            offsets.append((pos, li))
            last = li
        parts.append(w)
        pos += len(w) + 1
    return " ".join(parts), len(picked), offsets, whole


def pangram_pick_json(d):
    """The stretch a Pangram check would send, for the page: its words (for "check it yourself") and times."""
    text, words, offsets, whole = pangram_text(d, pangram_settings()["words"])
    if not offsets:
        return "null"
    segs, a, b = d["segments"], offsets[0][1], offsets[-1][1]
    end = float(segs[b + 1]["start"]) if b + 1 < len(segs) else float(segs[b]["start"]) + float(segs[b].get("dur") or 4)
    return json.dumps({"text": text, "words": words, "whole": whole, "from": float(segs[a]["start"]), "to": end},
                      ensure_ascii=False).replace("</", "<\\/")


class PangramError(Exception):
    """.args[0] is the code the page shows a message for; .status the HTTP status."""
    def __init__(self, code, status=502):
        super().__init__(code)
        self.status = status


class Pangram:
    def __init__(self, fetcher):
        self.fetcher = fetcher
        self.jobs, self.lock = {}, threading.Lock()       # video ID -> check in progress (or just finished)
        self.run_lock = threading.Lock()                  # one check at a time
        self.visitors = {}

    def enabled(self):
        return bool(pangram_settings()["key"])

    def check(self, vid, ip, poll=True):
        """Returns (status, body). Starts a check if there's no saved result, then waits up to JOB_WAIT."""
        r = pangram_result(vid)
        if r:
            return 200, json.dumps(r)
        f = DATA / f"{vid}.json"
        if not f.exists():
            return 404, json.dumps({"error": "not_found"})
        st = pangram_settings()
        if not st["key"]:
            return 503, json.dumps({"error": "pangram_off"})
        with self.lock:
            now = time.time()
            for k in [k for k, j in self.jobs.items() if j["done"].is_set() and now - j["end"] > JOB_KEEP]:
                del self.jobs[k]
            job = self.jobs.get(vid)
            if job is None:
                d = json.loads(f.read_text(encoding="utf-8"))
                text, words, offsets, whole = pangram_text(d, st["words"])
                if words < 50:
                    return 422, json.dumps({"error": "too_short"})
                cost = -(-words // 100) * st["price"]
                if pangram_spent() + cost > st["budget"] + 1e-9:
                    return 402, json.dumps({"error": "pangram_budget"})
                hits = [t for t in self.visitors.get(ip, []) if now - t < 3600]
                if len(hits) >= PG_PER_VISITOR_PER_HOUR:
                    return 429, json.dumps({"error": "slow_down"})
                self.visitors[ip] = hits + [now]
                job = self.jobs[vid] = {"done": threading.Event(), "result": None, "start": now, "end": 0}
                threading.Thread(target=self._run, args=(vid, job, d, text, words, offsets, whole, cost, st),
                                 daemon=True).start()
        if job["done"].wait(JOB_WAIT if poll else 120):
            return job["result"]
        return 202, json.dumps({"working": True, "secs": int(time.time() - job["start"])})

    def _run(self, vid, job, d, text, words, offsets, whole, cost, st):
        try:
            with self.run_lock:
                res = self._ask(text, st)
                out = self._summary(d, res, words, offsets, whole, st)
                PG_DIR.mkdir(parents=True, exist_ok=True)
                write_atomic(PG_DIR / f"{vid}.json", json.dumps(out, ensure_ascii=False, indent=1))
                month = time.strftime("%Y-%m")
                write_atomic(PG_USAGE, json.dumps({"month": month, "spent": round(pangram_spent() + cost, 4),
                                                   "total": round(pangram_lifetime() + cost, 4)}))
                write_page(json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8")))
                self.fetcher.pending.append(vid)
            print(f"{time.strftime('%H:%M:%S')}  {vid}  pangram: {out['headline'] or out['short']} "
                  f"({round(out['ai'] * 100)}% AI, {round(out['assisted'] * 100)}% AI-assisted; "
                  f"{words} words, ${cost:.2f}; ${pangram_spent():.2f} of ${st['budget']:.2f} this month)")
            job["result"] = (200, json.dumps(out))
        except PangramError as e:
            print(f"{time.strftime('%H:%M:%S')}  {vid}  pangram failed: {e.args[0]}")
            job["result"] = (e.status, json.dumps({"error": e.args[0]}))
        except Exception as e:
            print(f"{time.strftime('%H:%M:%S')}  {vid}  pangram failed: {e.__class__.__name__}: {str(e)[:200]}")
            job["result"] = (502, json.dumps({"error": "pangram_failed"}))
        finally:
            job["end"] = time.time()
            job["done"].set()

    @staticmethod
    def _ask(text, st):
        import requests
        h = {"x-api-key": st["key"], "Content-Type": "application/json"}
        r = requests.post(f"{PANGRAM_API}/task", headers=h, timeout=30,
                          json={"text": text, "model": st["model"], "public_dashboard_link": True})
        if r.status_code in (401, 403):
            print("  Pangram refused the API key (check PANGRAM_API_KEY)")
            raise PangramError("pangram_off", 503)
        if r.status_code == 402:
            print("  Pangram says the account is out of credits")
            raise PangramError("pangram_credits", 503)
        if r.status_code == 429:
            raise PangramError("busy", 503)
        if r.status_code >= 400:
            print(f"  Pangram HTTP {r.status_code}: {r.text[:200]}")
            raise PangramError("pangram_failed")
        tid = r.json()["task_id"]
        deadline = time.time() + 240
        while True:
            time.sleep(2)
            g = requests.get(f"{PANGRAM_API}/task/{tid}", headers=h, timeout=30)
            if g.status_code >= 400:
                print(f"  Pangram HTTP {g.status_code}: {g.text[:200]}")
                raise PangramError("pangram_failed")
            res = g.json()
            if res.get("stage") == "STAGE_SUCCESS":
                return res
            if res.get("stage") == "STAGE_FAILED" or time.time() > deadline:
                print(f"  Pangram task {res.get('stage') or 'timed out'}: {str(res.get('error') or '')[:200]}")
                raise PangramError("pangram_failed")

    @staticmethod
    def _summary(d, res, words, offsets, whole, st):
        """What the page needs: the verdict, the three shares, which stretches were flagged (as times),
        and Pangram's shareable report."""
        import bisect
        segs, starts = d["segments"], [o for o, _ in offsets]

        def line_at(ix):
            return offsets[max(0, bisect.bisect_right(starts, max(0, int(ix))) - 1)][1]

        def end_of(i):
            s = segs[i]
            return float(s["start"]) + float(s.get("dur") or 0) if s.get("dur") else (
                float(segs[i + 1]["start"]) if i + 1 < len(segs) else float(s["start"]) + 4)
        flagged = []
        for w in res.get("windows") or []:
            label = (w.get("label") or "").lower()
            kind = "ai" if label.startswith("ai-gen") or label == "ai" else "assisted" if "assist" in label else None
            if not kind or w.get("start_index") is None:
                continue
            a, b = line_at(w["start_index"]), line_at(max(w["start_index"], (w.get("end_index") or w["start_index"]) - 1))
            fr, to = float(segs[a]["start"]), end_of(b)
            if flagged and fr < flagged[-1]["to"] and flagged[-1]["kind"] != kind:
                fr = flagged[-1]["to"]                    # two kinds share a line: don't overlap the times
            if flagged and flagged[-1]["kind"] == kind and fr <= flagged[-1]["to"] + 1:
                flagged[-1]["to"] = max(flagged[-1]["to"], to)
            elif to > fr:
                flagged.append({"kind": kind, "from": fr, "to": to, "confidence": w.get("confidence") or ""})
        last = offsets[-1][1] if offsets else 0
        return {"checked": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
                "model": str(res.get("version") or st["model"]), "words": words, "whole": whole,
                "from": float(segs[offsets[0][1]]["start"]) if offsets else 0.0, "until": end_of(last), "picked": True, "headline": res.get("headline") or "", "short": res.get("prediction_short") or "",
                "ai": float(res.get("fraction_ai") or 0), "assisted": float(res.get("fraction_ai_assisted") or 0),
                "human": float(res.get("fraction_human") or 0), "flagged": flagged[:20],
                "link": res.get("dashboard_link") or res.get("public_dashboard_link") or ""}


def publish(fetcher, quiet_if_none=True):
    """Commit and push the pages made since the last push. Returns True if nothing is left waiting."""
    with _publish_lock:
        if not fetcher.pending:
            return True
        ids, fetcher.pending = fetcher.pending[:], []
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0")

        def git(*a):
            return subprocess.run(["git", *a], cwd=ROOT, env=env, capture_output=True, text=True, timeout=180,
                                  creationflags=NOWIN)
        lock = ROOT / ".git" / "index.lock"           # left behind if the computer lost power mid-commit
        if lock.exists() and time.time() - lock.stat().st_mtime > 600:
            lock.unlink(missing_ok=True)
        try:
            git("add", "-A", "data", "docs")
            uniq = list(dict.fromkeys(ids))
            c = git("commit", "-m", f"add {len(uniq)} transcript(s): {' '.join(uniq[:10])}")
            if c.returncode != 0 and "nothing to commit" in (c.stdout + c.stderr):
                return True
            r = git("push")
            if r.returncode != 0 and re.search(r"rejected|fetch first|non-fast-forward", r.stderr + r.stdout):
                m = git("pull", "--no-rebase", "--no-edit")      # someone else pushed (a code update): merge, retry
                if m.returncode == 0:
                    r = git("push")
                else:
                    git("merge", "--abort")
        except subprocess.TimeoutExpired:
            r = None
        if r is not None and r.returncode == 0:
            print(f"  published {len(dict.fromkeys(ids))} new page(s) to GitHub")
            return True
        err = "timed out" if r is None else (r.stderr or r.stdout).strip().splitlines()[-1:]
        print(f"  git push failed (will retry): {err}")
        fetcher.pending = ids + fetcher.pending
        return False


def push_due(now, last, pushes_last_hour, soon, every):
    """Publish now? Normally at most every `every` seconds; a new video's excerpt (soon) after just
    PUSH_SOON, unless that would pass GitHub Pages' soft limit of 10 builds an hour."""
    if now - last >= every:
        return True
    return bool(soon) and now - last >= PUSH_SOON and pushes_last_hour < PAGES_BUILDS_PER_HOUR


def publisher(fetcher, every):
    """Commit and push new pages to GitHub in batches, so they become static and instant."""
    if not (ROOT / ".git").exists():
        print("  (not a git repo: new pages won't be published to GitHub)")
        return
    last, recent = 0.0, []
    while True:
        time.sleep(5)
        if not fetcher.pending:
            continue
        now = time.time()
        recent[:] = [t for t in recent if now - t < 3600]
        if not push_due(now, last, len(recent), fetcher.push_soon, every):
            continue
        fetcher.push_soon = False
        last = now
        recent.append(now)
        if not publish(fetcher):
            last = time.time() - every + 60       # retry in about a minute


TUNNEL_TOKEN_FILE = ROOT / "tunnel-token.txt"   # never commit this (it's in .gitignore)


TUNNEL = {"state": "off"}                       # shown by `status`


class Tunnel:
    """Runs cloudflared next to the server and restarts it if it ever stops."""
    PID = RUN / "tunnel.pid"

    def __init__(self):
        self.proc, self.stopping = None, threading.Event()

    def start(self):
        import shutil
        if not TUNNEL_TOKEN_FILE.exists():
            print("  tunnel: off (no tunnel-token.txt), so only this computer can reach the server")
            return self
        token = TUNNEL_TOKEN_FILE.read_text(encoding="utf-8").strip().split()[-1]   # tolerate a pasted full command
        exe = (os.environ.get("YOUSNR_CLOUDFLARED") or shutil.which("cloudflared")
               or next((c for c in (r"C:\Program Files (x86)\cloudflared\cloudflared.exe",
                                    r"C:\Program Files\cloudflared\cloudflared.exe") if Path(c).exists()), None))
        if not exe:
            print("  tunnel: cloudflared isn't installed. Run:  winget install --id Cloudflare.cloudflared")
            return self
        old = alive(self.PID, ("cloudflared",))       # left over from a crash or power cut
        if old:
            kill(old)
        TUNNEL["state"] = "connecting"
        threading.Thread(target=self._run, args=(exe, token), daemon=True).start()
        print("  tunnel: connecting…")
        return self

    def _run(self, exe, token):
        fails, first = 0, True
        while not self.stopping.is_set():
            t0, connected, rejected = time.time(), False, False
            RUN.mkdir(exist_ok=True)
            self.proc = subprocess.Popen([exe, "tunnel", "--no-autoupdate", "run", "--token", token],
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                         text=True, encoding="utf-8", errors="replace", creationflags=NOWIN)
            self.PID.write_text(str(self.proc.pid), encoding="utf-8")
            with (ROOT / "tunnel.log").open("w" if first else "a", encoding="utf-8") as log:
                first = False
                for line in self.proc.stderr:
                    log.write(line)
                    log.flush()
                    if "Registered tunnel connection" in line and not connected:
                        connected = True
                        TUNNEL["state"] = "connected"
                        print("  tunnel: connected, api.yousnr.com is live")
                    elif " ERR " in line and "Unauthorized" in line:
                        rejected = True
            self.proc.wait()
            self.PID.unlink(missing_ok=True)
            # When systemd stops the service it signals cloudflared at the same moment as YouSNR,
            # so give YouSNR a moment to say "we're shutting down" before calling this a crash.
            if self.stopping.wait(3):
                break
            if rejected:
                TUNNEL["state"] = "token rejected"
                print("  tunnel: the token in tunnel-token.txt was rejected; copy it again from Cloudflare")
                break
            fails = fails + 1 if time.time() - t0 < 300 else 0
            wait = min(600, 15 * 2 ** max(0, min(fails, 6) - 1))
            TUNNEL["state"] = "restarting"
            print(f"  tunnel: stopped (see tunnel.log); starting it again in {wait} s")
            self.stopping.wait(wait)
        TUNNEL["state"] = "off"

    def stop(self):
        self.stopping.set()
        p = self.proc
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=10)
            except Exception:
                p.kill()
        self.PID.unlink(missing_ok=True)


def keep_awake(stop):
    """Windows: while plugged in, don't let the computer fall asleep on its own while YouSNR is on.
    On battery Windows sleeps and hibernates as usual, so a laptop never runs itself flat. The screen can
    still turn off, and choosing Sleep or Hibernate yourself always works. YOUSNR_KEEP_AWAKE=0 turns this off.
    Runs as its own thread (Windows ties the request to the thread that made it)."""
    if os.name != "nt" or os.environ.get("YOUSNR_KEEP_AWAKE", "1") == "0":
        return
    try:
        import ctypes

        class PowerStatus(ctypes.Structure):
            _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte),
                        ("BatteryLifePercent", ctypes.c_ubyte), ("SystemStatusFlag", ctypes.c_ubyte),
                        ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
        k32 = ctypes.windll.kernel32
        setstate = k32.SetThreadExecutionState
        setstate.argtypes, setstate.restype = [ctypes.c_uint32], ctypes.c_uint32
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
    except Exception:
        return
    awake = None
    while not stop.is_set():
        ps = PowerStatus()
        plugged = not k32.GetSystemPowerStatus(ctypes.byref(ps)) or ps.ACLineStatus != 0   # 255 = desktop/unknown
        if plugged != awake:
            setstate(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if plugged else 0))
            print("  plugged in: keeping this computer from sleeping on its own" if plugged else
                  "  on battery: Windows can sleep or hibernate as usual (YouSNR pauses while it does)")
            awake = plugged
        stop.wait(60)
    setstate(ES_CONTINUOUS)


SERVER_PID = RUN / "server.pid"
BG_PID = RUN / "background.pid"
STOP = RUN / "stop"                  # `python yousnr.py stop` creates this; the server sees it and shuts down cleanly
PY_NAMES = ("python", "yousnr")      # what our own processes look like in the task list
EXIT_ALREADY_RUNNING, EXIT_TURNED_OFF = 3, 4


def serve(port=8787, lang="en", push=True, push_every=PUSH_EVERY, host="127.0.0.1", tunnel=True, browser=True):
    import http.server

    class Server(http.server.ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = os.name != "nt"      # on Windows that would let two servers share the port

    srv = Server((host, port), None, bind_and_activate=False)
    try:                                            # claim the port first: only one YouSNR at a time
        srv.server_bind()
        srv.server_activate()
    except OSError:
        srv.server_close()
        if alive(BG_PID, PY_NAMES):
            print("YouSNR is already running in the background, so there's nothing to start.\n"
                  "  python yousnr.py status    see what it's doing\n"
                  "  python yousnr.py stop      turn it off (then this window version can run)")
        else:
            print(f"Port {port} is already in use: YouSNR is probably already running in another window.")
        sys.exit(EXIT_ALREADY_RUNNING)
    RUN.mkdir(exist_ok=True)
    STOP.unlink(missing_ok=True)
    background = isinstance(sys.stdout, LogFile)
    how = "service" if os.environ.get("INVOCATION_ID") else "background" if background else "window"
    SERVER_PID.write_text(f"{os.getpid()} {how}", encoding="utf-8")
    started = time.time()

    fetcher, wanted = Fetcher(lang, browser), LiveWanted()

    def is_live(vid):
        return (fetcher.missing.get(vid) or {}).get("reason") == "live"

    def live_now(vid):
        """A stream that's live as far as the server knows, for catchup.py (its page asks again every 10 minutes)."""
        m = fetcher.missing.get(vid) or {}
        return m if m.get("reason") == "live" and time.time() - m.get("at", 0) < 6 * 3600 else None

    sound = {"last": None, "busy": False, "times": []}

    def check_sound(vid):
        """Can this server still get a live stream's sound? One at a time, 8 an hour, and nothing is transcribed."""
        m, now = live_now(vid), time.time()
        sound["times"] = [t for t in sound["times"] if now - t < 3600]
        if m and not sound["busy"] and (sound["last"] or {}).get("video") != vid and len(sound["times"]) < 8:
            sound["busy"] = True
            sound["times"].append(now)

            def go():
                try:
                    catchup.check_sound(vid, yt_dlp_net_opts(), _yt_getter(), lambda r: sound.update(last=r))
                finally:
                    sound["busy"] = False
            threading.Thread(target=go, daemon=True).start()
        return {"busy": sound["busy"], "last": sound["last"], "trouble": late.trouble}

    late = catchup.CatchUp(net=yt_dlp_net_opts, get=_yt_getter(),
                           balance=lambda: (_account_left("assemblyai", _lifetime_spent()["assemblyai"]) or [None])[0])
    local = {f"http://localhost:{port}", f"http://127.0.0.1:{port}"}
    write_indexes()

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **k):
            super().__init__(*a, directory=str(DOCS), **k)

        def log_message(self, *a):
            pass

        def _cors(self):
            origin = self.headers.get("Origin", "")
            if origin in ALLOWED_ORIGINS or origin in local:
                self.send_header("Access-Control-Allow-Origin", origin)
                self.send_header("Vary", "Origin")

        def _send(self, status, ctype, body, retry=None):
            b = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(b)))
            self.send_header("Cache-Control", "no-store")
            if retry:
                self.send_header("Retry-After", str(int(retry)))
            self._cors()
            self.end_headers()
            try:
                self.wfile.write(b)
            except (BrokenPipeError, ConnectionResetError):
                pass                       # visitor closed the tab before it finished

        def _open(self, vid):
            """A video's page for anything that doesn't run the site's script (see "opened without a script")."""
            t0, ip = time.time(), self.headers.get("CF-Connecting-IP") or self.client_address[0]
            who, kind = visitor(self.headers.get("User-Agent"))
            if kind == "crawler" and not (DATA / f"{vid}.json").exists():     # a crawler is no reason to make one
                return self._send(404, HTML, plain_page(vid, "not_here"))

            def note(what):
                print(f"{time.strftime('%H:%M:%S')}  {vid}  {what}  {time.time() - t0:.1f}s  {ip}  {who}")

            code, _, body, _ = fetcher.page(vid, ip, True, OPEN_FIRST)
            held = code == 202 and kind == "reader" and who not in HASTY and fetcher.ready_in(vid) < OPEN_WAIT - 5
            if held:                                 # it'll be ready while they wait
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", HTML)
                    # no-transform: Cloudflare would compress it, and keep the blank lines until there's enough to
                    # compress. The first three (Dec 24, 2026) all arrived at the end.
                    self.send_header("Cache-Control", "no-store, no-transform")
                    self.end_headers()
                    while code == 202 and time.time() - t0 < OPEN_WAIT:
                        self.wfile.write(b"\n")
                        code, _, body, _ = fetcher.page(vid, ip, True, OPEN_BEAT)
                except (BrokenPipeError, ConnectionResetError):
                    return note("gave up")
            retry = None
            if code == 202:
                retry = fetcher.ready_in(vid)
                body = plain_page(vid, secs=retry)
                code = 200 if kind == "preview" else 202
            elif code != 200:
                j = json.loads(body)
                retry = j.get("retry") or {429: 600, 502: 60}.get(code)
                body, code = plain_page(vid, j.get("error"), retry, text=j.get("text")), 503 if code == 502 else code
            note(code)
            if not held:
                return self._send(code, HTML, body, retry)
            try:
                self.wfile.write(body.encode("utf-8"))
            except (BrokenPipeError, ConnectionResetError):
                note("gave up")

        def do_OPTIONS(self):
            self.send_response(204)
            self._cors()
            self.send_header("Access-Control-Allow-Methods", "GET")
            self.end_headers()

        def do_GET(self):
            path = urllib.parse.urlparse(self.path).path
            if path == "/api/health":
                return self._send(200, "application/json", json.dumps(
                    {"ok": True, "videos": len(_load_index()), "paused_for": max(0, int(fetcher.cooldown_until - time.time())),
                     "tunnel": TUNNEL["state"], "up": int(time.time() - started), "last_new": _STEPS["last"],
                     "live": wanted.totals(), "pay": catchup.mode(), "free_minutes": [round(catchup.free_spent(), 2), catchup.free_budget()]}))
            m = re.fullmatch(r"/api/live-check/([A-Za-z0-9_-]{11})", path)
            if m:
                return self._send(200, "application/json", json.dumps(check_sound(m.group(1))))
            if path == "/api/meters":                # the header's "what's left" tiles
                return self._send(200, "application/json", json.dumps(meters()))
            m = re.fullmatch(r"/api/excerpt/([A-Za-z0-9_-]{11})", path)
            if m:                                    # "In their words", before the page is republished
                vid = m.group(1)
                h = excerpt.html(vid, html.escape)
                if h:
                    out = {"html": h}
                    try:                             # the word check's count once it's over, so an open
                        d = json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8"))
                        if d.get("corrected"):       # page stops saying "double-checking"
                            out["fixes"] = fix_count(d)
                    except Exception:
                        pass
                    return self._send(200, "application/json", json.dumps(out))
                r = excerpt.result(vid)
                pending = (DATA / f"{vid}.json").exists() and excerpt.enabled() and not (r and r.get("failed"))
                return self._send(404, "application/json", json.dumps({"pending": bool(pending)}))
            m = re.fullmatch(r"/api/speakers/([A-Za-z0-9_-]{11})", path)
            if m:                                    # who says what, for a page that was opened before it was ready
                vid, data = m.group(1), None
                if (DATA / f"{vid}.json").exists():
                    data = speakers.page_data(vid, json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8")))
                if data:
                    return self._send(200, "application/json", json.dumps(data, ensure_ascii=False))
                return self._send(404, "application/json", json.dumps(
                    {"pending": (DATA / f"{vid}.json").exists() and voices.wants(vid)}))
            m = re.fullmatch(r"/api/page/([A-Za-z0-9_-]{11})", path)
            if m:
                vid = m.group(1)
                ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
                q = urllib.parse.urlparse(self.path).query or ""
                status, ctype, body, secs = fetcher.page(vid, ip, "poll=1" in q, 0 if "wait=0" in q else None)
                if status != 202:                    # "still working" answers would just be noise
                    print(f"{time.strftime('%H:%M:%S')}  {vid}  {status}  {secs:.1f}s  {ip}")
                if is_live(vid) and status == 404 and "wait=0" not in q:      # (wait=0 is Cloudflare asking first)
                    wanted.count("seen", vid, ip, fetcher.missing[vid].get("title", ""))
                return self._send(status, ctype, body)
            m = re.fullmatch(r"/api/open/([A-Za-z0-9_-]{11})", path)
            if m:
                return self._open(m.group(1))
            if path.startswith("/api/"):
                return self._send(404, "application/json", json.dumps({"error": "not_found"}))
            return super().do_GET()        # local preview of the site, like GitHub Pages

        def do_POST(self):
            u = urllib.parse.urlparse(self.path)
            m = re.fullmatch(r"/api/view/([A-Za-z0-9_-]{11})", u.path)
            if m:
                corrector.viewed(m.group(1))
                return self._send(204, "text/plain", "")
            m = re.fullmatch(r"/api/live/([A-Za-z0-9_-]{11})", u.path)
            if m:                                    # someone pressed "Catch me up" (not built yet: this counts them)
                if is_live(m.group(1)):
                    wanted.count("wanted", m.group(1), self.headers.get("CF-Connecting-IP") or self.client_address[0],
                                 fetcher.missing[m.group(1)].get("title", ""))
                return self._send(204, "text/plain", "")
            m = re.fullmatch(r"/api/(?:credits|catchup/([A-Za-z0-9_-]{11}))", u.path)
            if m:                                    # buying hours, and catching up with them (catchup.py)
                return self._catch_up(m.group(1))
            m = re.fullmatch(r"/api/pangram/([A-Za-z0-9_-]{11})", u.path)
            if m:
                ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
                status, body = pangram.check(m.group(1), ip, "poll=1" in (u.query or ""))
                return self._send(status, "application/json", body)
            return self._send(404, "application/json", json.dumps({"error": "not_found"}))

        def _catch_up(self, vid):
            ip = self.headers.get("CF-Connecting-IP") or self.client_address[0]
            try:                                     # the code is in the body, never in an address or the log
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n)) if 0 < n < 4000 else None
                if not isinstance(body, dict):
                    raise catchup.Refused("what")
                r, status = (late.stream(vid, body, ip, live_now(vid)) if vid else late.credits(body, ip, is_live)), 200
            except catchup.Refused as e:
                r, status = {"error": e.why, **e.more}, e.status
            except ValueError:
                r, status = {"error": "what"}, 400
            except Exception as e:
                print(f"    ! catch me up: {e.__class__.__name__}: {str(e)[:250]}")
                r, status = {"error": "failed"}, 502
            return self._send(status, "application/json", json.dumps(r, ensure_ascii=False))

        def send_error(self, code, message=None, explain=None):
            if code == 404:
                return self._send(404, "text/html; charset=utf-8", (DOCS / "404.html").read_text(encoding="utf-8"))
            return super().send_error(code, message, explain)

    srv.RequestHandlerClass = Handler
    corrector = fetcher.corrector = Corrector(fetcher)
    if acc is not None:
        acc.ON_BOT_CHECK = lambda: rotate_warp(fetcher)
    pangram = Pangram(fetcher)

    def excerpt_done(vid, urgent=False):       # put it on the page (and its line on /recent) and publish it
        write_page(json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8")))
        write_indexes()
        fetcher.pending.append(vid)
        if urgent:
            fetcher.push_soon = True
    excerpter = excerpt.Excerpter(excerpt_done, views=lambda: dict(corrector.views)).start()
    corrector.after_check = excerpter.now

    def speakers_done(vid, urgent=False):      # the page has a Speakers tab now: publish it
        write_page(json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8")))
        fetcher.pending.append(vid)
        if urgent:
            fetcher.push_soon = True
    voices = speakers.Worker(speakers_done, views=lambda: dict(corrector.views)).start()
    corrector.after_any = voices.now

    def on_new(vid):                           # a new video, when there's no word check to wait for
        excerpter.now(vid)
        voices.now(vid)
    fetcher.on_new = on_new

    def frames_done(vid):                        # put the scored frames on the page and publish it
        write_page(json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8")))
        fetcher.pending.append(vid)
    frames.Framer(frames_done, ytdlp_info=_ytdlp_info, get=_yt_get).start()
    if push:
        threading.Thread(target=publisher, args=(fetcher, push_every), daemon=True).start()
    print("YouSNR is ON" + {"service": "  (as a service)", "background": "  (in the background)"}.get(
        how, "   (close this window to turn it off)"))
    print(f"  local:  http://localhost:{port}/watch?v=265-EZJ_aJE")
    if corrector.enabled:
        st = acc.settings()
        print(f"  corrections: on ({engines_line()}); budget ${acc.spent_this_month():.2f} of "
              f"${st['budget']:.2f} used this month; full re-transcription at {st['full_at']} views")
    else:
        print("  corrections: off (set ELEVENLABS_API_KEY / ASSEMBLYAI_API_KEY to turn on)")
    est = excerpt.settings()
    print(f"  In their words: on ({est['model']}); ${excerpt.spent():.2f} of ${est['budget']:.2f} used this month, "
          f"up to {est['per_hour']} an hour" if est["key"] else "  In their words: off (set ANTHROPIC_API_KEY to turn on)")
    sst = speakers.settings()
    print(f"  Speakers: on; ${speakers.spent():.2f} of ${sst['budget']:.2f} used this month, up to {sst['per_hour']} "
          "older conversations an hour" if speakers.enabled() else
          "  Speakers: off (needs ASSEMBLYAI_API_KEY and ANTHROPIC_API_KEY)")
    pst = pangram_settings()
    print(f"  Pangram checks: on; ${pangram_spent():.2f} of ${pst['budget']:.2f} used this month, first "
          f"{pst['words']} words per video" if pst["key"] else "  Pangram checks: off (set PANGRAM_API_KEY to turn on)")
    awake_stop = threading.Event()
    threading.Thread(target=keep_awake, args=(awake_stop,), daemon=True).start()
    tun = Tunnel().start() if tunnel else None
    print()

    asked_to_stop = threading.Event()
    try:                                       # `systemctl stop` on a server: finish up like `stop` does
        import signal
        def on_term(*_):
            if tun:
                tun.stopping.set()             # systemd signals cloudflared too: don't log that as a crash or restart it
            threading.Thread(target=srv.shutdown, daemon=True).start()
        signal.signal(signal.SIGTERM, on_term)
    except Exception:
        pass

    def watch_for_stop():
        while not STOP.exists():
            time.sleep(1)
        asked_to_stop.set()
        srv.shutdown()
    threading.Thread(target=watch_for_stop, daemon=True).start()

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        print("turning off…")
        srv.server_close()
        if corrector.enabled:
            corrector.finish(150)
        if push and fetcher.pending and (ROOT / ".git").exists():
            print(f"  publishing {len(fetcher.pending)} waiting page(s) first")
            publish(fetcher)
        if tun:
            tun.stop()
        awake_stop.set()
        if read_pid(SERVER_PID) == os.getpid():
            SERVER_PID.unlink(missing_ok=True)
        STOP.unlink(missing_ok=True)
        print("YouSNR is OFF")
    if asked_to_stop.is_set():
        sys.exit(EXIT_TURNED_OFF)


# ---------------------------------------------------------------- always on
# `autostart on` puts a shortcut in Windows' Startup folder. At sign-in it runs the keeper
# (`background`) with no window. The keeper starts the server hidden, writes everything to
# yousnr.log, and starts the server again if it ever stops. `stop` / `start` / `status` control it.

def python_for(windowless):
    """pythonw.exe runs with no window at all; python.exe started with NOWIN gets an invisible console
    that everything it starts (git, ffmpeg, cloudflared, the browser driver) shares, so nothing pops up."""
    exe = Path(sys.executable)
    if os.name != "nt":
        return str(exe)
    other = exe.with_name("pythonw.exe" if windowless else "python.exe")
    return str(other) if other.exists() else str(exe)


def health(port=8787, url=None, timeout=3):
    try:
        if url:
            opener = urllib.request.build_opener()
        else:
            url, opener = f"http://127.0.0.1:{port}/api/health", urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(urllib.request.Request(url, headers={"User-Agent": "yousnr-status"}), timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8"))
    except Exception:
        return None


def startup_folder():
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        ctypes.windll.shell32.SHGetFolderPathW(None, 7, None, 0, buf)      # 7 = the Startup folder
        if buf.value:
            return Path(buf.value)
    except Exception:
        pass
    return Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"


def autostart_on():
    return os.name == "nt" and (startup_folder() / "YouSNR.lnk").exists()


def run_background(port=8787):
    """The keeper: what the sign-in shortcut runs. No window; restarts the server if it stops."""
    use_log_file()
    RUN.mkdir(exist_ok=True)
    other = alive(BG_PID, PY_NAMES)
    if other and other != os.getpid():
        return
    BG_PID.write_text(str(os.getpid()), encoding="utf-8")
    py = python_for(windowless=False)
    fails, noted = 0, False

    def copy(stream):
        for line in stream:
            sys.stdout.write("  " + line)
    try:
        print(f"keeper started (process {os.getpid()})")
        while True:
            t0 = time.time()
            p = subprocess.Popen([py, "-X", "utf8", str(ROOT / "yousnr.py"), "serve", "--port", str(port), "--log", str(LOG)],
                                 cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                 text=True, encoding="utf-8", errors="replace", creationflags=NOWIN)
            threading.Thread(target=copy, args=(p.stderr,), daemon=True).start()
            code = p.wait()
            if code == EXIT_TURNED_OFF or read_pid(BG_PID) != os.getpid():
                break
            if code == EXIT_ALREADY_RUNNING:
                if not noted:
                    print("another YouSNR is already running (in a window?); taking over when it closes")
                    noted = True
                time.sleep(60)
                continue
            noted = False
            fails = fails + 1 if time.time() - t0 < 600 else 0
            wait = min(300, 10 * 2 ** max(0, min(fails, 6) - 1))       # 10 s, then longer if it keeps failing
            print(f"the server stopped unexpectedly (exit code {code}); starting it again in {wait} s")
            time.sleep(wait)
    finally:
        if read_pid(BG_PID) == os.getpid():
            BG_PID.unlink(missing_ok=True)
        print("keeper stopped")


SERVICE = Path("/etc/systemd/system/yousnr.service")      # installed by deploy/oracle-setup.sh


def as_service():
    return os.name != "nt" and SERVICE.exists()


def systemctl(*a):
    try:
        r = subprocess.run(["sudo", "-n", "systemctl", *a], capture_output=True, text=True, timeout=300)
    except Exception as e:
        print(f"  couldn't run systemctl: {e}")
        return False
    if r.returncode != 0 and (r.stderr or r.stdout).strip():
        print("  " + (r.stderr or r.stdout).strip().splitlines()[-1])
    return r.returncode == 0


def start_background(port=8787):
    if as_service():
        if health(port):
            print("YouSNR is already on.  (yousnr status)")
            return True
        print("Turning YouSNR on…", flush=True)
        systemctl("start", "yousnr")
        for _ in range(90):
            time.sleep(1)
            if health(port):
                print("YouSNR is ON.")
                return True
        print("It's still starting. Check in a minute with:  yousnr status")
        return False
    if health(port) or alive(BG_PID, PY_NAMES) or alive(SERVER_PID, PY_NAMES):
        print("YouSNR is already on.  (python yousnr.py status)")
        return True
    RUN.mkdir(exist_ok=True)
    STOP.unlink(missing_ok=True)
    cmd = [python_for(windowless=True), str(ROOT / "yousnr.py"), "background", "--port", str(port)]
    kw = dict(cwd=ROOT, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True)
    if os.name == "nt":
        flags = 0x00000008 | 0x00000200                  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
        try:                                              # + BREAKAWAY_FROM_JOB: keeps running after this window closes
            subprocess.Popen(cmd, creationflags=flags | 0x01000000, **kw)
        except OSError:
            subprocess.Popen(cmd, creationflags=flags, **kw)
    else:
        subprocess.Popen(cmd, start_new_session=True, **kw)
    print("Turning YouSNR on in the background…", flush=True)
    for _ in range(90):
        time.sleep(1)
        if health(port):
            print("YouSNR is ON. No window needed; you can close this one.")
            print("  python yousnr.py status    what it's doing      python yousnr.py stop    turn it off")
            return True
    print("It's still starting. Check in a minute with:  python yousnr.py status   (details in yousnr.log)")
    return False


def stop_background(wait=240):
    if as_service():
        print("Turning YouSNR off (it finishes what it's doing first)…", flush=True)
        systemctl("stop", "yousnr")
        LogFile().write("turned off with `yousnr stop`\n")
        print("YouSNR is OFF.  Turn it on again with:  yousnr start")
        if systemctl("is-enabled", "--quiet", "yousnr"):
            print("  It turns on again when the server restarts. To stop that too:  yousnr autostart off")
        return
    keeper = alive(BG_PID, PY_NAMES)
    if keeper:
        kill(keeper)                  # the keeper only restarts the server; it has nothing to save
    BG_PID.unlink(missing_ok=True)
    server = alive(SERVER_PID, PY_NAMES)
    if server:
        RUN.mkdir(exist_ok=True)
        STOP.write_text("stop", encoding="utf-8")
        print("Turning YouSNR off (it finishes what it's doing first)…", flush=True)
        end = time.time() + wait
        while time.time() < end and process_name(server):
            time.sleep(1)
        if process_name(server):
            kill(server, tree=True)
            print("  it didn't finish in time, so it was stopped")
    tunnel = alive(Tunnel.PID, ("cloudflared",))
    if tunnel:
        kill(tunnel)
    for f in (SERVER_PID, STOP, Tunnel.PID):
        f.unlink(missing_ok=True)
    if keeper or server:
        LogFile().write("turned off with `python yousnr.py stop`\n")
    if not (keeper or server):
        print("YouSNR was already off.")
        return
    print("YouSNR is OFF.")
    print("  Videos already on yousnr.com still work; new ones show \"server offline\" until it's on again.")
    if autostart_on():
        print("  It turns on again the next time you sign in to Windows. To stop that too:  python yousnr.py autostart off")


def _ago(secs):
    secs = int(secs)
    return (f"{secs // 86400} d {secs % 86400 // 3600} h" if secs >= 86400 else
            f"{secs // 3600} h {secs % 3600 // 60} min" if secs >= 3600 else f"{secs // 60} min")


# ---------------------------------------------------------------- donations (shown under the header's tiles)
DONATE = [("Buy Me a Coffee", "https://buymeacoffee.com/umarhq"),
          ("GitHub Sponsors", "https://github.com/sponsors/UmarPatel77")]


def meters_part(kind):
    """The header's paid-service tiles, shared by every page: templates/meters.css or meters.js."""
    return (TEMPLATES / f"meters.{kind}").read_text(encoding="utf-8").strip()


def streams_part():
    """The header's "Live streams" block, beside the tiles: templates/streams.html, with the price from catchup.py."""
    return (TEMPLATES / "streams.html").read_text(encoding="utf-8").strip() \
        .replace("{{PRICE}}", f"${catchup.PRICE_CENTS / 100:g}").replace("{{HOURS}}", str(catchup.HOURS))


def donate_links():
    return " \u00b7 ".join(f'<a href="{html.escape(u)}" target="_blank" rel="noopener">{html.escape(n)}</a>' for n, u in DONATE)


# ---------------------------------------------------------------- what's left (the header on every page)
BALANCES = DATA / "_balances.json"       # account balances you've told YouSNR about, and its spending then
_meters = {"at": 0.0, "el": None, "lock": threading.Lock()}


def _elevenlabs_account():
    """(left, limit, reset unix, plan) from ElevenLabs itself, checked at most every 10 minutes; None if it can't
    say (the key needs the "User" permission for this)."""
    with _meters["lock"]:
        if time.time() - _meters["at"] < 600:
            return _meters["el"]
        _meters["at"], _meters["el"] = time.time(), None
        k = (os.environ.get("ELEVENLABS_API_KEY") or "").strip()
        if k:
            try:
                import requests
                r = requests.get("https://api.elevenlabs.io/v1/user/subscription", headers={"xi-api-key": k}, timeout=10)
                b = r.json() if r.status_code == 200 else {}
                if "character_limit" in b:
                    _meters["el"] = (int(b["character_limit"]) - int(b.get("character_count") or 0),
                                     int(b["character_limit"]), b.get("next_character_count_reset_unix"),
                                     str(b.get("tier") or ""))
            except Exception:
                pass
        return _meters["el"]


def _lifetime_spent():
    """Everything YouSNR has spent on each service, from its own records."""
    out = {"elevenlabs": 0.0, "assemblyai": speakers.lifetime("assemblyai") + catchup.lifetime(), "pangram": pangram_lifetime(),
           "claude": excerpt.lifetime() + speakers.lifetime("claude")}
    if acc is not None:
        for m in acc._load_usage().values():
            for e, secs in (m.get("seconds") or {}).items():
                if e in out:
                    out[e] += acc.cost(e, secs)
    return out


def _account_left(service, spent_now):
    """An account balance you set (YOUSNR_BALANCE_<SERVICE>=what the dashboard shows now), minus what YouSNR
    has spent since you set it. None when it isn't set."""
    raw = (os.environ.get(f"YOUSNR_BALANCE_{service.upper()}") or "").strip().lstrip("$")
    try:
        amount = float(raw)
    except ValueError:
        return None
    try:
        b = json.loads(BALANCES.read_text(encoding="utf-8"))
    except Exception:
        b = {}
    cur = b.get(service) or {}
    if cur.get("amount") != amount:                      # a new balance: count from now
        cur = b[service] = {"amount": amount, "spent_then": round(spent_now, 5),
                            "set": datetime.datetime.now().isoformat(timespec="seconds")}
        try:
            write_atomic(BALANCES, json.dumps(b, indent=1))
        except Exception:
            pass
    return max(0.0, amount - (spent_now - float(cur.get("spent_then", 0)))), amount, cur.get("set", "")[:10]


PRICE_PAGES = {"elevenlabs": "https://elevenlabs.io/pricing/api", "assemblyai": "https://www.assemblyai.com/pricing",
               "pangram": "https://www.pangram.com/pricing?category=developers"}


def meters():
    """What's left for each paid service, for the page header. tiles: one line each (what's left: dollars, or for
    a speech-to-text account, hours of audio) plus a second in the service's own unit and when it refills. details (behind "What these mean"): how each
    service charges, what YouSNR used this month, and how YouSNR's caps and the accounts themselves refill.
    Not Claude: YouSNR can only estimate its spending there from token counts, which drift from the real bill
    (`yousnr balances` still shows the estimate)."""
    def money(x):
        return f"${x:,.2f}" if x < 100 else f"${x:,.0f}"

    def whole(x):
        return f"${x:g}" if float(x).is_integer() else f"${x:,.2f}"

    def short(n):
        return f"{n / 1000:.1f}k".replace(".0k", "k") if n >= 1000 else str(n)

    def hours(h):
        if h < 1:
            return f"{max(0, round(h * 60))} min"
        return f"{h:.1f} h" if h < 10 else f"{h:,.0f} h"

    def day(d):
        return f"{d:%b} {d.day}"

    today = datetime.date.today()
    first = datetime.date(today.year + (today.month == 12), today.month % 12 + 1, 1)   # YouSNR's caps reset then
    spent = _lifetime_spent()
    tiles, details, extra = [], [], []

    def tile(name, left, total, text, sub, note, into=tiles, low=None):
        into.append({"name": name, "text": text, "sub": sub, "note": note,
                     "low": (bool(total) and left / total < 0.15) if low is None else low})

    ep = excerpt.paused()                         # "In their words" stopped for every new video
    if ep:
        since = datetime.datetime.fromisoformat(ep["since"]).astimezone().date()
        details.append({"name": "In their words", "lines": [
            (f"Paused since {day(since)}: Claude, which writes them, refused YouSNR's requests (\"{ep['why']}\"). "
             "New videos get none until that's fixed; then YouSNR makes the ones it missed by itself")
            if ep["kind"] == "refused" else
            (f"Paused since {day(since)}: this month's budget for writing them is used up. They resume on the 1st "
             f"({day(first)}), and YouSNR then makes the ones it missed")]})

    engines = [e for e in ("elevenlabs", "assemblyai") if (os.environ.get(f"{e.upper()}_API_KEY") or "").strip()]
    if engines and acc is not None:
        cap = acc.settings()["budget"]
        month = acc.this_month()
        left = max(0.0, cap - float(month.get("usd", 0)))
        names = {"elevenlabs": "ElevenLabs", "assemblyai": "AssemblyAI"}
        out = {e: acc.out_of_credits(e) for e in engines}             # an account that ran out of credits
        running = [e for e in engines if not out[e]]
        rate = sum(acc.PRICE_PER_HOUR[e] for e in (running or engines))   # each unclear stretch goes to each
        tile("Word checks", left, cap, f"{money(left)}/{whole(cap)}", f"≈ {hours(left / rate)} of audio · resets {day(first)}",
             f"Word checks: {money(left)} of this month's {whole(cap)} left, about {hours(left / rate)} of audio "
             f"at ${rate:.2f} an hour; resets on the 1st")
        both = len(running) > 1
        if running and len(running) < len(engines):
            how = (f"{' and '.join(names[e] for e in engines if out[e])} is out of credits, so for now each unclear "
                   f"stretch goes to {names[running[0]]} alone, at ${rate:.2f} an hour: ")
        elif not running:
            how = "Both services are out of credits, so word checks wait until one is topped up: "
        else:
            how = (f"Each unclear stretch goes to both services below, so an hour of it costs ${rate:.2f}: " if both
                   else f"An hour of unclear audio costs ${rate:.2f}: ")
        details.append({"name": "Word checks", "lines": [
            f"YouSNR spends at most {whole(cap)} a month re-listening to words YouTube may have misheard: "
            f"{money(left)} left",
            how + f"about {hours(left / rate)} left",
            f"Resets on the 1st ({day(first)})"]})
        for e in engines:
            name, per = names[e], acc.PRICE_PER_HOUR[e]
            secs = float((month.get("seconds") or {}).get(e, 0))
            lines = [f"${per:.2f} per hour of audio: " + " + ".join(f"${p:.2f} {what}" for what, p in acc.PRICES[e])
                     + ", billed to the second",
                     f"This month: {hours(secs / 3600)} of audio, {money(secs / 3600 * per)}"]
            if out[e]:
                since = datetime.datetime.fromisoformat(out[e]["since"]).date()
                other = names[next((x for x in engines if x != e), e)]
                lines.insert(0, f"Out of credits since {day(since)}. Until it's topped up or the plan renews, "
                                f"{other} re-listens alone, and one service on its own only fills in bleeped words "
                                f"(YouSNR tries {name} again every {acc.RETRY_OUT // 3600} hours)")
            if e == "elevenlabs":
                el = _elevenlabs_account()
                m = acc.credits_per_hour(e)             # what an hour of audio has really cost it, in credits
                if m:
                    lines.insert(len(lines) - 1, f"Measured on YouSNR's checks: {m[0]:,.0f} credits per hour of audio "
                                                 f"(the median of its last {m[1]} check{'s' * (m[1] != 1)}, {hours(m[2] / 3600)} of audio)")
                if el:
                    a_left, a_limit, reset, plan = el
                    renews = f", renews {day(datetime.date.fromtimestamp(int(reset)))}" if reset else ""
                    h_left = a_left / m[0] if m else None
                    lines.append(f"Account: {short(a_left)} of {short(a_limit)} credits left"
                                 + (f", about {hours(h_left)} of speech to text" if m else
                                    " (in hours of audio once a check has measured what one costs)")
                                 + f"{renews}. The plan's credits come first"
                                 + (" and don't roll over" if plan.lower() == "free"
                                    else "; unused ones roll over, up to twice the plan")
                                 + "; after them, any prepaid Pay As You Go credits (they last 12 months)")
                    if out[e]:
                        tile(name, a_left, a_limit, "out of credits", renews.lstrip(", ") or "rare-word fixes paused",
                             "ElevenLabs is out of credits: until it's topped up or renews, only bleeped words get fixed",
                             low=True)
                    elif m:
                        tile(name, a_left, a_limit, f"{hours(h_left)} left", f"{short(a_left)} credits{renews}".replace(", ", " · "),
                             f"ElevenLabs account: {a_left:,} credits left, about {hours(h_left)} of speech to text at "
                             f"the {m[0]:,.0f} credits an hour YouSNR's checks have cost{renews}",
                             into=extra, low=a_left / max(a_limit, 1) < 0.15 or h_left < 3)
                    else:
                        tile(name, a_left, a_limit, f"{short(a_left)}/{short(a_limit)} cr", renews.lstrip(", ") or "credits",
                             f"ElevenLabs account: {a_left:,} of {a_limit:,} credits left{renews}", into=extra)
                else:
                    lines.append("Account: the plan's monthly allowance first, then any prepaid Pay As You Go balance "
                                 "(it lasts 12 months); when both are used up, ElevenLabs stops until the plan renews "
                                 "or it's topped up")
                    if out[e]:
                        tile(name, 0, 0, "out of credits", "rare-word fixes paused",
                             "ElevenLabs is out of credits: until it's topped up or renews, only bleeped words get fixed",
                             low=True)
            else:
                if speakers.enabled():
                    lines.append(f"It also tells voices apart in conversations, at ${speakers.PRICE:.2f} an hour, under a "
                                 "cap of its own (see Speakers)")
                a = _account_left(e, spent[e])
                if a:
                    a_left, amount, since = a
                    lines.append(f"Account: about {money(a_left)} left (≈ {hours(a_left / per)}); prepaid, "
                                 "never expires, refills only when topped up")
                    tile(name, a_left, amount, f"{hours(a_left / per)} left", f"{money(a_left)} · prepaid",
                         f"AssemblyAI account: about {money(a_left)} left (YouSNR's own tally since {since})", into=extra)
                else:
                    lines.append("Account: prepaid; it never expires and refills only when topped up")
                if out[e]:
                    tile(name, 0, 0, "out of credits", "rare-word fixes paused",
                         f"{name} is out of credits: until it's topped up, only bleeped words get fixed", low=True)
            details.append({"name": name, "lines": lines, "link": PRICE_PAGES[e]})
    if speakers.enabled():
        cap, used = speakers.settings()["budget"], speakers.usage()
        left = max(0.0, cap - float(used.get("spent", 0)))
        h = float(used.get("seconds", 0)) / 3600
        details.append({"name": "Speakers", "lines": [
            f"YouSNR spends at most {whole(cap)} a month working out who says what in interviews, podcasts and other "
            f"conversations: {money(left)} left, about {hours(left / speakers.PRICE)} of conversation",
            f"${speakers.PRICE:.2f} per hour of audio: " + " + ".join(f"${p:.2f} {what}" for what, p in speakers.PRICE_PARTS)
            + " (AssemblyAI), plus a cent or two a video for Claude to match the voices to names",
            f"This month: {hours(h)} of conversation, {money(float(used.get('spent', 0)))}",
            f"Resets on the 1st ({day(first)}). Videos with one person talking aren't sent"]
            + (["New videos wait for Claude here too (see In their words): it reads each one first, to tell whether "
                "it's a conversation"] if ep and ep["kind"] == "refused" else []),
            "link": PRICE_PAGES["assemblyai"]})
    pst = pangram_settings()
    if pst["key"]:
        per = -(-pst["words"] // 100) * pst["price"]
        used = pangram_spent()
        cap_left = max(0.0, pst["budget"] - used)
        a = _account_left("pangram", spent["pangram"])
        usable = min(cap_left, a[0]) if a else cap_left
        checks = int(usable / per + 1e-9) if per else 0     # (4.80 / 0.20 is 23.999... in floating point)
        done = round(used / per) if per else 0
        low_total, low_left = (a[1], a[0]) if a and a[0] / max(a[1], 1e-9) < cap_left / max(pst["budget"], 1e-9) \
            else (pst["budget"], cap_left)
        tile("Pangram", low_left, low_total, f"{money(cap_left)}/{whole(pst['budget'])}",
             f"{checks} check{'s' * (checks != 1)} · resets {day(first)}",
             f"Pangram checks: {money(cap_left)} of this month's {whole(pst['budget'])} left, about {checks} more "
             f"at {money(per)} each; resets on the 1st")
        lines = [f"${pst['price']:.2f} per 100 words; a check sends about {pst['words']} words: {money(per)}",
                 f"This month: {done} check{'s' * (done != 1)}, {money(used)}",
                 f"YouSNR's cap: {whole(pst['budget'])} a month, {money(cap_left)} left: {checks} more "
                 f"check{'s' * (checks != 1)}; resets on the 1st ({day(first)})"]
        lines.append(f"Account: about {money(a[0])} left; prepaid credits, refilled by buying more (or auto-refill)"
                     if a else "Account: prepaid credits, refilled by buying more (or auto-refill)")
        details.append({"name": "Pangram", "lines": lines, "link": PRICE_PAGES["pangram"]})
    return {"tiles": (tiles + extra)[:4], "details": details,
            "footnote": "Live from YouSNR's server. Rates are each service's list price."}


def _ytdlp_info(vid):
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, **yt_dlp_net_opts()}
    with yt_dlp.YoutubeDL(opts) as y:
        return y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)


def _yt_get(url):
    import requests
    r = requests.get(url, proxies=yt_requests_proxies(), timeout=30, headers={"User-Agent": UA})
    r.raise_for_status()
    return r.content


def _yt_getter():
    """_yt_get() for many small pieces: it keeps its connections."""
    import requests
    s = requests.Session()
    s.headers["User-Agent"] = UA
    s.proxies = yt_requests_proxies() or {}

    def get(url):
        r = s.get(url, timeout=30)
        r.raise_for_status()
        return r.content
    return get


def show_balances():
    """What's left in each service's account (where the service will say) and what YouSNR has spent on it
    this month. Only ElevenLabs reports a balance through its API; for the others this checks the key
    works and says where the balance is shown."""
    import requests
    month = time.strftime("%Y-%m")

    def get(url, headers):
        try:
            r = requests.get(url, headers=headers, timeout=15)
            try:
                return r.status_code, r.json()
            except Exception:
                return r.status_code, {}
        except Exception as e:
            return None, {"error": f"{e.__class__.__name__}"}

    def key_state(code, body):
        if code is None:
            return f"couldn't reach it ({body.get('error')})"
        if code in (401, 403):
            return "the key was refused (check it in ~/.config/yousnr.env)"
        if code >= 400:
            return f"answered HTTP {code}: {str(body)[:120]}"
        return "the key works"

    def count(n, word):
        return f"{n} {word}" + ("" if n == 1 else "s")

    def out_line(engine):                      # an account that refused a word check for lack of credits
        o = acc.out_of_credits(engine) if acc is not None else None
        if o:
            d = datetime.datetime.fromisoformat(o["since"])
            print(f"               OUT OF CREDITS since {d:%b} {d.day} {d:%H:%M}: word checks skip it and try it "
                  f"again every {acc.RETRY_OUT // 3600} hours ({o.get('why', '')[:90]})")

    def made_this_month(folder, field):
        n = 0
        for f in folder.glob("*.json"):
            try:
                if str(json.loads(f.read_text(encoding="utf-8")).get(field) or "").startswith(month):
                    n += 1
            except Exception:
                pass
        return n

    u = acc._load_usage().get(acc._month(), {}) if acc is not None else {}
    secs = u.get("seconds", {})
    ours = {e: (acc.cost(e, secs.get(e, 0)) if acc is not None else 0.0) for e in ("elevenlabs", "assemblyai")}
    print("What's left in each account, and what YouSNR has spent this month\n")
    life = _lifetime_spent()

    def told(service):                         # a balance you set with YOUSNR_BALANCE_<SERVICE>
        a = _account_left(service, life[service])
        return f"; about ${a[0]:.2f} of ${a[1]:g} left by YouSNR's tally since {a[2]}" if a else ""

    k = (os.environ.get("ELEVENLABS_API_KEY") or "").strip()
    if not k:
        acct = "no key set"
    else:
        code, b = get("https://api.elevenlabs.io/v1/user/subscription", {"xi-api-key": k})
        if code == 200 and "character_limit" in b:
            left = int(b.get("character_limit") or 0) - int(b.get("character_count") or 0)
            reset = b.get("next_character_count_reset_unix")
            when = (", resets " + time.strftime("%b %d", time.localtime(int(reset)))) if reset else ""
            m = acc.credits_per_hour("elevenlabs") if acc is not None else None
            acct = (f"{left:,} of {int(b['character_limit']):,} credits left ({b.get('tier') or '?'} plan{when})"
                    + (f"; about {left / m[0]:.1f} hours of speech to text at the {m[0]:,.0f} credits an hour "
                       f"YouSNR's last {m[1]} checks cost" if m else ""))
        elif code in (401, 403) and "permission" in json.dumps(b).lower():
            acct = ("this key isn't allowed to read the account balance; give it the 'User: read' permission "
                    "in ElevenLabs, or see the balance at https://elevenlabs.io/app/subscription")
        else:
            acct = key_state(code, b)
    print(f"  ElevenLabs   account: {acct}")
    print(f"               YouSNR this month: ${ours['elevenlabs']:.2f} ({secs.get('elevenlabs', 0) / 60:.0f} min of audio)")
    out_line("elevenlabs")

    k = (os.environ.get("ASSEMBLYAI_API_KEY") or "").strip()
    if not k:
        acct = "no key set"
    else:
        code, b = get("https://api.assemblyai.com/v2/transcript?limit=1", {"authorization": k})
        acct = key_state(code, b)
        if "balance" in json.dumps(b).lower():
            acct = "the balance is used up: top up at https://www.assemblyai.com/dashboard/account/billing"
        else:
            acct += "; AssemblyAI shows the balance only at https://www.assemblyai.com/dashboard/account/billing"
    print(f"  AssemblyAI   account: {acct}{told('assemblyai')}")
    print(f"               YouSNR this month: ${ours['assemblyai']:.2f} ({secs.get('assemblyai', 0) / 60:.0f} min of audio)")
    out_line("assemblyai")
    if speakers.enabled():
        su = speakers.usage()
        print(f"               speakers: ${float(su.get('spent', 0)):.2f} of the ${speakers.settings()['budget']:.2f} monthly "
              f"cap ({float(su.get('seconds', 0)) / 3600:.1f} h of conversation, Claude's part included)")
    if acc is not None:
        print(f"               word checks together: ${acc.spent_this_month():.2f} of the "
              f"${acc.settings()['budget']:.2f} monthly cap")

    st = excerpt.settings()
    if not st["key"]:
        acct = "no key set"
    else:
        code, b = get("https://api.anthropic.com/v1/models", {"x-api-key": st["key"], "anthropic-version": "2023-06-01"})
        acct = key_state(code, b) + "; the balance is on the Billing page at https://platform.claude.com"
    print(f"  Claude       account: {acct}{told('claude')}")
    print(f"               YouSNR this month: ${excerpt.spent():.2f} of ${st['budget']:.2f} "
          f"({count(made_this_month(excerpt.EX_DIR, 'made'), 'excerpt')})")

    pst = pangram_settings()
    acct = ("no key set" if not pst["key"] else
            "YouSNR can't read Pangram's balance; it's on your account page at https://www.pangram.com")
    print(f"  Pangram      account: {acct}{told('pangram')}")
    print(f"               YouSNR this month: ${pangram_spent():.2f} of ${pst['budget']:.2f} "
          f"({count(made_this_month(PG_DIR, 'checked'), 'check')})")


def show_status(port=8787, lines=15):
    keeper, server, h = alive(BG_PID, PY_NAMES), alive(SERVER_PID, PY_NAMES), health(port)
    try:
        how = SERVER_PID.read_text(encoding="utf-8").split()[1]
    except Exception:
        how = "background" if keeper else "window"
    if h:
        print("YouSNR is ON" + {"service": "  (as a service)", "background": "  (in the background)"}.get(how, "  (in a window)")
              + f", for {_ago(h.get('up', 0))}")
        n = h.get("videos", 0)
        print(f"  {n} video{'' if n == 1 else 's'} on the site")
        public = health(url="https://api.yousnr.com/api/health", timeout=10)
        print(f"  tunnel: {h.get('tunnel', '?')}; reachable from the internet: {'yes' if public else 'no'}")
        if h.get("paused_for"):
            print(f"  new videos paused for {max(1, h['paused_for'] // 60)} more min (YouTube asked us to slow down)")
    elif keeper or server:
        print("YouSNR is STARTING (or stuck). If this lasts more than a few minutes, see yousnr.log.")
    else:
        print("YouSNR is OFF")
    if os.name == "nt":
        print(f"  turns on when you sign in to Windows: {'yes' if autostart_on() else 'no'}")
    elif as_service():
        en = subprocess.run(["systemctl", "is-enabled", "yousnr"], capture_output=True, text=True).stdout.strip()
        print(f"  starts when the server starts: {'yes' if en == 'enabled' else 'no'}")
        timer = subprocess.run(["systemctl", "is-active", "yousnr-autodeploy.timer"],
                               capture_output=True, text=True).stdout.strip()
        failed = ROOT / ".deploy-failed"
        print("  auto-deploy from GitHub: " + ("paused (rm .hold to resume)" if (ROOT / ".hold").exists() else
              "on (checks every 2 min)" if timer == "active" else "off (run deploy/update.sh once to turn it on)")
              + (f"; the last update failed ({failed.read_text().strip()[:7]}), see: journalctl -u yousnr-autodeploy"
                 if failed.exists() else ""))
    if yt_proxy():
        print(f"  YouTube traffic goes through {yt_proxy()}  (check-youtube tests it)")
    try:
        sb, when = (SANDBOX_FILE.read_text(encoding="utf-8").splitlines() + ["", ""])[:2]
    except Exception:
        sb, when = "", ""
    if sb == "on":
        print(f"  browser sandbox: on  (last browser: {when})")
    elif sb:
        print(f"  browser sandbox: OFF  ({sb[4:].strip() or 'off'}; {when})"
              + (_sandbox_fix(sb).replace("  Fix:", "\n    fix:") + ", then restart YouSNR" if _sandbox_fix(sb) else ""))
    else:
        print("  browser sandbox: not checked yet (it is the next time the browser opens)")
    if acc is not None and acc.configured():
        st = acc.settings()
        print(f"  corrections: {engines_line()}; ${acc.spent_this_month():.2f} of ${st['budget']:.2f} used this month")
    else:
        print("  corrections: off (no ElevenLabs / AssemblyAI key found)")
    est = excerpt.settings()
    if est["key"]:
        have = sum(1 for f in DATA.glob("*.json") if ID_RE.match(f.stem)
                   and ((excerpt.result(f.stem) or {}).get("fragments")))
        print(f"  In their words: ${excerpt.spent():.2f} of ${est['budget']:.2f} used this month; "
              f"{have} of {sum(1 for f in DATA.glob('*.json') if ID_RE.match(f.stem))} videos have one")
        ep = excerpt.paused()
        if ep:
            t = datetime.datetime.fromisoformat(ep["since"]).astimezone()
            print(f"  In their words PAUSED since {t:%b} {t.day} {t:%H:%M}: {ep['why']}"
                  + ("  (fix it, then restart YouSNR)" if ep["kind"] == "refused"
                     else "  (resumes on the 1st, or raise YOUSNR_EXCERPT_BUDGET)"))
    else:
        print("  In their words: off (no ANTHROPIC_API_KEY)")
    if speakers.enabled():
        got = [speakers.result(f.stem) or {"new": True} for f in DATA.glob("*.json") if ID_RE.match(f.stem)]
        n = {k: sum(1 for r in got if r.get(k)) for k in ("people", "one", "new", "failed")}
        print(f"  Speakers: ${speakers.spent():.2f} of ${speakers.settings()['budget']:.2f} used this month; "
              f"{n['people']} conversation{'s' * (n['people'] != 1)} done, {n['one']} with one person talking, "
              f"{n['new']} still to look at" + (f", {n['failed']} failed" if n["failed"] else ""))
    else:
        print("  Speakers: off (needs ASSEMBLYAI_API_KEY and ANTHROPIC_API_KEY)")
    pst = pangram_settings()
    print(f"  Pangram checks: ${pangram_spent():.2f} of ${pst['budget']:.2f} used this month" if pst["key"]
          else "  Pangram checks: off (no PANGRAM_API_KEY)")
    if LOG.exists() and lines:
        tail = LOG.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
        print(f"\nLast {len(tail)} lines of yousnr.log:")
        for line in tail:
            print("  " + line)


def set_autostart(on):
    if as_service():
        if systemctl("enable" if on else "disable", "yousnr"):
            print("YouSNR now starts by itself whenever the server starts." if on else
                  "YouSNR no longer starts by itself when the server starts.")
        if on:
            start_background()
        return
    if os.name != "nt":
        print("autostart is for Windows. On a Linux server, run deploy/oracle-setup.sh (it sets up a service).")
        return
    lnk = startup_folder() / "YouSNR.lnk"
    if not on:
        lnk.unlink(missing_ok=True)
        print("YouSNR no longer turns on when you sign in to Windows.")
        if health() or alive(BG_PID, PY_NAMES):
            print("  It's still on right now.  python yousnr.py stop  turns it off.")
        return
    env = dict(os.environ, YS_LNK=str(lnk), YS_TARGET=python_for(windowless=True),
               YS_ARGS=f'"{ROOT / "yousnr.py"}" background', YS_DIR=str(ROOT))
    ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut($env:YS_LNK); $s.TargetPath=$env:YS_TARGET; "
          "$s.Arguments=$env:YS_ARGS; $s.WorkingDirectory=$env:YS_DIR; $s.WindowStyle=7; "
          "$s.Description='YouSNR transcript server (no window)'; $s.Save()")
    r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], env=env,
                       capture_output=True, text=True, timeout=60, creationflags=NOWIN)
    if not lnk.exists():
        sys.exit(f"Couldn't create the startup shortcut: {(r.stderr or r.stdout).strip()[:300]}")
    print("YouSNR now turns on by itself, with no window, whenever you sign in to Windows.")
    print(f"  (shortcut: {lnk}; you can also switch it in Task Manager > Startup apps)")
    start_background()


# ---------------------------------------------------------------- can this computer reach YouTube?

def check_youtube(vid="cPmVLrTA8AU", direct=False, browser=True):
    """Try each way YouSNR talks to YouTube and say which work. On a cloud server, this is how you
    find out whether Cloudflare WARP gets past YouTube's block on data-centre addresses."""
    import requests
    if direct:
        os.environ["YOUSNR_PROXY"] = ""
    px = yt_requests_proxies()
    print(f"Checking YouTube access {'through ' + yt_proxy() if yt_proxy() else 'directly (no proxy)'}"
          f"{' over IPv4' if yt_proxy() and yt_ipv4() else ''}, with video {vid}\n")
    passed = []

    def result(n, ok, text):
        passed.append(ok)
        print(f"  {n}. {'OK  ' if ok else 'FAIL'}  {text}")

    try:
        t = requests.get("https://www.cloudflare.com/cdn-cgi/trace", proxies=px, timeout=20).text
        kv = dict(line.split("=", 1) for line in t.splitlines() if "=" in line)
        print(f"  0. YouTube sees the address {kv.get('ip', '?')}  (Cloudflare WARP: {kv.get('warp', 'off')})")
    except Exception as e:
        if yt_proxy():
            print(f"  0. FAIL  couldn't get out through the proxy: {e.__class__.__name__}: {str(e)[:150]}")
            print("\nIs WARP connected?  warp-cli status   (then: warp-cli connect)")
            return False
        print(f"  0. (couldn't look up this computer's address: {e.__class__.__name__})")

    try:                                                   # 1. the watch page (title, music check, chapters)
        r = requests.get(f"https://www.youtube.com/watch?v={vid}&hl=en", proxies=px, timeout=25,
                         headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}, cookies={"SOCS": "CAI"})
        pr = _json_after(r.text, "ytInitialPlayerResponse = ") or {}
        ps = pr.get("playabilityStatus") or {}
        title = (pr.get("videoDetails") or {}).get("title", "")
        reason = " ".join(str(ps.get(k) or "") for k in ("reason", "messages")).strip()
        if ps.get("status") == "OK":
            result(1, True, f"watch page: \"{title}\"")
        elif "bot" in reason.lower() or "sign in" in reason.lower():
            result(1, False, "watch page: YouTube says \"Sign in to confirm you're not a bot\"")
        else:
            result(1, False, f"watch page: HTTP {r.status_code}, {ps.get('status') or 'no player data'} {reason[:120]}")
    except Exception as e:
        result(1, False, f"watch page: {e.__class__.__name__}: {str(e)[:150]}")

    try:                                                   # 2. caption files (backup + word-check comparison)
        tracks = list(transcript_api().list(vid))
        result(2, True, f"caption files: {len(tracks)} track(s)")
    except Exception as e:
        result(2, False, f"caption files: {e.__class__.__name__}: {(str(e).strip().splitlines() or [''])[0][:150]}")

    try:                                                   # 3. yt-dlp (audio for word checks)
        import yt_dlp
        class Quiet:
            def debug(self, m): pass
            warning = info = error = debug
        opts = {"quiet": True, "no_warnings": True, "skip_download": True, "logger": Quiet(), **yt_dlp_net_opts()}
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
        audio = [f for f in info.get("formats") or [] if f.get("vcodec") == "none" and f.get("acodec") != "none"]
        result(3, bool(audio), f"audio for word checks: {len(audio)} audio format(s)")
    except Exception as e:
        msg = str(e).replace("ERROR: ", "").strip().splitlines()[0] if str(e).strip() else e.__class__.__name__
        result(3, False, f"audio for word checks: {msg[:170]}")

    if browser:                                            # 4. the real thing: YouTube's transcript panel
        try:
            segs, chapters, track, how = fetch_browser(vid, offscreen=True)
            result(4, bool(segs), f"transcript panel in a browser: {len(segs)} lines ({how})")
        except Exception as e:
            result(4, False, f"transcript panel in a browser: {e.__class__.__name__}: {(str(e).splitlines() or [''])[0][:150]}")

    print()
    if all(passed):
        print("All good: this computer can run YouSNR.")
    elif passed and passed[-1] and browser:
        print("The transcript panel works, so new videos will work. Failed steps above only affect the backups"
              + (" and word checks" if len(passed) > 2 and not passed[2] else "") + ".")
    elif yt_proxy():
        print("YouTube is blocking this computer even through the proxy. On the cloud server, get a new WARP "
              "address and check again:\n  warp-cli disconnect; warp-cli registration delete; "
              "bash ~/yousnr/deploy/oracle-setup.sh")
    else:
        print("YouTube is blocking this computer (or it's offline).")
    return all(passed)


# ---------------------------------------------------------------- CLI

def main():
    load_windows_user_env()
    load_env_file()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add"); a.add_argument("videos", nargs="+"); a.add_argument("--lang", default="en")
    a.add_argument("--debug", action="store_true", help="save YouTube's replies and a screenshot to debug/")
    a.add_argument("--browser", action="store_true", help=argparse.SUPPRESS)   # now the default
    a.add_argument("--captions", action="store_true", help="skip the transcript panel; use the caption file only (faster)")
    a.add_argument("--player", action="store_true", help="get captions through the video player, like a viewer turning on CC")
    a.add_argument("--allow-music", action="store_true", help="add it even if YouTube marks it as music")
    a.add_argument("--no-correct", action="store_true", help="skip the speech-recognition check")
    a.add_argument("--show", action="store_true", help="show the browser window while it works")
    p = sub.add_parser("paste"); p.add_argument("video"); p.add_argument("file", nargs="?", help="omit to read the clipboard")
    p.add_argument("--title", default=""); p.add_argument("--channel", default="")
    p.add_argument("--no-meta", action="store_true", help="don't look up title/channel online")
    sub.add_parser("build")
    sub.add_parser("signin", help="sign YouSNR's browser in to YouTube (optional, helps the panel load)")
    co = sub.add_parser("correct", help="fix likely mistakes in YouTube's words (selective, or --full)")
    co.add_argument("videos", nargs="+"); co.add_argument("--full", action="store_true")
    co.add_argument("--engines", default="", help="e.g. elevenlabs,assemblyai (default: every engine with a key)")
    sub.add_parser("usage", help="speech-recognition spending this month")
    up = sub.add_parser("upgrade", help="bring older videos up to the current checking rules")
    up.add_argument("--dry-run", action="store_true", help="only show what would be done and the estimated cost")
    up.add_argument("--limit", type=int, default=0, help="at most this many paid upgrades this run")
    bo = sub.add_parser("bakeoff", help="compare the engines with YouTube on a few minutes of a video")
    bo.add_argument("video"); bo.add_argument("--minutes", type=float, default=5)
    bo.add_argument("--start", default="", help="where to start, e.g. 10:00 (default: middle of the video)")
    rm = sub.add_parser("remove", help="delete videos from the site")
    rm.add_argument("videos", nargs="+")
    sv = sub.add_parser("serve", help="on-demand server for any video (run on your own computer)")
    sv.add_argument("--port", type=int, default=8787); sv.add_argument("--lang", default="en")
    sv.add_argument("--no-push", action="store_true", help="don't publish new pages to GitHub")
    sv.add_argument("--no-tunnel", action="store_true", help="don't start the Cloudflare Tunnel")
    sv.add_argument("--captions", action="store_true", help="skip the transcript panel; use the caption file only (faster)")
    sv.add_argument("--log", nargs="?", const=str(LOG), default="", help="write to yousnr.log instead of the screen")
    for name, text in (("start", "turn YouSNR on in the background (no window)"),
                       ("stop", "turn YouSNR off"),
                       ("status", "is it on, is the tunnel up, spending, last lines of the log"),
                       ("background", "the always-on keeper that `start` and the sign-in shortcut run")):
        c = sub.add_parser(name, help=text)
        c.add_argument("--port", type=int, default=8787)
    ck = sub.add_parser("check-youtube", help="can this computer get transcripts from YouTube? (tests the proxy too)")
    ck.add_argument("video", nargs="?", default="cPmVLrTA8AU")
    ck.add_argument("--direct", action="store_true", help="ignore YOUSNR_PROXY (to compare)")
    ck.add_argument("--no-browser", action="store_true", help="skip the slow browser test")
    sub.add_parser("live", help="who saw the 'still live' page, and who pressed 'Catch me up'")
    tu = sub.add_parser("catch-up", help="try Catch me up on a stream that's live now: its last 10 minutes, about 4 cents")
    tu.add_argument("video")
    tu.add_argument("--minutes", type=float, default=10)
    sub.add_parser("balances", help="what's left in each paid service's account, and this month's spending")
    fr = sub.add_parser("frames", help="find and score YouTube's preview frames and pick the pictures for videos now "
                                       "(all that need it: --all; just list a video's pictures: --show)")
    fr.add_argument("videos", nargs="*")
    fr.add_argument("--all", action="store_true")
    fr.add_argument("--show", action="store_true", help="list the pictures already picked, without fetching anything")
    ex = sub.add_parser("excerpt", help="make (or remake) the 'In their words' fragments for videos now")
    ex.add_argument("videos", nargs="+")
    ex.add_argument("--force", action="store_true", help="replace a hand-picked excerpt too")
    sp = sub.add_parser("speakers", help="work out who says what in a conversation, for its Speakers tab")
    sp.add_argument("videos", nargs="+")
    sp.add_argument("--show", action="store_true", help="show what's saved, without asking anyone anything")
    sp.add_argument("--force", action="store_true", help="listen even if Claude thinks only one person talks, and replace what was put right by hand")
    sp.add_argument("--fresh", action="store_true", help="pay to listen again instead of using the saved answer")
    sp.add_argument("--name", action="append", default=[], metavar="N=NAME",
                    help="give speaker number N (as --show counts them) a name by hand; N= takes it away")
    sp.add_argument("--hide", action="store_true", help="no Speakers tab for this video")
    fg = sub.add_parser("forget", help="clear a remembered 'no captions'/'unavailable' result so it's tried again now")
    fg.add_argument("videos", nargs="+")
    au = sub.add_parser("autostart", help="on: turn on by itself whenever you sign in to Windows; off: don't")
    au.add_argument("switch", choices=["on", "off"])
    r = sub.add_parser("raw", help="save the raw caption track in all formats to debug/raw/")
    r.add_argument("videos", nargs="+"); r.add_argument("--lang", default="en")
    r.add_argument("--player", action="store_true", help="also save what YouTube's web player loads when CC is on")
    r.add_argument("--show", action="store_true", help="with --player: show the browser window")
    args = ap.parse_args()

    if args.cmd == "raw":
        for v in args.videos:
            vid = video_id(v)
            print(f"{vid}:")
            try:
                dump_raw(vid, args.lang)
            except Exception as e:
                print(f"  direct download failed: {e.__class__.__name__}: {str(e).splitlines()[0] if str(e) else ''}")
            if args.player:
                try:
                    fetch_player_captions(vid, show=args.show, save_raw=True)
                except Exception as e:
                    print(f"  player capture failed: {e.__class__.__name__}: {str(e).splitlines()[0] if str(e) else ''}")
        return

    if args.cmd == "add":
        global DEBUG_DIR
        if args.debug:
            DEBUG_DIR = ROOT / "debug"
        failed = 0
        for v in args.videos:
            vid = video_id(v)
            print(f"{vid}:")
            try:
                get_transcript(vid, args.lang, browser=not args.captions, show=args.show, player=args.player,
                               allow_music=args.allow_music)
            except Exception as e:
                failed += 1
                print(f"  failed: {e.__class__.__name__}: {str(e).splitlines()[0] if str(e) else ''}")
                continue
            if not args.no_correct and acc is not None and acc.available():
                try:
                    run_correction(vid)
                except Exception as e:
                    print(f"  correction skipped: {e.__class__.__name__}: {str(e)[:200]}")
        print(f"Site updated ({len(_load_index())} videos)")
        sys.exit(1 if failed else 0)

    if args.cmd == "paste":
        vid = video_id(args.video)
        text = Path(args.file).read_text(encoding="utf-8") if args.file else read_clipboard()
        segs, chapters = parse_pasted(text)
        segs = plain_captions(segs)
        if not segs:
            sys.exit("No timestamps found. On YouTube open the transcript, select it all, copy, then run this again."
                     if not args.file else "No timestamps found in that file.")
        print(f"  read {len(segs)} lines, {len(chapters)} chapters from the " + ("file" if args.file else "clipboard"))
        d = {"id": vid, "title": args.title, "channel": args.channel, "published": "", "chapters": chapters}
        if not args.no_meta and not (args.title and args.channel):
            m = fetch_metadata(vid)
            d["title"] = args.title or m["title"]
            d["channel"] = args.channel or m["channel"]
            d["published"] = m.get("published", "")
            d["chapters"] = chapters or m["chapters"]
        for sg in segs:
            sg["label"] = ts(sg["start"])
        d.update(segments=segs, track={"source": "youtube-panel (pasted)"}, source="paste")
        save(d)
        write_page(d)
        write_indexes()

    if args.cmd == "build":
        build()

    if args.cmd == "signin":
        signin()

    if args.cmd == "correct":
        if acc is None or not acc.configured():
            sys.exit("Set ELEVENLABS_API_KEY and/or ASSEMBLYAI_API_KEY first (see README), then open a new window.")
        # by hand: every service with a key, even one that ran out of credits (you may have just topped it up)
        engines = [e.strip() for e in args.engines.split(",") if e.strip()] or acc.configured()
        for v in args.videos:
            vid = video_id(v)
            print(f"{vid}:")
            try:
                run_correction(vid, "full" if args.full else "selective", engines)
            except Exception as e:
                print(f"  failed: {e.__class__.__name__}: {str(e)[:300]}")
        write_indexes()

    if args.cmd == "upgrade":
        if acc is None:
            sys.exit("correct.py is missing")
        index = ensure_index_fields()
        try:
            views = json.loads((DATA / "_views.json").read_text(encoding="utf-8"))
        except Exception:
            views = {}
        free = [v for v, e in index.items() if 0 < e.get("v", 0) < acc.CURRENT and not acc.pending(e)]
        paid = [(v, acc.pending(e)) for v, e in index.items() if acc.pending(e)]
        paid.sort(key=lambda x: -views.get(x[0], 0))
        price = sum(acc.PRICE_PER_HOUR[e] for e in (acc.available() or list(acc.ENGINES)))
        est_secs = 0.0
        for vid, rules in paid:
            e = index[vid]
            if acc.reasons_for(rules) is None:          # never checked: ~1/5 of the video gets sent
                est_secs += 0.2 * (e.get("dur") or 900)
            else:                                       # bleeps: a short clip around each
                est_secs += e.get("bleeps", 0) * (9 + 2 * acc.PAD + acc.GAP)
        print(f"Checking rules: v{acc.CURRENT}. Videos: {len(index)}.")
        for r in acc.RULES:
            n = sum(1 for _, rules in paid if r in rules)
            if n:
                print(f"  v{r['version']} {r['what']}: {n} video(s) need it")
        print(f"  {len(free)} video(s) only need their version updated (free)")
        print(f"  estimated cost for all paid upgrades: ~${est_secs / 3600 * price:.2f} "
              f"({est_secs / 60:.0f} min of audio x {len(acc.available()) or 2} engines); "
              f"this month so far ${acc.spent_this_month():.2f} of ${acc.settings()['budget']:.2f}")
        if args.dry_run:
            sys.exit(0)
        relaid = sum(1 for vid in free if run_upgrade(vid) == "relaid")
        if free:
            print(f"Free updates done ({len(free)} video(s); {relaid} page(s) changed).")
        if not acc.available():
            sys.exit("Set the API keys to run paid upgrades.")
        done = 0
        for vid, rules in paid:
            if args.limit and done >= args.limit:
                break
            print(f"{vid}:")
            try:
                if run_upgrade(vid) not in (None, "stamped", "relaid"):
                    done += 1
            except Exception as e:
                print(f"  stopped: {e.__class__.__name__}: {str(e)[:200]}")
                if e.__class__.__name__ == "OverBudget":
                    break
        write_indexes()
        print(f"Upgraded {done} video(s). Publish with: git add . ; git commit -m \"Upgrade transcripts\" ; git push")

    if args.cmd == "usage":
        if acc is None:
            sys.exit("correct.py is missing")
        u = acc._load_usage()
        st = acc.settings()
        m = u.get(acc._month(), {})
        print(f"This month: ${m.get('usd', 0):.3f} of ${st['budget']:.2f} budget")
        for eng, sec in (m.get("seconds") or {}).items():
            print(f"  {eng}: {sec / 60:.1f} minutes of audio")
        for row in (m.get("log") or [])[-15:]:
            print("  " + "  ".join(str(x) for x in row))
        print(f"Engines with keys: {engines_line() or 'none'}; primary: {st['primary']}; "
              f"full re-transcription at {st['full_at']} views")

    if args.cmd == "bakeoff":
        vid = video_id(args.video)
        f = DATA / f"{vid}.json"
        if not f.exists():
            sys.exit(f"Add the video first:  python yousnr.py add {vid}")
        d = json.loads(f.read_text(encoding="utf-8"))
        rep = acc.bakeoff(d, minutes=args.minutes, start=parse_ts(args.start) if args.start else None)
        print(f"{vid}: {ts(rep['from'])}–{ts(rep['to'])}, each engine compared with YouTube's transcript")
        for eng, r in rep["engines"].items():
            print(f"\n  {eng}: {r['differences']} differences in {r['words']} words")
            for lab, yt, heard in r["examples"]:
                print(f"    {lab:>7}  YouTube: {yt!r:<28} {eng}: {heard!r}")
        print(f"\nListen at those timestamps on YouTube to judge which engine is right more often.")

    if args.cmd == "remove":
        import shutil
        index = _load_index()
        for v in args.videos:
            vid = video_id(v)
            (DATA / f"{vid}.json").unlink(missing_ok=True)
            shutil.rmtree(DOCS / vid, ignore_errors=True)
            index.pop(vid, None)
            print(f"removed {vid}")
        write_atomic(INDEX, json.dumps(index, ensure_ascii=False, indent=0))
        write_indexes(index)

    if args.cmd == "serve":
        if args.log or sys.stdout is None:          # pythonw has no screen to print to
            use_log_file(args.log or LOG)
        serve(args.port, args.lang, push=not args.no_push, tunnel=not args.no_tunnel, browser=not args.captions)
    if args.cmd == "background":
        run_background(args.port)
    if args.cmd == "start":
        start_background(args.port)
    if args.cmd == "stop":
        stop_background()
    if args.cmd == "status":
        show_status(args.port)
    if args.cmd == "autostart":
        set_autostart(args.switch == "on")
    if args.cmd == "catch-up":
        catchup.try_out(video_id(args.video), yt_dlp_net_opts(), _yt_getter(), args.minutes)
    if args.cmd == "live":
        m, t = catchup.mode(), catchup.Ledger().totals()
        print({"off": "Catch me up isn't for sale (no STRIPE_SECRET_KEY).", "test": "Catch me up is in Stripe's test mode: "
               f"{t['test_hours']} of {catchup.TEST_HOURS} test hours used.", "on": "Catch me up is for sale."}[m])
        print(f"  Free minutes: ${catchup.free_spent():.2f} of ${catchup.free_budget():.2f} used this month.")
        if t["sold"] or t["refunded"]:
            print(f"  {t['sold']} sold (${t['sold'] * catchup.PRICE_CENTS / 100:.0f}), {t['refunded']} refunded; "
                  f"{t['hours_used']} hours used, {t['hours_owed']} still owed: keep ${t['hours_owed'] * catchup.COST:.2f} or "
                  "more in AssemblyAI for those.")
        w = LiveWanted()
        t = w.totals()
        print(f"{t['wanted']} of {t['seen']} people who opened a stream that was still live pressed \"Catch me up\" "
              f"({t['streams']} streams).")
        for vid, s in sorted(w.streams.items(), key=lambda x: (-x[1]["wanted"], -x[1]["seen"]))[:30]:
            print(f"  {s['wanted']:>4} of {s['seen']:<4} {vid}  {s.get('last', '')[:10]}  {s.get('title', '')[:70]}")
    if args.cmd == "balances":
        show_balances()

    if args.cmd == "frames" and args.show:
        for v in args.videos:
            vid = video_id(v)
            r = frames.result(vid) or {}
            ms = r.get("moments") or []
            print(f"{vid}: {r.get('count', 0)} frames, {r.get('w')}x{r.get('h')}, "
                  + (f"{len(ms)} pictures ({r.get('mode')})" if r.get("v", 1) >= frames.VERSION else "pictures not picked yet"))
            for t, i in ms:
                print(f"  {int(t) // 60}:{int(t) % 60:02d}  frame {i}  https://www.youtube.com/watch?v={vid}&t={int(t)}s")
        sys.exit(0)

    if args.cmd == "frames":
        fm = frames.Framer(lambda v: None, ytdlp_info=_ytdlp_info, get=_yt_get)
        vids = fm.todo() if args.all else [video_id(v) for v in args.videos]
        for vid in vids:
            try:
                fm.one(vid)
                write_page(json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8")))
            except Exception as fr_err:
                print(f"  {vid}: failed: {fr_err.__class__.__name__}: {str(fr_err)[:200]}")
        print("Saved. The server publishes them with the next new page (or run deploy/update.sh).")

    if args.cmd == "excerpt":
        if not excerpt.settings()["key"]:
            sys.exit("Set ANTHROPIC_API_KEY first (see README).")
        made = 0
        for v in args.videos:
            vid = video_id(v)
            if (excerpt.result(vid) or {}).get("pinned") and not args.force:
                print(f"  {vid}: its excerpt was picked by hand; add --force to replace it")
                continue
            try:
                if (excerpt.make(vid) or {}).get("fragments"):
                    made += 1
                write_page(json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8")))
            except Exception as ex_err:
                print(f"  {vid}: failed: {ex_err.__class__.__name__}: {str(ex_err)[:300]}")
        if made:
            print("Saved. The server publishes it with the next new page (or run deploy/update.sh).")

    if args.cmd == "speakers":
        if not (args.show or args.name or args.hide) and not speakers.enabled():
            sys.exit("Set ASSEMBLYAI_API_KEY and ANTHROPIC_API_KEY first (see README).")
        names = {}
        for x in args.name:
            n, eq, name = x.partition("=")
            if not eq or not n.strip().isdigit():
                sys.exit(f'--name needs a number and a name, like --name "2=Alex Spiro" (got {x!r})')
            names[int(n)] = name
        changed = 0
        for v in args.videos:
            vid = video_id(v)
            try:
                if args.hide:
                    speakers.hide(vid)
                elif names:
                    speakers.rename(vid, names)
                elif not args.show:
                    now = speakers.result(vid) or {}
                    if now.get("by") == "hand" and now.get("people") and not args.force:
                        print(f"  {vid}: its speakers were put right by hand; add --force to work them out again")
                        continue
                    speakers.make(vid, force=args.force, fresh=args.fresh)
                d = json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8"))
                for line in speakers.show(vid, d):
                    print(line)
                if not args.show:
                    write_page(d)
                    changed += 1
            except Exception as sp_err:
                print(f"  {vid}: failed: {sp_err.__class__.__name__}: {str(sp_err)[:300]}")
        if changed:
            print("Saved. The server publishes it with the next new page (or run deploy/update.sh).")

    if args.cmd == "forget":
        try:
            missing = json.loads(MISSING.read_text(encoding="utf-8"))
        except Exception:
            missing = {}
        for v in args.videos:
            vid = video_id(v)
            print(f"{vid}: " + ("forgotten, it'll be fetched again on the next visit" if missing.pop(vid, None)
                                else "nothing remembered for it"))
        write_atomic(MISSING, json.dumps(missing))
    if args.cmd == "check-youtube":
        sys.exit(0 if check_youtube(video_id(args.video), direct=args.direct, browser=not args.no_browser) else 1)


if __name__ == "__main__":
    main()
