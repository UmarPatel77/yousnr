"""Catch me up: read a stream that's still live. Its last 5 minutes are free for everyone; the rest is for people who
bought hours.

What's sold: $5 for 10 hours of stream, through Stripe Checkout. There are no accounts: a payment makes a code
(XXXX-XXXX-XXXX-XXXX) that holds the hours. The browser remembers it and Stripe prints it on the receipt.

    STRIPE_SECRET_KEY in ~/.config/yousnr.env
        none          not for sale: under the free minutes, the page only asks who'd want more
        sk_test_...   only with ?paytest=1 in the address, with Stripe's test cards, TEST_HOURS in all
        sk_live_...   for sale
    YOUSNR_FREE_BUDGET   dollars a month for the free minutes, default 5 (5 minutes cost about 2 cents)
    YOUSNR_CATCHUP=off   turns all of it off

One transcript per stream, shared by everyone: whoever asks for a part that's there gets it at once, a part that's
being written isn't started again, and asking for more only adds what's missing, newest first. Each buyer's hours are
taken as their parts are done, never more than the page said, never twice for the same part, and never for the minutes
that are free right now.

The sound: YouTube keeps a live stream as pieces of 1 to 5 seconds. The newest 15 minutes to an hour are listed in the
stream's own playlist; older ones are asked for by number, back to 12 hours ago (more than that isn't sold). AssemblyAI
writes it out, and songs.py leaves out the lyrics of songs. Nothing is published: the free page is still made from YouTube's captions once the
stream is over. Who bought what, and these transcripts, are in private_dir(), outside the project (it's a public
repository)."""
import json
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import correct
import songs
import speakers

PRICE_CENTS, HOURS = 500, 10                 # one pack, in US dollars
FREE = 300                                   # the newest seconds of any stream are free ...
FREE_EVERY = 300                             # ... and made again at most this often
FREE_PER_HOUR = 20                           # free minutes one visitor can start making, per hour
LONGEST = 12 * 3600                          # as far back as this goes: all of a shorter stream
SHORTEST = 60                                # less new stream than this isn't worth a run
PIECE = 1800                                 # half an hour at a time, so a long stream shows up bit by bit
CLOSE = 90                                   # two people asking this many seconds apart are asking for the same thing
COST = 0.21                                  # dollars per hour of sound (speakers.PRICE_PARTS, without telling voices apart)
LOW_BALANCE = 3.0                            # stop selling when less than this is left with AssemblyAI
TEST_HOURS = 4                               # everything test payments can use up, ever: they're free, AssemblyAI isn't
TRIES_PER_HOUR = 20                          # wrong codes, and checkouts started, per visitor
WAIT = 5                                     # seconds before asking YouTube again for a part that did not come (then 4 times that)
KEEP_DAYS = 30                               # how long a paid catch-up stays readable
SITE = "https://yousnr.com"
STRIPE = "https://api.stripe.com/v1"
STRIPE_VERSION = "2025-09-30.clover"
ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"  # no 0/O, 1/I/L, U
CODE = re.compile(rf"(?:[{ALPHABET}]{{4}}-){{3}}[{ALPHABET}]{{4}}")


class Refused(Exception):
    """Something to tell the visitor. why: a word the page knows."""
    def __init__(self, why, status=400, **more):
        super().__init__(why)
        self.why, self.status, self.more = why, status, more


def private_dir():
    d = Path(os.environ.get("YOUSNR_PRIVATE_DIR") or Path.home() / ".local" / "share" / "yousnr")
    (d / "live").mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    return d


