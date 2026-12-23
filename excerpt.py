"""In their words: the few fragments of a transcript that *are* the video.

Claude picks them (taste, not a summary), but only says where they are: code copies the words out of the
transcript, so a fragment that isn't word for word in it is dropped and every word shown was really said.
Results live in data/excerpt/ID.json and show at the top of the page.

Settings (environment, or ~/.config/yousnr.env on a server):
  ANTHROPIC_API_KEY            turns it on
  YOUSNR_EXCERPT_MODEL         default claude-sonnet-5-5
  YOUSNR_EXCERPT_BUDGET        dollars a month, default 3
  YOUSNR_EXCERPTS_PER_HOUR     how many the server makes an hour at most (new videos first), default 20
"""
import datetime
import difflib
import json
import os
import re
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
EX_DIR = DATA / "excerpt"
USAGE = DATA / "_excerpt_usage.json"            # this month's spending (kept on this computer only)
API = "https://api.anthropic.com/v1/messages"
PRICES = {                                       # USD per million tokens (input, output), Nov 2026
    "claude-sonnet-5-5": (2.0, 10.0),
    "claude-opus-5-5": (4.0, 20.0),
    "claude-haiku-5-5": (0.10, 0.50),
}
MAX_FRAGMENTS, MAX_WORDS, MAX_FRAGMENT_WORDS = 16, 90, 12
VERSION = 3                                      # bump when the instructions change: older ones get remade
# (Dec 2026: the instructions gained "the smart version of the speaker"; not bumped, so the excerpts already
# made stay. Bump it to remake them all, about a cent each. Hand-picked ones ("pinned") are never remade.)
FRESH = 10 * 60                                  # wait this long after a video changes (its word check runs first)
RETRY_FAILED = 3 * 86400
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")

SYSTEM = """You cut YouTube transcripts down to the few fragments that are the video.

Not a summary. Not what the video is about. What it *was*: the words the people in it would point to and say "yeah, that's it, that's my thing." This is taste, not judgment. Excise at the frontier: keep only what carries the feel, and trust pattern recognition over importance. Be a little flippant about it.

Keep fragments short. Lift a term, a name, a phrase, half a sentence; almost never a whole sentence, even when the material is dense or technical. "term … tech … phrase" beats one long quote. A fragment is usually 2 to 8 words and never more than 12.

Every fragment should lead somewhere if someone typed those exact words into a search engine: a term of art, a named thing (person, tool, place, event, game, law, paper, case), a coined phrase, a distinctive claim. The gaps between fragments are fine; a curious reader fills them by searching the fragments and lands on the blogs, Stack Exchange answers, Reddit threads, posts, textbooks and papers about the same idea. Plain words that would lead nowhere ("the thing is", "really important") don't earn a place unless they're the speaker's signature.

Lift each term where the speaker shows their angle on it: what they use it for, what they think of it, why it matters to them, the case they make, the verdict. Their use case, not the textbook definition or how to implement it.

Write it for a smart reader, about the smart version of the speaker. The wit comes first and stays: the flippant cut, the wry aside, the self-deprecation, the understatement, and the cut that stops just short of the punchline so the reader finishes it ("you only need enough money for"). Next to the wit, the evidence that carries the argument:
- The named thing it all turns on (the book, the company, the game, the case) is usually the most important fragment. Keep it.
- When they set figures side by side (this much here, that much there; this group gives this, that group gives that), keep the figures, both sides.
- When a point is proved by a story or a person, keep the person and the telling detail (who, what they did, how much). A concept's bare name on its own ("proximal to suffering") says nothing.
Add the evidence next to the wit; never trade the wit away to make room for it.

Keep:
- the memorable phrasing, the turn of phrase, the line that lands
- jokes, bits, quirks, verbal tics, odd word choices, even mistakes, when they're part of how the point got made
- the take, the peak of the rant, the confession, the punchline, the thing said with conviction
- if the people are just having fun, the fun. If it's bleak or negative, keep it bleak or negative. Don't sanitize, balance or moralize.

This works the same for any kind of video: programming and engineering (the tools, techniques and the maker's take on them), science (the phenomenon and the claim), humanities and history (names, works, coined concepts, the thesis), politics (the policy, the people, the stance), video game essays (the game, the mechanic, the verdict), true crime (names, places, the detail that turns the case), comedy and hangouts (the bits).

Skip intros and outros, "like and subscribe", sponsor reads, housekeeping, and filler any video could have. Prefer what only this video would contain.

Rules:
- Copy every fragment word for word from the transcript: the same words, in the same order, next to each other, nothing added, nothing fixed. A fragment may run from the end of one line into the next.
- Give the line number where each fragment starts.
- 1 to 16 fragments, in the order they occur, no more than 90 words in total. Fewer is better when fewer says it.
- It doesn't have to be coherent or explain anything. Read in order with "\u2026" between them, it should feel conclusive, like the video's own last word on itself.
- Keep the transcript's language. Don't translate."""

