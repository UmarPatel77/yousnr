"""Catch me up: read what's been said so far in a stream that's still live, for people who bought hours.

What's sold: $5 for 10 hours of stream, through Stripe Checkout. There are no accounts: a payment makes a code
(XXXX-XXXX-XXXX-XXXX) that holds the hours. The browser remembers it and Stripe prints it on the receipt.

    STRIPE_SECRET_KEY in ~/.config/yousnr.env
        none          not for sale: the page only asks who'd want it
        sk_test_...   only with ?paytest=1 in the address, with Stripe's test cards, TEST_HOURS in all
        sk_live_...   for sale

Who bought what, and the transcripts they paid for, are kept in private_dir(), outside the project (it's a public
repository). Hours are only taken once the words are there, never more than the page said, and never twice for the
same part of a stream.

The sound comes through yt-dlp, from the start of the stream (about 3 minutes for every hour); AssemblyAI writes
it out. Nothing is published: the free page is still made from YouTube's captions once the stream is over."""
import json
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import correct
import songs
import speakers

PRICE_CENTS, HOURS = 500, 10                 # one pack, in US dollars
LONGEST = 12 * 3600                          # YouTube lets you go back about this far
SHORTEST = 60                                # less new stream than this isn't worth a run
PIECE = 3600                                 # an hour goes to AssemblyAI at a time, so a long stream doesn't take long
COST = 0.21                                  # dollars per hour of sound (speakers.PRICE_PARTS, without telling voices apart)
LOW_BALANCE = 3.0                            # stop selling when less than this is left with AssemblyAI
TEST_HOURS = 4                               # everything test payments can use up, ever: they're free, AssemblyAI isn't
TRIES_PER_HOUR = 20                          # wrong codes, and checkouts started, per visitor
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


YTDLP = [sys.executable, "-m", "yt_dlp"]
SLOWEST = 3600                               # seconds a download may take (it's usually about 3 minutes per hour of stream)
BYTES = 16000                                # a second of YouTube's m4a sound, about


def download(vid, net, to, say=lambda size: None):
    """The stream's sound from its start to about now, into the folder `to`. yt-dlp would go on recording for as long as
    the stream does, so it's stopped once the sound only comes as fast as it's being said. Anything else is an error: with
    a hole at the end, "the last hour" would be the wrong hour. Two pieces at a time: at eight, YouTube cut most streams
    off after about a thousand."""
    args = YTDLP + ["--no-warnings", "--newline", "--live-from-start", "-N", "2", "-f", "ba[ext=m4a]",
                    "--no-part", "--fixup", "never", "-o", str(Path(to) / "a.%(ext)s")]
    if net.get("proxy"):
        args += ["--proxy", net["proxy"]]
    if net.get("source_address"):
        args += ["--source-address", net["source_address"]]
    log, why = Path(to) / "log.txt", "yt-dlp stopped"
    with open(log, "w", encoding="utf-8", errors="replace") as out:
        p = subprocess.Popen(args + [f"https://www.youtube.com/watch?v={vid}"], stdout=out, stderr=subprocess.STDOUT, **_quiet())
        try:
            seen, t0 = [], time.time()
            while p.poll() is None:
                time.sleep(2)
                now, size = time.time(), _got(to)
                seen.append((now, size))
                say(size)
                def came(frm, to=0):                # seconds of sound per second between then and then; None: too early to say
                    a, b = ([x for t, x in seen if t <= now - w] for w in (frm, to))
                    return (b[-1] - a[-1]) / BYTES / (frm - to) if a and (a[-1] or not b[-1]) else None
                lately = [came(30, 20), came(20, 10), came(10)]
                if size > 50 * BYTES and None not in lately and all(.3 < x < 2 for x in lately):    # as fast as it's being said
                    why = ""
                    (Path(to) / "up-to-now").touch()
                    break
                idle = came(60)
                if idle is not None and idle < .05:
                    why = "nothing new for a minute"
                    break
                if now - t0 > SLOWEST:
                    why = "too slow"
                    break
            if p.poll() == 0 and why == "yt-dlp stopped":
                why = ""              # it got to what was newest when it began (or the stream is over): all there was to get
            if p.poll() is None:
                p.send_signal(signal.SIGINT if os.name != "nt" else signal.SIGTERM)
                try:
                    p.wait(15)
                except subprocess.TimeoutExpired:
                    pass
        finally:
            if p.poll() is None:
                p.kill()
                p.wait()
    f = Path(to) / "a.m4a"
    _join(f)
    text = log.read_text(encoding="utf-8", errors="replace")
    holes, n = len(re.findall(r"Skipping fragment", text, re.I)), int((re.findall(r"\(frag (\d+)", text) or [0])[-1])
    if not why and holes > max(5, n / 100):
        why = f"{holes} of {n} pieces are missing"
    if why or not f.exists() or f.stat().st_size < 10 * BYTES:
        said = [x for x in text.splitlines() if x.strip()]
        raise RuntimeError(f"no sound ({why or 'hardly any'}; {seen[-1][1] / BYTES / 60 if seen else 0:.0f} min of it in {time.time() - t0:.0f} s): " + " | ".join(
            ([x for x in said if "ERROR" in x and "Interrupted" not in x] or said)[-4:])[-600:])
    return f