def _write(path, data):
    tmp = Path(str(path) + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _read(path, empty):
    """The file, or `empty` if there isn't one yet. A file that's there but can't be read is an error: starting over
    would lose what people paid for."""
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return empty


# ---------------------------------------------------------------- Stripe
def _key():
    return (os.environ.get("STRIPE_SECRET_KEY") or "").strip()


def mode():
    """"on", "test" or "off"."""
    k = _key()
    if os.environ.get("YOUSNR_CATCHUP", "").strip().lower() in ("off", "0", "no"):
        return "off"
    return "test" if re.match(r"(sk|rk)_test_", k) else "on" if re.match(r"(sk|rk)_live_", k) else "off"


def stripe(method, path, fields=None):
    import requests
    r = requests.request(method, STRIPE + path, auth=(_key(), ""), timeout=30, headers={"Stripe-Version": STRIPE_VERSION},
                         **({"params": fields} if method == "GET" else {"data": fields}))
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code != 200:
        e = j.get("error") or {}
        raise RuntimeError(f"Stripe HTTP {r.status_code}: {e.get('code') or e.get('type') or ''} {e.get('message') or ''}"[:300])
    return j


# ---------------------------------------------------------------- stretches of a stream: [[from, to], ...] in seconds
def merged(spans):
    out = []
    for a, b in sorted([a, b] for a, b in spans if b > a):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def missing(a, b, spans):
    """What of [a, b] isn't in spans."""
    out = []
    for s, e in merged(spans):
        if s > a and min(s, b) > a:
            out.append([a, min(s, b)])
        a = max(a, e)
    if b > a:
        out.append([a, b])
    return out


def length(spans):
    return sum(b - a for a, b in spans)


# ---------------------------------------------------------------- who bought what
class Ledger:
    """codes: {code: {"test", "at", "used" (seconds), "packs": [{"session", "paid", "void", "checked"}], "streams": {id: spans}}}
    Buying again with a code adds a pack to it."""
    def __init__(self):
        self.lock = threading.RLock()
        self.file = private_dir() / "credits.json"
        self.codes = _read(self.file, {})

    def save(self):
        with self.lock:
            _write(self.file, self.codes)

    @staticmethod
    def good(c):
        return sum(1 for p in c["packs"] if p["paid"] and not p["void"])

    def left(self, code):
        c = self.codes[code]
        return max(0, int(self.good(c) * HOURS * 3600 - c["used"]))

    def buy(self, vid, test, code=None):
        code = code or "-".join("".join(secrets.choice(ALPHABET) for _ in range(4)) for _ in range(4))
        back = f"{SITE}/{vid}/?" + ("paytest=1&" if test else "")    # (without that last /, worker.js drops what's after the ?)
        s = stripe("POST", "/checkout/sessions", {
            "mode": "payment", "success_url": back + "paid={CHECKOUT_SESSION_ID}", "cancel_url": back.rstrip("?&"),
            "line_items[0][quantity]": 1, "line_items[0][price_data][currency]": "usd",
            "line_items[0][price_data][unit_amount]": PRICE_CENTS,
            "line_items[0][price_data][product_data][name]": f"{HOURS} hours of YouSNR Catch me up",
            "line_items[0][price_data][product_data][description]":
                "Read what’s been said so far in YouTube streams that are still live. Hours don’t expire.",
            "payment_intent_data[description]": f"YouSNR: {HOURS} hours of Catch me up. Your code: {code}",
            "metadata[code]": code, "metadata[video]": vid,
            "custom_text[submit][message]": "One payment, not a subscription. You get a code that holds your hours."})
        with self.lock:
            c = self.codes.setdefault(code, {"test": test, "at": int(time.time()), "used": 0, "packs": [], "streams": {}})
            c["packs"].append({"session": s["id"], "paid": False, "void": False, "checked": 0, "at": int(time.time())})
            self.save()
        return s["url"]

    def check(self, code, within=3600):
        """Ask Stripe which of this code's packs were paid for, and not refunded since. An answer is good for an hour,
        and for a pack that wasn't paid, a few seconds."""
        for p in list(self.codes[code]["packs"]):
            if time.time() - p["checked"] < (within if p["paid"] else 3):
                continue
            try:
                s = stripe("GET", f"/checkout/sessions/{p['session']}", {"expand[]": "payment_intent.latest_charge"})
            except Exception:
                if self.good(self.codes[code]):      # Stripe is out of reach: believe what it said last time
                    continue
                raise
            ch = (s.get("payment_intent") or {}).get("latest_charge") or {}
            with self.lock:
                p["paid"] = p["paid"] or s.get("payment_status") == "paid"
                p["void"] = bool(ch.get("refunded") or ch.get("disputed"))
                p["checked"] = int(time.time())
                p["over"] = s.get("status") == "expired"
                self.save()

    def tidy(self):
        """Forget checkouts nobody finished, once Stripe says so. (Someone can pay and never come back to the page:
        their code is on the receipt and has to work.)"""
        for code, c in list(self.codes.items()):
            if all(p["paid"] or time.time() - p["at"] < 2 * 86400 for p in c["packs"]) or c["test"] != (mode() == "test"):
                continue
            try:
                self.check(code)
            except Exception:
                continue
            with self.lock:
                c["packs"] = [p for p in c["packs"] if p["paid"] or not p.get("over")]
                if not c["packs"]:
                    self.codes.pop(code, None)
                self.save()

    def find(self, code):
        code = (code or "").strip().upper()
        if not CODE.fullmatch(code) or code not in self.codes or self.codes[code]["test"] != (mode() == "test"):
            raise Refused("no_such_code", 404)
        return code

    def claim(self, session):
        """Back from Stripe: the code this checkout paid for."""
        code = next((k for k, c in self.codes.items() if any(p["session"] == session for p in c["packs"])), None)
        if not code:
            raise Refused("no_such_code", 404)
        code = self.find(code)
        self.check(code)
        if not any(p["paid"] for p in self.codes[code]["packs"] if p["session"] == session):
            raise Refused("not_paid", 402)
        return code

    def take(self, code, vid, spans, most):
        """Count these spans of a stream as this buyer's, and take the hours for the part that's new to them."""
        with self.lock:
            c = self.codes[code]
            have = c["streams"].get(vid) or []
            new = sum(length(missing(a, b, have)) for a, b in spans)
            c["streams"][vid] = merged(have + spans)
            c["used"] = round(c["used"] + min(new, most), 1)
            self.save()
            return min(new, most)

    def give(self, code, vid, spans):
        """These are free: this buyer has them now, for nothing."""
        with self.lock:
            s = self.codes[code]["streams"]
            s[vid] = merged((s.get(vid) or []) + [list(x) for x in spans])
            self.save()

    def totals(self):
        with self.lock:
            real = [c for c in self.codes.values() if not c["test"]]
            return {"sold": sum(self.good(c) for c in real),
                    "refunded": sum(1 for c in real for p in c["packs"] if p["paid"] and p["void"]),
                    "hours_used": round(sum(c["used"] for c in real) / 3600, 1),
                    "hours_owed": round(sum(max(0, self.good(c) * HOURS * 3600 - c["used"]) for c in real) / 3600, 1),
                    "test_hours": round(sum(c["used"] for c in self.codes.values() if c["test"]) / 3600, 2)}


# ---------------------------------------------------------------- the sound so far
def _quiet():
    return {"creationflags": 0x08000000} if os.name == "nt" else {}


def playlist(vid, net, get):
    """A live stream's own playlist, its newest 15 minutes to an hour: [(seconds into the stream, seconds long,
    address)], newest last. The times count the pieces since the stream began: YouTube's player's clock. (A stream that
    stopped for a while has less of that than the wall clock says.)"""
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, **net}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False, process=False)
    fs = [f for f in info.get("formats") or [] if "m3u8" in (f.get("protocol") or "") and f.get("acodec") != "none"]
    if not fs:
        raise RuntimeError("no sound: no playlist")
    order = lambda f: f.get("abr") or f.get("tbr") or int(re.sub(r"\D", "", str(f.get("format_id"))) or 0)
    alone = [f for f in fs if f.get("vcodec") == "none"]                       # sound only, the best; or the smallest picture
    text = get((max(alone, key=order) if alone else min(fs, key=order))["url"]).decode("utf-8", "replace")
    first = int((re.findall(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text) or [0])[0])
    got = re.findall(r"#EXTINF:([\d.]+)[^\n]*\n(?:#[^\n]*\n)*([^#\s]\S*)", text)
    if not got:
        raise RuntimeError("no sound: an empty playlist")
    each = sum(float(x) for x, _ in got) / len(got)
    return [((first + n) * each, float(x), u) for n, (x, u) in enumerate(got)]