SCHEMA = {                                       # the answer's shape (structured outputs; counts are checked in build())
    "type": "object",
    "properties": {
        "fragments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "line": {"type": "integer", "description": "line number where the fragment starts"},
                    "quote": {"type": "string", "description": "the exact words, copied from the transcript"},
                },
                "required": ["line", "quote"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["fragments"],
    "additionalProperties": False,
}


def settings():
    e = os.environ.get
    model = e("YOUSNR_EXCERPT_MODEL") or "claude-sonnet-5-5"
    return {"key": (e("ANTHROPIC_API_KEY") or "").strip(), "model": model,
            "budget": float(e("YOUSNR_EXCERPT_BUDGET") or 3),
            "per_hour": max(1, int(e("YOUSNR_EXCERPTS_PER_HOUR") or 20)),
            "price": PRICES.get(model, PRICES["claude-opus-5-5"])}   # unknown model: assume the dearest


def enabled():
    return bool(settings()["key"])


def spent():
    try:
        u = json.loads(USAGE.read_text(encoding="utf-8"))
        return float(u.get("spent", 0)) if u.get("month") == time.strftime("%Y-%m") else 0.0
    except Exception:
        return 0.0


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def lifetime():
    """Everything YouSNR has spent on Claude (since this was first counted)."""
    try:
        u = json.loads(USAGE.read_text(encoding="utf-8"))
        return float(u.get("total", u.get("spent", 0)))
    except Exception:
        return 0.0


def _record(cost):
    _write(USAGE, json.dumps({"month": time.strftime("%Y-%m"), "spent": round(spent() + cost, 5),
                              "total": round(lifetime() + cost, 5)}))


def result(vid):
    try:
        return json.loads((EX_DIR / f"{vid}.json").read_text(encoding="utf-8"))
    except Exception:
        return None


def lines_of(d):
    """[(segment index, start, end, text)] as the page shows it: corrections in, [tags] out."""
    fixed = (d.get("corrected") or {}).get("lines") or {}
    segs, out = d["segments"], []
    for i, s in enumerate(segs):
        pieces = fixed.get(str(i))
        t = " ".join(p for p, _ in pieces if p) if pieces else s["text"]
        t = re.sub(r"[\s\u200b-\u200d\ufeff]+", " ", re.sub(r"\[[^\[\]]{0,60}\]", " ", t)).strip()
        if not t:
            continue
        start = float(s["start"])
        nxt = float(segs[i + 1]["start"]) if i + 1 < len(segs) else None
        dur = float(s.get("dur") or 0)
        end = min(nxt, start + dur) if (nxt and dur) else (nxt or start + (dur or 4))
        out.append((i, start, max(end, start), t))
    return out


def _norm(w):
    w = w.replace("’", "'").replace("‘", "'").lower()
    return re.sub(r"^[^\w']+|[^\w']+$", "", w)


def locate(quote, lines, near):
    """Find quote word for word (ignoring case and punctuation at word edges) in the transcript, nearest to
    line `near`. Returns (first word, last word) as (line, word) positions, or None."""
    want = [w for w in (_norm(x) for x in quote.split()) if w]
    if not want:
        return None
    flat = [(li, wi, _norm(w)) for li, (_, _, _, t) in enumerate(lines) for wi, w in enumerate(t.split())]
    flat = [f for f in flat if f[2]]
    best = None
    for k in range(len(flat) - len(want) + 1):
        if flat[k][2] == want[0] and all(flat[k + j][2] == want[j] for j in range(1, len(want))):
            dist = abs(flat[k][0] - near)
            if best is None or dist < best[0]:
                best = (dist, k)
    if best is None:
        return None
    k = best[1]
    return (flat[k][0], flat[k][1]), (flat[k + len(want) - 1][0], flat[k + len(want) - 1][1])


def _text_between(lines, a, b):
    words = []
    for li in range(a[0], b[0] + 1):
        ws = lines[li][3].split()
        words += ws[(a[1] if li == a[0] else 0):(b[1] + 1 if li == b[0] else len(ws))]
    text = " ".join(words)
    return re.sub(r"[.,;:–—-]+$", "", text).strip()   # the "…" after it does that job (? and ! stay)


def _time_of(lines, pos):
    _, start, end, t = lines[pos[0]]
    ws = t.split()
    before = sum(len(w) + 1 for w in ws[:pos[1]])
    return start + (end - start) * before / max(1, len(t) + 1)


def build(lines, picks, caps=True):
    """Turn the model's picks into verified fragments: verbatim only, no overlaps, in order, capped (caps=False:
    no limit on the count or the total, for hand-picked ones; each fragment still stays under 12 words)."""
    found = []
    for p in picks:
        try:
            near = int(p.get("line", 1)) - 1
        except Exception:
            near = 0
        loc = locate(str(p.get("quote") or ""), lines, near)
        if loc:
            found.append(loc)
    found.sort()
    out, last_end, words = [], None, 0
    for a, b in found:
        if last_end is not None and a <= last_end:     # overlaps the one before: skip it
            continue
        text = _text_between(lines, a, b)
        n = len(text.split())
        if not n or n > MAX_FRAGMENT_WORDS or caps and (words + n > MAX_WORDS or len(out) >= MAX_FRAGMENTS):
            continue
        out.append({"text": text, "t": round(_time_of(lines, a), 1), "line": lines[a[0]][0]})
        last_end, words = b, words + n
    return out


def ask(d, lines, st):
    """One Claude call. Returns (picks, cost)."""
    numbered = "\n".join(f"{n}|{t}" for n, (_, _, _, t) in enumerate(lines, 1))
    user = (f"Title: {d.get('title') or ''}\nChannel: {d.get('channel') or ''}\n\n"
            f"Transcript (line number | words):\n{numbered}")
    answer, cost = claude(SYSTEM, user, SCHEMA, st["model"], st["key"])
    return answer.get("fragments") or [], cost


def claude(system, user, schema, model, key, max_tokens=4000):
    """One Claude request whose answer is JSON in the shape of `schema`. Returns (answer, cost in dollars)."""
    import requests
    body = {"model": model, "max_tokens": max_tokens, "system": system,
            "messages": [{"role": "user", "content": user}],
            "output_config": {"format": {"type": "json_schema", "schema": schema}}}
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    for attempt in range(3):
        r = requests.post(API, headers=headers, json=body, timeout=180)
        if r.status_code in (429, 500, 502, 503, 529) and attempt < 2:
            time.sleep(20 * (attempt + 1))
            continue
        break
    if r.status_code >= 400:
        raise RuntimeError(f"Claude API HTTP {r.status_code}: {r.text[:300]}")
    if (paused() or {}).get("kind") == "refused":
        _clear_paused()                          # Claude answers again (whoever asked: the Speakers tab uses this too)
    res = r.json()
    u = res.get("usage") or {}
    pin, pout = PRICES.get(model, PRICES["claude-opus-5-5"])   # unknown model: assume the dearest
    cost = (u.get("input_tokens", 0) * pin + u.get("output_tokens", 0) * pout) / 1e6
    if res.get("stop_reason") in ("refusal", "max_tokens"):
        raise AnswerProblem(f"Claude stopped early ({res.get('stop_reason')})", cost)
    text = "".join(c.get("text", "") for c in res.get("content") or [] if c.get("type") == "text")
    try:
        answer = json.loads(text)
    except Exception:
        answer = None
    if not isinstance(answer, dict):
        raise AnswerProblem(f"Claude's answer wasn't the expected JSON: {text[:120]!r}", cost)
    return answer, cost


class AnswerProblem(RuntimeError):
    """The call worked (and cost something) but the answer can't be used."""
    def __init__(self, msg, cost):
        super().__init__(msg)
        self.cost = cost


def estimate(lines, st):
    chars = len(SYSTEM) + sum(len(t) + 6 for _, _, _, t in lines) + 200
    pin, pout = st["price"]
    return (chars / 3.5 * pin + 1500 * pout) / 1e6


def make(vid, quiet=False):
    """Make (or remake) one video's excerpt. Returns the saved result, or raises."""
    st = settings()
    if not st["key"]:
        raise RuntimeError("no ANTHROPIC_API_KEY")
    d = json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8"))
    lines = lines_of(d)
    words = sum(len(t.split()) for *_, t in lines)
    if words < 8:                                # nothing to excerpt; remember it, or it's tried every few minutes
        why = f"too short ({words} word{'s' * (words != 1)})"
        _write(EX_DIR / f"{vid}.json", json.dumps({"made": _now(), "v": VERSION, "fragments": [], "failed": why}))
        raise RuntimeError(why)
    if spent() + estimate(lines, st) > st["budget"] + 1e-9:
        raise BudgetUsed(f"this month's ${st['budget']:.2f} is used up")
    try:
        picks, cost = ask(d, lines, st)
    except AnswerProblem as e:
        _clear_paused()                          # Claude answered: whatever paused excerpts is fixed
        _record(e.cost)
        _write(EX_DIR / f"{vid}.json", json.dumps({"made": _now(), "v": VERSION, "fragments": [], "failed": str(e)}))
        raise
    _clear_paused()                              # Claude answered: whatever paused excerpts is fixed
    _record(cost)
    frags = build(lines, picks)
    out = {"made": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"), "v": VERSION,
           "model": st["model"], "fragments": frags, "cost": round(cost, 5),
           "dropped": len(picks) - len(frags)}
    if not frags:
        out["failed"] = "no fragment matched the transcript word for word"
    with _lock:
        _write(EX_DIR / f"{vid}.json", json.dumps(out, ensure_ascii=False, indent=1))
        if follow(vid, lines):                   # a word check finished while Claude was picking: its words
            out = result(vid) or out
            frags = out.get("fragments") or frags
    if not quiet:
        print(f"  {vid}: " + (" … ".join(f["text"] for f in frags) or out["failed"])
              + f"   (${cost:.3f}; ${spent():.2f} of ${st['budget']:.2f} this month)")
    return out


class BudgetUsed(RuntimeError):
    pass


def html(vid, esc):
    """The block at the top of the page, or "" when there isn't one."""
    r = result(vid)
    frags = (r or {}).get("fragments") or []
    if not frags:
        return ""
    gap = ' <span class="gap">…</span> '
    body = gap.join(f'<a href="#t={int(f["t"])}" data-t="{int(f["t"])}">{esc(f["text"])}</a>' for f in frags)
    return ('<figure class="cut" id="cut"><figcaption title="Picked from the transcript by AI. Every word here was said '
            'in the video; tap one to jump there.">In their words</figcaption>'
            f'<blockquote>{body}</blockquote></figure>')


def pin(vid, picks, by="hand"):
    """Save a hand-picked excerpt: picks [{"line": n, "quote": "..."}] (line numbers as Claude sees them, from 1).
    Same checks as Claude's picks (word for word, in order, no overlaps), but no limit on how many: it's your call.
    The server never remakes it."""
    d = json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8"))
    frags = build(lines_of(d), picks, caps=False)
    if len(frags) != len(picks):
        raise ValueError(f"{len(picks) - len(frags)} of the {len(picks)} fragments didn't match the transcript "
                         "word for word, overlapped, or ran over 12 words")
    out = {"made": _now(), "v": VERSION, "model": by, "pinned": True, "fragments": frags}
    _write(EX_DIR / f"{vid}.json", json.dumps(out, ensure_ascii=False, indent=1))
    return out


def plain(vid):
    frags = ((result(vid) or {}).get("fragments")) or []
    return " … ".join(f["text"] for f in frags)


# ---------------------------------------------------------------- following later word fixes
_lock = threading.RLock()       # the excerpt file: Claude's new picks vs. a word check carrying old ones over


def follow(vid, before=None, after=None):
    """Keep the excerpt quoting the transcript as it reads now. Its words are copied out when it's made, and a
    word check can change them later: a full re-transcription, a re-check with newer rules, or a check that
    finishes while Claude is still picking. Each fragment that's no longer in the transcript word for word is
    carried over to the new words: through `before` (the lines it was copied from) when known, else by the
    closest match where it was. Same fragments, so hand-picked ones too; free, no new AI call.
    after: the lines now (default: read the video's file). Returns [(old text, new text)] for the fragments
    it changed (empty: nothing to do)."""
    with _lock:
        r = result(vid)
        frags = (r or {}).get("fragments") or []
        if not frags:
            return []
        if after is None:
            try:
                after = lines_of(json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8")))
            except Exception:
                return []
        if not after:
            return []
        out, last_end, changed = [], None, []
        for f in frags:
            near = _pos_near(after, f)
            loc = locate(f["text"], after, near)
            if loc and loc[0][0] == near and _text_between(after, *loc) == f["text"]:
                out.append(f)                    # still word for word where it was
                last_end = loc[1]
                continue
            loc = (_carry(f, before, after) if before else None) or _closest(f["text"], after, near)
            text = _text_between(after, *loc) if loc else ""
            if not text or (last_end is not None and loc[0] <= last_end):
                out.append(f)                    # can't place it (or it would run into the one before): as it was
                continue
            nf = dict(f, text=text, t=round(_time_of(after, loc[0]), 1), line=after[loc[0][0]][0])
            if nf != f:
                changed.append((f["text"], text))
            out.append(nf)
            last_end = loc[1]
        if changed:
            _write(EX_DIR / f"{vid}.json", json.dumps(dict(r, fragments=out, followed=_now()), ensure_ascii=False, indent=1))
        return changed


def _flat(lines):
    """Every word as (line position, word position, normalised word), skipping bare punctuation (as locate())."""
    out = []
    for li, (*_, t) in enumerate(lines):
        for wi, w in enumerate(t.split()):
            n = _norm(w)
            if n:
                out.append((li, wi, n))
    return out


def _pos_near(lines, f):
    """Where fragment f starts, as a position in `lines`: its line if that's still there, else by its time."""
    seg, t, best = f.get("line"), float(f.get("t") or 0), 0
    for n, (s, start, *_) in enumerate(lines):
        if s == seg:
            return n
        if start <= t:
            best = n
    return best


def _carry(f, before, after):
    """Fragment f's span in `after`, through `before`: the words it covered there, lined up with what the same
    lines (and one or two either side, as a fix can move a word across a line break) say now."""
    loc = locate(f["text"], before, _pos_near(before, f))
    if not loc:
        return None
    lo, hi = before[loc[0][0]][0] - 2, before[loc[1][0]][0] + 2          # segment numbers: the same in both
    a = [x for x in _flat(before) if lo <= before[x[0]][0] <= hi]
    b = [x for x in _flat(after) if lo <= after[x[0]][0] <= hi]
    i0 = next((k for k, x in enumerate(a) if x[:2] == loc[0]), None)
    i1 = next((k for k, x in enumerate(a) if x[:2] == loc[1]), None)
    if not b or i0 is None or i1 is None:
        return None
    ops =difflib.SequenceMatcher(None, [x[2] for x in a], [x[2] for x in b], autojunk=False).get_opcodes()

    def to_after(i, start):
        for tag, a0, a1, b0, b1 in ops:
            if a0 <= i < a1:
                if tag == "equal" or a1 - a0 == b1 - b0:      # the same word, or one of a word-for-word swap
                    return b0 + (i - a0)
                if b0 == b1:                                  # taken out: the next word on, or the one before
                    return b0 if start else b0 - 1
                return b0 if start else b1 - 1                # replaced: all of what replaced it
        return None

    j0, j1 = to_after(i0, True), to_after(i1, False)
    if j0 is None or j1 is None or not 0 <= j0 <= j1 < len(b):
        return None
    return b[j0][:2], b[j1][:2]


def _closest(text, lines, near, reach=3):
    """The stretch within `reach` lines of `near` that reads most like `text` (most words in common, in order),
    for a fragment whose old lines aren't known. None if nothing comes close (under half its words)."""
    want = [w for w in (_norm(x) for x in text.split()) if w]
    flat = [x for x in _flat(lines) if abs(x[0] - near) <= reach]
    best = None
    for s in range(len(flat)):
        for n in range(max(1, len(want) - 2), len(want) + 3):
            if s + n > len(flat):
                break
            got = [x[2] for x in flat[s:s + n]]
            same = max(sum(x == y for x, y in zip(want, got)), sum(x == y for x, y in zip(want[::-1], got[::-1])))
            score = (difflib.SequenceMatcher(None, want, got, autojunk=False).ratio(), same,
                     -abs(flat[s][0] - near), -abs(n - len(want)))
            if best is None or score > best[0]:
                best = (score, s, s + n - 1)
    if not want or best is None or best[0][0] < 0.5:
        return None
    return flat[best[1]][:2], flat[best[2]][:2]


# ---------------------------------------------------------------- a pause everyone can see
PAUSE = DATA / "_excerpt_pause.json"   # while new videos get no excerpt: {"since", "why", "kind"} (not published)


def paused():
    """{"since": iso time, "why": what went wrong, "kind": "refused" or "budget"} while the excerpt maker is
    paused for something that stops every video (Claude refusing the key, the credits or the model; the month's
    budget used up), else None. Shown by `status` and the header's "What these mean"."""
    try:
        return json.loads(PAUSE.read_text(encoding="utf-8")) or None
    except Exception:
        return None


def _set_paused(kind, why):
    prev = paused() or {}
    since = prev.get("since") if prev.get("kind") == kind else None
    try:
        _write(PAUSE, json.dumps({"since": since or _now(), "why": why[:200], "kind": kind}))
    except Exception:
        pass


def _clear_paused():
    try:
        PAUSE.unlink()
    except FileNotFoundError:
        pass
    except Exception:
        pass


def _api_message(msg):
    """The readable part of a Claude API error: 'invalid x-api-key', 'Your credit balance is too low…'."""
    m = re.search(r'"message"\s*:\s*"((?:[^"\\]|\\.)*)"', msg)
    if not m:
        return msg.strip()
    try:
        return json.loads(f'"{m.group(1)}"').strip()   # its escapes, like \u0026 for &
    except Exception:
        return m.group(1).strip()


def key_works(st=None):
    """True/False when Claude says whether the key is good (a free request), None if it can't be asked."""
    st = st or settings()
    if not st["key"]:
        return None
    try:
        import requests
        r = requests.get("https://api.anthropic.com/v1/models", timeout=15,
                         headers={"x-api-key": st["key"], "anthropic-version": "2023-06-01"})
    except Exception:
        return None
    return True if r.status_code == 200 else False if r.status_code in (401, 403) else None


class Excerpter:
    """Makes excerpts in the background. A new video gets its excerpt the moment its word check is done
    (now(vid), called by the server), so the corrected words are used. Older videos follow, most-viewed
    first, at most YOUSNR_EXCERPTS_PER_HOUR an hour."""

    def __init__(self, on_done, views=None):
        self.on_done, self.views = on_done, views or (lambda: {})
        self.stop, self.wake = threading.Event(), threading.Event()
        self.urgent, self.lock = [], threading.Lock()
        self.warned, self.paused_until, self.last_background = set(), 0.0, 0.0

    def enabled(self):
        return bool(settings()["key"])

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()
        return self

    def now(self, vid):
        """Make this video's excerpt next, right away."""
        with self.lock:
            if vid not in self.urgent:
                self.urgent.append(vid)
        self.wake.set()

    def _sleep(self, seconds):                   # a new video wakes it early
        self.wake.wait(seconds)
        self.wake.clear()

    def todo(self):
        now, views = time.time(), self.views()
        new, old, redo = [], [], []
        for f in DATA.glob("*.json"):
            vid = f.stem
            if not ID_RE.match(vid):
                continue
            age = now - f.stat().st_mtime
            if age < FRESH:                      # just added or changed: its word check comes first
                continue
            r = result(vid)
            if r and r.get("pinned"):
                continue                                   # hand-picked: never remade
            if r and not r.get("failed") and r.get("v", 1) < VERSION:
                redo.append((views.get(vid, 0), f.stat().st_mtime, vid))      # made under older instructions
                continue
            if r and r.get("failed") and (str(r["failed"]).startswith("Claude API") or r.get("v", 1) < VERSION):
                r = None                                   # not this video's fault: try it again now
            if r and not (r.get("failed") and now - _when(r) > RETRY_FAILED):
                continue
            (new if age < 2 * 86400 else old).append((f.stat().st_mtime, views.get(vid, 0), vid))
        new.sort(reverse=True)
        old.sort(key=lambda x: (-x[1], -x[0]))
        redo.sort(reverse=True)
        return [v for *_, v in new + old + redo]

    def _next(self, st):
        """(video, urgent?): a new video first, else the background list when it's time."""
        with self.lock:
            while self.urgent:
                vid = self.urgent.pop(0)
                r = result(vid)
                if (DATA / f"{vid}.json").exists() and not (r and (r.get("pinned") or r.get("fragments") and r.get("v", 1) >= VERSION)):
                    return vid, True
        if time.time() - self.last_background < 3600 / st["per_hour"]:
            return None, False
        todo = self.todo()
        return (todo[0] if todo else None), False

    def _loop(self):
        self._sleep(60)                          # let the server settle first
        p = paused()
        if p and p.get("kind") == "refused" and re.search(r"api.?key|authenticat", p.get("why", ""), re.I) and key_works():
            _clear_paused()                      # a new key was put in while the server was off. (Out of credits is
                                                 # different: the key still works then, so only an answer clears that.)
        while not self.stop.is_set():
            st = settings()
            if not st["key"] or time.time() < self.paused_until:
                self._sleep(300)
                continue
            vid, urgent = None, False
            try:
                vid, urgent = self._next(st)
                if vid:
                    if not urgent:
                        self.last_background = time.time()
                    make(vid)
                    self.on_done(vid, urgent)
            except BudgetUsed as e:
                if "budget" not in self.warned:
                    print(f"  excerpts paused: {e}")
                    self.warned.add("budget")
                _set_paused("budget", str(e))
                self.paused_until = time.time() + 3600
                continue
            except Exception as e:
                msg = str(e)
                print(f"  excerpt for {vid} failed: {e.__class__.__name__}: {msg[:300]}")
                if vid and ("prompt is too long" in msg or "HTTP 413" in msg):     # this video is too long
                    _write(EX_DIR / f"{vid}.json", json.dumps({"made": _now(), "v": VERSION, "fragments": [], "failed": msg[:300]}))
                elif "Claude API HTTP 4" in msg and "HTTP 429" not in msg:
                    # the key, credits, model or request: the same for every video, so wait instead of
                    # marking them all failed
                    print("  excerpts: pausing an hour (restart YouSNR after fixing the problem above)")
                    _set_paused("refused", _api_message(msg))
                    self.paused_until = time.time() + 3600
                    continue
            if vid and urgent:
                continue                         # another new video goes straight away too
            self._sleep(60)


def _now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def _when(r):
    try:
        return datetime.datetime.fromisoformat(r.get("made")).timestamp()
    except Exception:
        return 0