def _join(f):
    """yt-dlp only puts a live stream's pieces together when the stream ends, and we stop before that."""
    parts = sorted((int(m[1]), x) for x in f.parent.glob(f.name + "-Frag*") if (m := re.search(r"-Frag(\d+)$", x.name)))
    if parts:
        with open(f, "ab") as out:
            for _, x in parts:
                out.write(x.read_bytes())
                x.unlink()


def _got(to):
    """Bytes of sound so far: the file, and the pieces waiting to be added to it."""
    n = 0
    for f in Path(to).glob("a.m4a*"):
        try:
            n += f.stat().st_size if f.suffix != ".ytdl" else 0
        except OSError:                              # just added to the file
            pass
    return n


def cut(src, dst, start=None, seconds=None):
    """A stretch of the sound, or all of it in one clean file (YouTube's own is thousands of little ones end to end).
    Copied, not converted: that would take minutes for a long stream."""
    a = [correct.ffmpeg(), "-y", "-hide_banner", "-loglevel", "error"]
    if start is not None:
        a += ["-ss", str(start), "-t", str(seconds)]
    subprocess.run(a + ["-i", str(src), "-vn", "-c:a", "copy", str(dst)], check=True, capture_output=True, timeout=900, **_quiet())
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
class CatchUp:
    def __init__(self, net=lambda: {}, log=print, balance=lambda: None):
        """net(): yt-dlp's network options. balance(): dollars left with AssemblyAI, or None if it isn't known."""
        self.net, self.log, self.balance = net, log, balance
        self.ledger = Ledger()
        self.lock = threading.RLock()
        self.jobs = {}                                          # {(code, video): {"state", "done", "most", ...}}
        self.turns = threading.Semaphore(1)                     # one stream at a time: YouTube minds the pace
        self.tries = {}
        for f in (private_dir() / "live").glob("*.json"):
            try:
                if time.time() - f.stat().st_mtime > KEEP_DAYS * 86400:
                    f.unlink()
            except OSError:
                pass

    # ---- is it for sale
    def open_for(self, test):
        """Can this visitor use it? (test: they came with ?paytest=1)"""
        m = mode()
        return m == "on" or m == "test" and test

    def selling(self):
        b = self.balance()
        return "assemblyai" in correct.available() and (b is None or b > LOW_BALANCE)

    def _limit(self, what, ip):
        now = time.time()
        with self.lock:
            hits = self.tries[what, ip] = [t for t in self.tries.get((what, ip), []) if now - t < 3600]
            if len(hits) >= TRIES_PER_HOUR:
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
        """live: {"started", "title", "category"} if it's live now, else None. Answers with where things stand, and the
        words this buyer has paid for."""
        if not self.open_for(bool(body.get("test"))):
            raise Refused("closed", 403)
        code = self._code(body, ip)
        if body.get("start"):
            self._start(code, vid, body.get("back"), live)
        job = self.jobs.get((code, vid)) or {}
        mine = self.ledger.codes[code]["streams"].get(vid) or []
        r = {"left": self.ledger.left(code), "state": job.get("state"), "share": job.get("share", 0), "spans": mine}
        if job.get("state") == "failed":
            r["why"] = job.get("why")
        if live:
            r["new"] = int(length(missing(0, self._now(live, vid), mine)))
        if mine and not body.get("brief"):
            r["lines"] = [x for x in self._stored(vid)["lines"] if any(a - 1 <= x[0] < b for a, b in mine)]
        return r

    def _now(self, live, vid):
        """How much of this stream there is, in seconds."""
        on = time.time() - live["started"] if live.get("started") else 0
        return max(0, on - (self._stored(vid).get("lag", 0) if on > 0 else 0))

    def _start(self, code, vid, back, live):
        if not live:
            raise Refused("not_live", 409)
        now = self._now(live, vid)
        if not now or now > LONGEST:
            raise Refused("too_long", 409)
        if (live.get("category") or "").lower() == "music":
            raise Refused("music", 409)
        if not self.selling():
            raise Refused("closed", 503)
        back = min(now, float(back)) if back else None          # None: everything
        with self.lock:
            if any(c == code and j["state"] in ("waiting", "sound", "words") for (c, _), j in self.jobs.items()):
                return                                          # one at a time per buyer
            c = self.ledger.codes[code]
            most = length(missing(now - back if back else 0, now, c["streams"].get(vid) or []))
            if most < SHORTEST:
                raise Refused("nothing_new", 409)
            if most > self.ledger.left(code):
                raise Refused("not_enough", 402, left=self.ledger.left(code), need=int(most))
            if c["test"] and self.ledger.totals()["test_hours"] + most / 3600 > TEST_HOURS:
                raise Refused("test_used_up", 403)
            job = self.jobs[code, vid] = {"state": "waiting", "share": 0, "most": most, "at": time.time()}
        threading.Thread(target=self._run, args=(job, code, vid, back, now, live.get("title") or ""), daemon=True).start()

    # ---- the work
    def _stored(self, vid):
        return _read(private_dir() / "live" / f"{vid}.json", {"title": "", "spans": [], "lines": []})

    def _run(self, job, code, vid, back, now, title):
        t0 = t1 = time.time()
        tmp = Path(tempfile.mkdtemp(prefix="catchup"))
        try:
            with self.turns:
                job["state"], now, t1 = "sound", now + time.time() - t0, time.time()
                sound = download(vid, self.net(), tmp, lambda size: job.update(share=min(.99, size / BYTES / now)))
                whole = cut(sound, tmp / "whole.m4a")
                sound.unlink(missing_ok=True)
                end, live_end = seconds_in(whole), (tmp / "up-to-now").exists()
                on = now + (time.time() - t1 if live_end else 0)          # how long the stream had been on where the sound ends
                if end < on * (.1 if live_end else .8):                   # (streams can stop for a while, so it can be short)
                    raise RuntimeError(f"no sound: only {end:.0f} s of {on:.0f} came back")
                want = [max(0.0, end - back) if back else 0.0, end]
                job.update(state="words", share=0)
                tunes = ThreadPoolExecutor(1)                             # where songs play, while the words are written
                playing = tunes.submit(lambda: songs.spans(songs.listen(whole)))
                tunes.shutdown(wait=False)
                with self.lock:
                    todo = missing(*want, self._stored(vid)["spans"])
                parts = [p for a, b in todo for p in pieces(a, b)]
                done = [0]

                def one(p):
                    f = cut(whole, tmp / f"p{int(p[0])}.m4a", p[0], p[1] - p[0])
                    out = [(p[0] + t, w) for t, w in hear(f)]
                    spend(p[1] - p[0])
                    done[0] += 1
                    job["share"] = done[0] / len(parts)
                    return out
                with ThreadPoolExecutor(4) as pool:
                    heard = [x for part in pool.map(one, parts) for x in part]
                said = self._lines(heard, todo, playing)
            with self.lock:
                st = self._stored(vid)
                st["lines"] = sorted({(t, x) for t, x in st["lines"]} | {(t, x) for t, x in said})
                st["lag"] = round(max(0.0, on - end), 1)        # streams run a bit behind, and some stop for a while
                st["spans"], st["title"] = merged(st["spans"] + todo), title or st["title"]
                _write(private_dir() / "live" / f"{vid}.json", st)
            took = self.ledger.take(code, vid, [want], job["most"])
            job.update(state="done", share=1)
            self.log(f"    · caught someone up on {vid}: {(want[1] - want[0]) / 60:.0f} min of stream "
                     f"({length(todo) / 60:.0f} written out, {took / 60:.0f} charged) in {time.time() - t0:.0f}s")
        except Exception as e:
            job.update(state="failed", why="no_sound" if str(e).startswith("no sound") else "failed")
            self.log(f"    ! couldn't catch someone up on {vid}, nothing charged: {e.__class__.__name__}: {str(e)[:250]}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


    def _lines(self, heard, todo, playing):
        """The words as lines, with a mark where a song played instead of its lyrics."""
        try:
            tunes = [[max(a, s), min(b, e)] for a, b in todo for s, e in playing.result(600) if min(b, e) - max(a, s) >= 5]
        except Exception as e:                       # the words are what was paid for: show them, lyrics and all
            self.log(f"    ! couldn't listen for songs: {e.__class__.__name__}: {str(e)[:200]}")
            tunes = []
        heard, cut = songs.without(heard, tunes)
        marks = [[int(a), songs.label(a, b, n > 2)] for (a, b), n in zip(tunes, cut) if n > 2 or b - a >= 60]
        return lines(heard, breaks=[a for a, _ in tunes]) + marks


def pieces(a, b):
    """[a, b] in hours, without a last one of under 2 minutes (the one before it is that much longer)."""
    n = max(1, int((b - a) // PIECE + ((b - a) % PIECE > 120)))
    return [(a + i * PIECE, b if i == n - 1 else a + (i + 1) * PIECE) for i in range(n)]


def playlist(vid, net, get, client=None):
    """A live stream's own playlist: [(seconds into the stream, seconds long, address)], newest last, and its facts."""
    import yt_dlp
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, **net}
    if client:
        opts["extractor_args"] = {"youtube": {"player_client": [client]}}
    with yt_dlp.YoutubeDL(opts) as y:
        info = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False, process=False)
    fs = [f for f in info.get("formats") or [] if "m3u8" in (f.get("protocol") or "") and f.get("acodec") != "none"]
    if not fs:
        raise RuntimeError("no sound: no playlist")
    alone = [f for f in fs if f.get("vcodec") == "none"]
    f = max(alone, key=lambda f: f.get("abr") or f.get("tbr") or 0) if alone else min(fs, key=lambda f: f.get("tbr") or f.get("height") or 9e9)
    text = get(f["url"]).decode("utf-8", "replace")
    first = int((re.findall(r"#EXT-X-MEDIA-SEQUENCE:(\d+)", text) or [0])[0])
    got = re.findall(r"#EXTINF:([\d.]+)[^\n]*\n(?:#[^\n]*\n)*([^#\s]\S*)", text)
    each = sum(float(s) for s, _ in got) / max(1, len(got))
    return [((first + n) * each, float(s), u) for n, (s, u) in enumerate(got)], {
        "format": f.get("format_id"), "first": first, "pieces": len(got), "each": round(each, 3),
        "at": (re.findall(r"#EXT-X-PROGRAM-DATE-TIME:(\S+)", text) or [""])[0], "formats": [x.get("format_id") for x in fs][:12]}


def check_sound(vid, net, on, say=lambda r: None, get=None):
    """Only the first half of try_out(), and what happened along the way. Costs nothing."""
    tmp, t0, r = Path(tempfile.mkdtemp(prefix="catchup")), time.time(), {"video": vid, "on": round(on or 0), "done": False}
    seen = []

    def saw(size):
        seen.append([round(time.time() - t0), size])
        say({**r, "seen": seen[-3:]})
    r["lists"] = {}
    for client in (None, "android_vr", "ios", "web_safari") if get else ():
        try:
            got, facts = playlist(vid, net, get, client)
            r["lists"][client or "default"] = {**facts, "from": round(got[0][0]), "to": round(got[-1][0] + got[-1][1]),
                                               "on": round((on or 0) + time.time() - t0)}
        except Exception as e:
            r["lists"][client or "default"] = f"{e.__class__.__name__}: {e}"[:160]
    try:
        sound = download(vid, net, tmp, saw)
        r.update(took=round(time.time() - t0), bytes=sound.stat().st_size, up_to_now=(tmp / "up-to-now").exists())
        t1 = time.time()
        whole = cut(sound, tmp / "whole.m4a")
        got = seconds_in(whole)
        r.update(seconds=round(got), joined_in=round(time.time() - t1, 1))
        for name, a in (("first", 0), ("middle", got / 2), ("last", max(0, got - 60))):      # is there really sound in it?
            p = subprocess.run([correct.ffmpeg(), "-hide_banner", "-ss", str(a), "-t", "60", "-i", str(whole), "-af", "volumedetect",
                                "-f", "null", "-"], capture_output=True, text=True, timeout=120, **_quiet())
            r[name] = (re.findall(r"time=([\d:.]+)", p.stderr)[-1:] or ["?"])[0] + " " + (re.findall(r"mean_volume: (\S+)", p.stderr) or ["?"])[0]
        t1 = time.time()
        heard = songs.listen(whole)
        r.update(songs=songs.spans(heard)[:60], songs_in=round(time.time() - t1, 1), opening=[       # talk, singing, music
            [round(n * songs.STEP)] + [songs._mid([h[k] for h in heard[n:n + 10]]) for k in range(3)] for n in range(0, min(240, len(heard)), 10)])
    except Exception as e:
        r["error"] = f"{e.__class__.__name__}: {e}"[:700]
    finally:
        try:
            r["log"] = (tmp / "log.txt").read_text(encoding="utf-8", errors="replace")[-700:]
            r["files"] = sorted([f.name, f.stat().st_size] for f in tmp.glob("*"))[:12]
        except OSError:
            pass
        shutil.rmtree(tmp, ignore_errors=True)
    r["seen"] = seen[:4] + seen[4::max(1, len(seen) // 10)][-12:]
    r["done"] = True
    say(r)
    return r


def try_out(vid, net, minutes=10):
    """Get a live stream's sound and write out its last minutes, without a buyer: does this still work?"""
    tmp, t0 = Path(tempfile.mkdtemp(prefix="catchup")), time.time()
    try:
        print("Getting the sound, from the start of the stream...")
        shown = [0.0]

        def say(size):
            if time.time() - shown[0] > 10:
                shown[0] = time.time()
                print(f"  {size / BYTES / 60:.0f} minutes of it so far" if size else "  (nothing yet)", flush=True)
        sound = download(vid, net, tmp, say)
        size, t1 = sound.stat().st_size, time.time()
        whole = cut(sound, tmp / "whole.m4a")
        got = seconds_in(whole)
        print(f"  {got / 60:.1f} minutes of sound ({size / 1e6:.0f} MB) in {t1 - t0:.0f}s, made into one file in {time.time() - t1:.0f}s")
        a, t2 = max(0.0, got - minutes * 60), time.time()
        out = lines(hear(cut(whole, tmp / "end.m4a", a, got - a)), a)
        spend(got - a)
        print(f"  the last {(got - a) / 60:.1f} minutes written out in {time.time() - t2:.0f}s, for ${(got - a) / 3600 * COST:.3f}\n")
        for t, x in out[:6] + ([[0, "..."]] if len(out) > 12 else []) + out[6:][-6:]:
            print(f"  {int(t) // 3600}:{int(t) // 60 % 60:02d}:{int(t) % 60:02d}  {x}" if t else "  " + x)
        print("\nIt works." if out else "\nThe sound came through, but nobody was talking in that part.")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ---------------------------------------------------------------- what it costs
_spend_lock = threading.Lock()


def spend(seconds):
    with _spend_lock:
        f = private_dir() / "spent.json"
        u = _read(f, {"dollars": 0.0, "seconds": 0.0})
        _write(f, {"dollars": round(u["dollars"] + seconds / 3600 * COST, 5), "seconds": round(u["seconds"] + seconds, 1)})


def lifetime():
    """Dollars of AssemblyAI this has used, ever (for its balance in the header)."""
    try:
        return float(_read(private_dir() / "spent.json", {"dollars": 0.0})["dollars"])
    except Exception:
        return 0.0