def all_pieces(vid, net):
    """The address that has every piece of the stream: piece n is this + &sq=n, numbered like the playlist's. It's where
    yt-dlp's --live-from-start gets them, one after the other from the first."""
    import yt_dlp
    with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True, "live_from_start": True, **net}) as y:
        info = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False, process=False)
    fs = [f for f in info.get("formats") or [] if f.get("is_from_start") and f.get("url") and f.get("ext") == "m4a" and f.get("vcodec") == "none"]
    if not fs:
        raise RuntimeError("no sound: nothing to get from the start")
    return max(fs, key=lambda f: f.get("abr") or f.get("tbr") or 0)["url"]


def numbered(url, each, a, b):
    """The pieces with seconds a to b of the stream, and a little either side, like playlist() gives them."""
    return [(n * each, each, f"{url}&sq={n}") for n in range(max(0, int((a - 4) // each)), int((b + 4) // each) + 1)]


def fetch(pieces, get, to, say=lambda share: None):
    """These pieces as one file. Two at a time and at most about 25 a second: at eight at a time, YouTube cut most streams
    off after about a thousand. One that isn't there is skipped, if nearly all of them are."""
    done, lost, t0 = [0], [], time.time()

    def one(p):
        b = b""
        for again in (2, 5, 0):
            try:
                b = get(p[2])
                break
            except Exception as e:
                gone = getattr(getattr(e, "response", None), "status_code", None) == 404
                if not again and not gone or len(lost) > max(5, len(pieces) / 100):
                    raise
                time.sleep(again)
        else:
            lost.append(p)
        done[0] += 1
        say(done[0] / len(pieces))
        time.sleep(max(0, t0 + done[0] / 25 - time.time()))
        return b
    raw = Path(to) / "raw"
    with ThreadPoolExecutor(2) as pool, open(raw, "wb") as out:
        for b in pool.map(one, pieces):
            out.write(b)
    if len(lost) > max(5, len(pieces) / 100):
        raise RuntimeError(f"no sound: {len(lost)} of {len(pieces)} pieces aren't there")
    return raw


def cut(src, dst, start=None, seconds=None):
    """A stretch of the sound, or all of it in one clean file (YouTube's own is thousands of little ones end to end).
    Copied, not converted: that would take minutes for a long stream."""
    a = [correct.ffmpeg(), "-y", "-hide_banner", "-loglevel", "error"]
    if start is not None:
        a += ["-ss", str(start), "-t", str(seconds)]
    for how in (["copy"], ["aac", "-b:a", "96k"]):
        p = subprocess.run(a + ["-i", str(src), "-vn", "-c:a", *how, str(dst)], capture_output=True, text=True, timeout=1800, **_quiet())
        if p.returncode == 0 and dst.exists() and dst.stat().st_size > 500:
            break
    else:
        raise RuntimeError(f"couldn't cut the sound: {p.stderr[-200:]}")
    return dst


def seconds_in(path):
    p = subprocess.run([correct.ffmpeg(), "-hide_banner", "-i", str(path)], capture_output=True, text=True, timeout=60, **_quiet())
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", p.stderr)
    if not m:
        raise RuntimeError("the sound that came back can't be read")
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])


# ---------------------------------------------------------------- the words
def hear(path):
    """[(seconds, word)] from AssemblyAI."""
    for n, models in enumerate(speakers.MODELS):
        try:
            r = correct.assemblyai(path, {"speech_models": models, "language_detection": True, "filter_profanity": False})
        except RuntimeError as e:
            if re.search(r"no spoken audio|language_detection", str(e), re.I):
                return []                                       # a stretch where nobody talks
            if n + 1 == len(speakers.MODELS) or not re.search(r"AssemblyAI HTTP 4(00|22)", str(e)) or correct.OUT_OF_CREDITS.search(str(e)):
                correct._note_result("assemblyai", e)
                raise
            continue
        correct._note_result("assemblyai")
        return [(w["start"] / 1000, w["text"]) for w in r.get("words") or [] if (w.get("text") or "").strip()]


def lines(words, off=0.0, breaks=()):
    """[[seconds, text], ...]: a new line at the end of a sentence, a pause, or 20 seconds, and never across breaks."""
    out, cur, t0, last = [], [], 0.0, 0.0
    for t, w in words:
        if cur and (t - last > 2.5 or any(last < b <= t for b in breaks) or t - t0 > 20 or (t - t0 > 7 and re.search(r"[.?!…]['\"”’)]?$", cur[-1]))):
            out.append([int(off + t0), " ".join(cur)])
            cur = []
        if not cur:
            t0 = t
        cur.append(w)
        last = t
    if cur:
        out.append([int(off + t0), " ".join(cur)])
    return out


# ---------------------------------------------------------------- putting it together
BUSY = ("waiting", "sound", "words")


class Ask:
    """Someone wants the newest part of a stream. who: their code, or None for the free minutes. back: how many seconds,
    or None for everything. most: the seconds of their hours this may still take."""
    def __init__(self, who, back, most=0):
        self.who, self.back, self.most = who, back, most
        self.span, self.state, self.share, self.why = None, "waiting", 0, ""


class CatchUp:
    """A stream being read has one worker (_work) and one transcript. People's asks are put together, and whatever of
    that isn't there or on its way is fetched and written out in parts, newest first."""

    def __init__(self, net=lambda: {}, log=print, balance=lambda: None, get=None):
        """net(): yt-dlp's network options. get(url): bytes, over the same network. balance(): dollars left with
        AssemblyAI, or None if it isn't known."""
        self.net, self.log, self.balance, self.get = net, log, balance, get
        self.ledger = Ledger()
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)
        self.streams = {}                          # {id: {"asks", "flying", "live", "running", "holes", "fails", "n", "older"}}
        self.kept = {}                             # transcripts read lately
        self.near, self.far = threading.Semaphore(1), threading.Semaphore(1)      # one of each at a time: YouTube minds the pace
        self.tries, self.trouble = {}, None
        for f in (private_dir() / "live").glob("*.json"):
            try:
                if time.time() - f.stat().st_mtime > KEEP_DAYS * 86400:
                    f.unlink()
            except OSError:
                pass

    # ---- is it for sale, and are there free minutes
    def open_for(self, test):
        """Can this visitor buy and use hours? (test: they came with ?paytest=1)"""
        m = mode()
        return m == "on" or m == "test" and test

    def selling(self):
        b = self.balance()
        return "assemblyai" in correct.available() and (b is None or b > LOW_BALANCE)

    def free_left(self):
        """Is there money for more free minutes? Never what's needed for the hours people already bought."""
        if os.environ.get("YOUSNR_CATCHUP", "").strip().lower() in ("off", "0", "no") or "assemblyai" not in correct.available():
            return False
        b = self.balance()
        return free_spent() < free_budget() and (b is None or b > LOW_BALANCE + self.ledger.totals()["hours_owed"] * COST)

    def _limit(self, what, ip, most=TRIES_PER_HOUR):
        now = time.time()
        with self.lock:
            hits = self.tries[what, ip] = [t for t in self.tries.get((what, ip), []) if now - t < 3600]
            if len(hits) >= most:
                raise Refused("slow_down", 429)
            hits.append(now)

    # ---- requests
    def credits(self, body, ip, is_live):
        do, test = body.get("do"), bool(body.get("test"))
        if not self.open_for(test):
            raise Refused("closed", 403)
        if do == "buy":
            if not self.selling():
                raise Refused("closed", 503)
            vid = str(body.get("video") or "")
            if not is_live(vid):
                raise Refused("not_live", 409)
            self._limit("buy", ip)
            threading.Thread(target=self.ledger.tidy, daemon=True).start()
            return {"url": self.ledger.buy(vid, mode() == "test", self._code(body, ip) if body.get("code") else None)}
        if do == "claim":
            self._limit("claim", ip)
            code = self.ledger.claim(str(body.get("session") or ""))
            return {"code": code, "left": self.ledger.left(code)}
        if do == "left":
            code = self._code(body, ip)
            return {"code": code, "left": self.ledger.left(code)}
        raise Refused("what")

    def _code(self, body, ip):
        try:
            code = self.ledger.find(str(body.get("code") or ""))
        except Refused:
            self._limit("code", ip)
            raise
        self.ledger.check(code)
        if not any(p["paid"] for p in self.ledger.codes[code]["packs"]):
            raise Refused("not_paid", 402)
        return code

    def stream(self, vid, body, ip, live):
        """live: {"started", "title", "category"} if it's live now, else None. body: "free" makes the free minutes if
        they aren't there or are old; "code" and "start" (with "back") use hours. Answers with where things stand, and
        with the words this visitor can read unless "have" says they're already on their page."""
        code = None
        if body.get("code") or body.get("start"):
            if not self.open_for(bool(body.get("test"))):
                raise Refused("closed", 403)
            code = self._code(body, ip)
        if body.get("start"):
            self._start(code, vid, body.get("back"), live)
        paused = self._free(vid, ip, live) if body.get("free") else ""
        with self.lock:
            st, asks = self._stored(vid), (self.streams.get(vid) or {}).get("asks") or []
            free = st.get("free")
            mine = merged((self.ledger.codes[code]["streams"].get(vid) or []) if code else [])
            spans = merged(mine + ([free] if free else []))
            r = {"spans": spans, "sig": f"{length(spans):.0f}:{len(spans)}:{free[1] if free else 0}", "zero": st.get("zero")}
            f = next((a for a in reversed(asks) if a.who is None), None)
            r["free"] = {"span": free, "age": int(time.time() - st["free_at"]) if free else None, "paused": paused,
                         "state": f.state if f else None, "share": f.share if f else 0}
            if live:
                now = self._now(live, vid)
                r.update(now=int(now), new=int(length(missing(0, now, spans))))
            if code:
                a = next((a for a in reversed(asks) if a.who == code), None)
                r.update(left=self.ledger.left(code), mine=mine, state=a.state if a else None, share=a.share if a else 0)
                if a and a.state == "failed":
                    r["why"] = a.why
            if spans and body.get("have") != r["sig"]:
                r["lines"] = [x for x in st["lines"] if any(a - 1 <= x[0] < b for a, b in spans)]
        return r

    def _now(self, live, vid):
        """How much of this stream there is, in seconds, on the player's clock."""
        return max(0, time.time() - live["started"] - self._stored(vid).get("lag", 0)) if live.get("started") else 0

    def _free(self, vid, ip, live):
        """Make the newest minutes, unless they're there or on their way. Why not, if not."""
        if not live or (live.get("category") or "").lower() == "music":
            return "no"
        with self.lock:
            st = self._stored(vid)
            if st.get("free") and time.time() - st["free_at"] < FREE_EVERY:
                return ""
            if any(a.who is None and a.state in BUSY for a in (self.streams.get(vid) or {}).get("asks") or []):
                return ""
            if not self.free_left():
                return "budget"
            try:
                self._limit("free", ip, FREE_PER_HOUR)
            except Refused:
                return "slow_down"
            self._add(vid, Ask(None, FREE), live)
        return ""

    def _start(self, code, vid, back, live):
        if not live:
            raise Refused("not_live", 409)
        now = self._now(live, vid)
        back = min(now, float(back)) if back else None                          # None: everything
        if not now or now > LONGEST and (not back or back > LONGEST):
            raise Refused("too_long", 409)
        if (live.get("category") or "").lower() == "music":
            raise Refused("music", 409)
        if not self.selling():
            raise Refused("closed", 503)
        with self.lock:
            st, c = self._stored(vid), self.ledger.codes[code]
            free = [st["free"]] if st.get("free") else []
            most = length(missing(now - back if back else 0, now, (c["streams"].get(vid) or []) + free))
            mine = [(v, a) for v, s in self.streams.items() for a in s["asks"] if a.who == code and a.state in BUSY]
            same = next((a for v, a in mine if v == vid), None)
            if same and (same.back is None or back and back <= same.back):
                return                                          # that's already on its way
            if most < SHORTEST:
                raise Refused("nothing_new", 409)
            left = self.ledger.left(code) - sum(a.most for _, a in mine if a is not same)
            if most > left:
                raise Refused("not_enough", 402, left=max(0, int(left)), need=int(most))
            if c["test"] and self.ledger.totals()["test_hours"] + most / 3600 > TEST_HOURS:
                raise Refused("test_used_up", 403)
            self.ledger.give(code, vid, free)
            if same:                                            # they want more of it after all
                same.back, same.most, same.span = back, most, None
                self.changed.notify_all()
            else:
                self._add(vid, Ask(code, back, most), live)

    def _add(self, vid, ask, live):
        s = self.streams.setdefault(vid, {"asks": [], "flying": {}, "running": False, "holes": [], "fails": 0, "n": 0, "older": None})
        s["live"] = live
        s["asks"] = [a for a in s["asks"] if a.state in BUSY or a.who != ask.who][-50:] + [ask]
        if not s["running"]:
            s.update(running=True, holes=[], fails=0, older=None)
            threading.Thread(target=self._work, args=(vid, s), daemon=True).start()
        self.changed.notify_all()

    # ---- the transcript
    def _stored(self, vid):
        with self.lock:
            if vid not in self.kept:
                if len(self.kept) > 40:
                    self.kept.clear()
                self.kept[vid] = _read(private_dir() / "live" / f"{vid}.json", {"title": "", "spans": [], "lines": []})
            return self.kept[vid]

    def _keep(self, vid):
        _write(private_dir() / "live" / f"{vid}.json", self.kept[vid])

    def _store(self, vid, span, said):
        with self.changed:
            st, (a, b) = self._stored(vid), span
            st["lines"] = sorted([list(x) for x in st["lines"] if not a <= x[0] < b] + [list(x) for x in said])
            st["spans"] = merged(st["spans"] + [list(span)])
            self._settle(vid)
            self._keep(vid)
            self.changed.notify_all()

    def _settle(self, vid):
        """Give everyone what's there of what they asked for, and work out how far along the rest is."""
        s, st = self.streams[vid], self._stored(vid)
        for a in s["asks"]:
            if a.state not in BUSY or not a.span:
                continue
            need = missing(*a.span, st["spans"] + s["holes"])
            if a.who:
                got = [[max(x, a.span[0]), min(y, a.span[1])] for x, y in st["spans"] if min(y, a.span[1]) > max(x, a.span[0])]
                own = self.ledger.codes[a.who]["streams"].get(vid) or []
                if sum(length(missing(x, y, own)) for x, y in got) > .5:
                    a.most = max(0, a.most - self.ledger.take(a.who, vid, got, a.most))
            fly = list(s["flying"].values())
            coming = sum(f["share"] * length([[max(x, p), min(y, q)] for x, y in need for p, q in f["spans"] if min(y, q) > max(x, p)])
                         for f in fly)
            a.share = min(.99, max(0, 1 - (length(need) - .9 * coming) / max(1, a.span[1] - a.span[0])))
            a.state = "words" if any(f["state"] == "words" for f in fly) else "sound"
            if length(need) < 3:
                a.state, a.share = "done", 1
                if a.who is None:
                    st["free"], st["free_at"] = list(a.span), time.time()

    # ---- the work
    def _work(self, vid, s):
        near = []
        try:
            while True:
                with self.changed:
                    self._settle(vid)
                    asks = [a for a in s["asks"] if a.state in BUSY]
                    if not asks and not s["flying"]:
                        s["running"] = False
                        if s["asks"] and self._stored(vid)["spans"]:
                            self._keep(vid)
                        return
                    new = [a for a in asks if a.span is None]
                if new:
                    try:
                        near = playlist(vid, self.net(), self.get)
                        with self.lock:
                            self._aim(vid, s, new, near[-1][0] + near[-1][1])
                    except Exception as e:
                        self._fail(vid, s, e, asks=new)
                    continue
                with self.changed:
                    have = self._stored(vid)["spans"] + s["holes"] + [x for f in s["flying"].values() for x in f["spans"]]
                    todo = [m for a, b in merged([a.span for a in asks]) for m in missing(a, b, have) if m[1] - m[0] >= 1]
                    if not todo or len(s["flying"]) >= 4:
                        self.changed.wait(2)
                        continue
                a, b = todo[-1]                                 # the newest part first
                a = a if b - a <= PIECE + 120 else b - PIECE
                listed = b - near[0][0] >= 5
                if listed:
                    a, src = max(a, near[0][0]), near
                else:
                    try:
                        s["older"] = s["older"] or all_pieces(vid, self.net())
                    except Exception as e:
                        self._again(vid, s, e, [[a, b]])
                        continue
                    src = numbered(s["older"], (near[-1][0] - near[0][0]) / max(1, len(near) - 1) or near[0][1], a, b)
                with self.changed:
                    s["n"] += 1
                    s["flying"][s["n"]] = f = {"spans": [[a, b]], "share": 0, "state": "sound", "listed": listed}
                threading.Thread(target=self._fly, args=(vid, s, s["n"], f, src), daemon=True).start()
        except Exception as e:
            self._fail(vid, s, e)
            with self.changed:
                s["running"] = False

    def _aim(self, vid, s, asks, end):
        """Settle which part of the stream each of these asks means, now that it's known where the stream is."""
        st, live = self._stored(vid), s["live"]
        st["title"], st["zero"] = live.get("title") or st["title"], round(time.time() - end)
        if live.get("started"):
            st["lag"] = round(time.time() - live["started"] - end, 1)
        for a in asks:
            ends = [y for _, y in st["spans"]] + [o.span[1] for o in s["asks"] if o.span and o.state in BUSY]
            to = max([y for y in ends if 0 <= end - y < CLOSE], default=end)
            a.span = [max(0.0, to - a.back) if a.back else 0.0, to]

    def _again(self, vid, s, e, spans):
        """A part didn't come: wait a little before asking YouTube for it again, and after the third time give up."""
        with self.changed:
            s["fails"] += 1
            s["older"] = None                                   # its address may have run out
            n = s["fails"]
        if n < 3:
            self.log(f"    · {vid}: trying that part again ({e.__class__.__name__}: {str(e)[:200]})")
            self._note(vid, e, "tried again")
            time.sleep(WAIT * n * n)
        else:
            self._fail(vid, s, e, spans)

    def _note(self, vid, e, then):
        """The last thing that went wrong, for /api/live-check. It's public, so without addresses."""
        self.trouble = {"video": vid, "at": int(time.time()), "then": then, "why": public(e)}

    def _fail(self, vid, s, e, spans=None, asks=None):
        why = "no_sound" if str(e).startswith("no sound") else "failed"
        self.log(f"    ! Catch me up, {vid}: {e.__class__.__name__}: {str(e)[:300]}")
        self._note(vid, e, "gave up")
        with self.changed:
            s["fails"] = 0
            for a in asks or s["asks"]:
                if a.state in BUSY and (spans is None or a.span and any(min(y, a.span[1]) > max(x, a.span[0]) for x, y in spans)):
                    a.state, a.why = "failed", why
            self.changed.notify_all()

    def _fly(self, vid, s, n, f, src):
        """Fetch one part, which is in the pieces src, and write it out."""
        tmp, t0 = Path(tempfile.mkdtemp(prefix="catchup")), time.time()
        try:
            (a, b), = f["spans"]
            part = [p for p in src if p[0] + p[1] > a - 4 and p[0] < b + 4]
            with self.near if f["listed"] else self.far:
                raw, off = fetch(part, self.get, tmp, lambda share: f.update(share=.6 * share)), part[0][0]
            whole = cut(raw, tmp / "whole.m4a")
            raw.unlink(missing_ok=True)
            got = off + seconds_in(whole)
            if got < b - 30:
                raise RuntimeError(f"no sound: it stops at {got:.0f} s, short of {b:.0f}")
            f["state"] = "words"
            self._write_out(vid, s, f, whole, off, got)
            s["fails"], secs = 0, b - a
            self.log(f"    · {vid}: wrote out {secs / 60:.0f} min of a live stream in {time.time() - t0:.0f}s "
                     f"({'newest' if f['listed'] else 'older'})")
        except Exception as e:
            self._again(vid, s, e, f["spans"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            with self.changed:
                s["flying"].pop(n, None)
                self.changed.notify_all()

    def _write_out(self, vid, s, f, whole, off, got):
        listen = ThreadPoolExecutor(1)                          # where songs play, while the words are written
        heard = listen.submit(songs.listen, whole)
        listen.shutdown(wait=False)
        parts = [p for a, b in f["spans"] if a < got for p in pieces(a, min(b, got))][::-1]
        done = [0]

        def one(p):
            a, b = p
            x = max(0.0, a - off - 2)                           # a little either side, so no word is cut in half
            said = hear(cut(whole, whole.parent / f"p{int(a)}.m4a", x, b - off + 2 - x))
            with self.lock:
                free = not any(k.who and k.state in BUSY and k.span and min(b, k.span[1]) > max(a, k.span[0]) for k in s["asks"])
            spend(b - a, free)
            self._store(vid, [a, b], self._lines([(off + x + t, w) for t, w in said if a <= off + x + t < b], a, b, off, heard))
            done[0] += 1
            f["share"] = .6 + .4 * done[0] / len(parts)
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(one, parts))
        with self.changed:                                      # the stream is shorter than it should be: that's all there is
            s["holes"] += [[max(a, got), b] for a, b in f["spans"] if b > got]

    def _lines(self, words, a, b, off, heard):
        """The words of one part as lines, with a mark where a song played instead of its lyrics."""
        try:
            h = heard.result(600)
            tunes = [[max(a, off + x), min(b, off + y)] for x, y in songs.spans(h)]
            tunes = [t for t in tunes if t[1] - t[0] >= 5]
            kept, cut_ = songs.without([(t - off, w) for t, w in words], [[x - off, y - off] for x, y in tunes], h)
        except Exception as e:                                  # the words are what was asked for: show them, lyrics and all
            self.log(f"    ! couldn't listen for songs: {e.__class__.__name__}: {str(e)[:200]}")
            return lines(words)
        marks = [[int(x), songs.label(x, y, n > 2)] for (x, y), n in zip(tunes, cut_) if n is not None and (n > 2 or y - x >= 60)]
        return lines([(t + off, w) for t, w in kept], breaks=[x for (x, _), n in zip(tunes, cut_) if n is not None]) + marks


def pieces(a, b):
    """[a, b] in hours, without a last one of under 2 minutes (the one before it is that much longer)."""
    n = max(1, int((b - a) // PIECE + ((b - a) % PIECE > 120)))
    return [(a + i * PIECE, b if i == n - 1 else a + (i + 1) * PIECE) for i in range(n)]


def public(e):
    return re.sub(r"https?://\S+", "(address)", f"{e.__class__.__name__}: {e}")[:400]


def _sound(path, sr=8000):
    import numpy as np
    return np.frombuffer(subprocess.run([correct.ffmpeg(), "-loglevel", "error", "-i", str(path), "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
                                        capture_output=True, timeout=300, **_quiet()).stdout, dtype=np.float32)


def _later(x, y, sr=8000):
    """How many seconds later the same sound is in x than in y."""
    import numpy as np
    n = 1 << (len(x) + len(y)).bit_length()
    k = int(np.fft.irfft(np.fft.rfft(x, n) * np.conj(np.fft.rfft(y, n)), n).argmax())
    return (k - n if k > n // 2 else k) / sr


def check_sound(vid, net, get, say=lambda r: None):
    """Can this computer still get a live stream's sound, new and old? Nothing is transcribed, so it costs nothing."""
    tmp, r, near, url = Path(tempfile.mkdtemp(prefix="catchup")), {"video": vid, "done": False}, [], []

    def told(name, f):
        t0 = time.time()
        try:
            r[name] = f()
        except Exception as e:
            r[name] = {"error": public(e)}
        r[name]["took"] = round(time.time() - t0, 1)
        say(dict(r))

    def sound(part):
        t0 = time.time()
        raw = fetch(part, get, tmp)
        t, path = time.time() - t0, cut(raw, tmp / "sound.m4a")
        h = songs.listen(path)
        return {"from": round(part[0][0]), "pieces": len(part), "fetched in": round(t, 1), "seconds": round(seconds_in(path)),
                "songs": songs.spans(h)[:40], "talking": round(sum(x[0] > .3 for x in h) / max(1, len(h)), 2)}

    def listed():
        near[:] = playlist(vid, net, get)
        return {"from": round(near[0][0]), "to": round(near[-1][0] + near[-1][1]), "each": round(near[-1][1], 2)}

    def old(a, b):
        url[:] = url or [all_pieces(vid, net)]
        return numbered(url[0], (near[-1][0] - near[0][0]) / (len(near) - 1), a, b)

    def clocks():                                                # the same minute both ways: is it the same minute?
        a = near[0][0] + 10
        one, two = [p for p in near if a <= p[0] < a + 60], old(a, a + 60)
        x = _sound(cut(fetch(one, get, tmp), tmp / "one.m4a"))
        y = _sound(cut(fetch(two, get, tmp), tmp / "two.m4a"))
        return {"apart": round(one[0][0] - two[0][0] + _later(x, y), 2)}
    try:
        told("playlist", listed)
        told("last 5 minutes", lambda: sound([p for p in near if p[0] >= near[-1][0] - FREE]))
        told("same clock", clocks)
        mid = max(near[0][0] / 2 if near else 0, near[0][0] - LONGEST + PIECE if near else 0)
        told("older half hour", lambda: sound(old(max(0, mid - PIECE), mid)))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    r["done"] = True
    say(r)
    return r


def try_out(vid, net, get, minutes=10):
    """Write out a live stream's last minutes, without a buyer: does this still work?"""
    tmp, t0 = Path(tempfile.mkdtemp(prefix="catchup")), time.time()
    try:
        got = playlist(vid, net, get)
        got = [p for p in got if p[0] >= got[-1][0] - minutes * 60]
        print(f"Getting the last {len(got) * got[0][1] / 60:.0f} minutes...")
        whole, off = cut(fetch(got, get, tmp), tmp / "whole.m4a"), got[0][0]
        secs, t1 = seconds_in(whole), time.time()
        print(f"  {secs / 60:.1f} minutes of sound in {t1 - t0:.0f}s")
        said, h = hear(whole), songs.listen(whole)
        spend(secs, True)
        kept, n = songs.without(said, songs.spans(h), h)
        print(f"  written out in {time.time() - t1:.0f}s, for ${secs / 3600 * COST:.3f}; {len(said) - len(kept)} words of songs left out\n")
        for t, x in lines(kept, off):
            print(f"  {t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}  {x}")
        print("\nIt works." if kept else "\nThe sound came through, but nobody was talking.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- what it costs
_spend_lock = threading.Lock()


def spend(seconds, free=False):
    with _spend_lock:
        f, month = private_dir() / "spent.json", time.strftime("%Y-%m")
        u = {"dollars": 0.0, "seconds": 0.0, **_read(f, {})}
        if u.get("month") != month:
            u.update(month=month, free=0.0)
        cost = seconds / 3600 * COST
        u.update(dollars=round(u["dollars"] + cost, 5), seconds=round(u["seconds"] + seconds, 1), free=round(u.get("free", 0) + (cost if free else 0), 5))
        _write(f, u)


def free_budget():
    try:
        return float(os.environ.get("YOUSNR_FREE_BUDGET") or 5)
    except ValueError:
        return 5.0


def free_spent():
    """Dollars of free minutes this month."""
    u = _read(private_dir() / "spent.json", {})
    return float(u.get("free", 0)) if u.get("month") == time.strftime("%Y-%m") else 0.0


def lifetime():
    """Dollars of AssemblyAI this has used, ever (for its balance in the header)."""
    try:
        return float(_read(private_dir() / "spent.json", {"dollars": 0.0})["dollars"])
    except Exception:
        return 0.0
