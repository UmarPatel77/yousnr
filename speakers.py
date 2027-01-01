"""Who said it: the people in a conversation, for the page's Speakers tab.

YouTube's transcript is one stream of words, so an interview reads like one person arguing with themselves. Here:
  1. Claude (Haiku, a tenth of a cent) reads the title, the description and parts of the transcript: do two or
     more people really talk? A video with one person stops here, and is never asked about again.
  2. AssemblyAI listens to the whole video once and tells the voices apart (A, B, C ...).
  3. Its words are lined up with YouTube's, so every change of voice lands on one of the transcript's own words.
     No word is added, changed or dropped. What's saved is only where each person starts: a line, and a word in
     YouTube's own version of that line, which never changes, so later word fixes can't shift anyone.
  4. Claude says who each voice is. Code keeps a name only if it's written in the title, channel, description,
     chapters or transcript; otherwise the voice stays "Host" or "Speaker 2".

Steps 1 and 4 need credit on the Claude API. A video in data/speakers/who.json doesn't: Claude read its transcript
beforehand, in the app, and wrote down who talks and a few stretches that are certainly theirs. Each voice is then
whoever's lines it says, and if the voices don't fit those lines, nothing is shown.

Saved in data/speakers/ID.json. AssemblyAI's full answer is kept on the server only (cache/speakers), so steps 3
and 4 can be done again, or done better, without paying for the audio twice.

Settings (environment, or ~/.config/yousnr.env on a server); needs ASSEMBLYAI_API_KEY and ANTHROPIC_API_KEY:
  YOUSNR_SPEAKERS_BUDGET       dollars a month, default 10 (0 turns it off)
  YOUSNR_SPEAKERS_PER_HOUR     older conversations done an hour at most (new videos go first), default 6
  YOUSNR_SPEAKERS_MODEL        the Claude model that names the voices, default claude-sonnet-5-5
"""
import bisect
import collections
import difflib
import gzip
import hashlib
import json
import os
import re
import threading
import time
import unicodedata
from pathlib import Path

import correct
import excerpt

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
SP_DIR = DATA / "speakers"
HEARD = ROOT / "cache" / "speakers"              # AssemblyAI's full answers (kept on this computer only)
WHO = SP_DIR / "who.json"                        # who says certain lines, for videos read beforehand: see hint()
USAGE = DATA / "_speakers_usage.json"            # what this has cost (kept on this computer only)
PRICE_PARTS = (("STT-3.7", 0.21), ("telling voices apart", 0.02))      # USD per hour of audio, assemblyai.com/pricing
PRICE = round(sum(p for _, p in PRICE_PARTS), 4)                         # (checked Dec 2026)
MODELS = (["assemblyai-stt-3-7", "universal-2"], ["universal-3-5-pro", "universal-2"])   # the next if one's refused
ASK_MODEL = "claude-haiku-5-5"                    # only for "is this a conversation?"
VERSION = 1
MIN_WORDS = 60                                   # shorter than this, there's no conversation to lay out
MIN_TALK, MIN_SHARE = 25, 0.01                   # a second person really talks: this many words, and this share of them
MIN_FIT = 0.85                                   # of the lines known to be someone's, how much has to be on them
RETRY_FAILED = 3 * 86400
RETRY_NAMES = 3600                                # Claude refused or failed: ask again after this long
ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def settings():
    e = os.environ.get
    return {"audio": (e("ASSEMBLYAI_API_KEY") or "").strip(), "claude": excerpt.settings()["key"],
            "budget": float(e("YOUSNR_SPEAKERS_BUDGET") or 10),
            "per_hour": max(1, int(e("YOUSNR_SPEAKERS_PER_HOUR") or 6)),
            "model": e("YOUSNR_SPEAKERS_MODEL") or "claude-sonnet-5-5"}


def enabled():
    st = settings()
    return bool(st["audio"] and st["claude"] and st["budget"] > 0)


# ---------------------------------------------------------------- spending
_usage_lock = threading.Lock()


def usage():
    """{"month", "spent" and "seconds" (this month), "assemblyai" and "claude" (dollars, ever)}"""
    try:
        u = json.loads(USAGE.read_text(encoding="utf-8"))
    except Exception:
        u = {}
    month = time.strftime("%Y-%m")
    if u.get("month") != month:
        u.update(month=month, spent=0.0, seconds=0.0)
    return u


def spent():
    return float(usage().get("spent", 0))


def lifetime(service):
    return float(usage().get(service, 0))


def _charge(service, dollars, seconds=0.0):
    with _usage_lock:
        u = usage()
        u["spent"] = round(float(u.get("spent", 0)) + dollars, 5)
        u["seconds"] = round(float(u.get("seconds", 0)) + seconds, 1)
        u[service] = round(float(u.get(service, 0)) + dollars, 5)
        excerpt._write(USAGE, json.dumps(u))


class BudgetUsed(RuntimeError):
    pass


# ---------------------------------------------------------------- words
_SPLIT = re.compile(r"[\s\u200b-\u200d\ufeff]+")
Word = collections.namedtuple("Word", "norm line word t text tag")   # tag: inside a [sound tag], not at its start
_ABBR = re.compile(r"^(?:mr|mrs|ms|dr|prof|sr|jr|st|vs|etc|e\.g|i\.e|u\.s|u\.k|a\.m|p\.m|no|inc|ltd|co|approx|dept|"
                   r"fig|vol|mt|ft|[a-z])\.$", re.I)


def split(text):
    return [w for w in _SPLIT.split(text or "") if w]


def words_of(segs, duration=None):
    """Every word of YouTube's own lines, with about when it's said (from where it sits in its line)."""
    out = []
    for i, s in enumerate(segs):
        ws, start = split(s["text"]), float(s["start"])
        nxt = float(segs[i + 1]["start"]) if i + 1 < len(segs) else (duration or 0)
        dur = float(s.get("dur") or 0)
        end = min(nxt, start + dur) if (nxt > start and dur) else nxt if nxt > start else start + (dur or 4)
        total, at, depth = sum(len(w) + 1 for w in ws) or 1, 0, ""
        for k, w in enumerate(ws):
            inside = bool(depth)
            if not depth and w[0] in "[(" and not re.search(r"[\])]", w) and any(re.search(r"[\])]", x) for x in ws[k + 1:k + 8]):
                depth = w[0]                     # the start of a tag like [sighs and gasps] or [ __ ]
            elif depth and re.search(r"[\])]", w):
                depth = ""
            tagged = inside or depth or w[0] == "["
            out.append(Word("" if tagged else correct.norm(w), i, k, start + (end - start) * at / total, w, inside))
            at += len(w) + 1
    return out


def fingerprint(segs):
    """Tells whether the lines are still the ones the speakers were worked out on."""
    return hashlib.sha1(" ".join(w for s in segs for w in split(s["text"])).encode("utf-8")).hexdigest()[:12]


def ends_sentence(word, following):
    w = re.sub(r"[\"'”’)\]]+$", "", word)
    if not re.search(r"[.!?…。！？؟]$", w) or _ABBR.match(w):
        return False
    c = re.sub(r"^[\"'“‘(\[>]+", "", following or "")[:1]
    return not c or c.isdigit() or c.lower() == c.upper() or c == c.upper()


def units(d):
    """Each line as the page shows it: [(words shown, which of YouTube's words it starts at, how many it stands
    for)]. A corrected stretch is one unit, as it is on the page."""
    fixed, out = (d.get("corrected") or {}).get("lines") or {}, []
    for i, s in enumerate(d["segments"]):
        row, k = [], 0
        for shown, orig in fixed.get(str(i)) or [[s["text"], None]]:
            if orig is None:
                for w in split(shown):
                    row.append((w, k, 1))
                    k += 1
            else:
                n = len(split(orig))
                row.append((" ".join(split(shown)), k, n))
                k += n
        out.append(row)
    return out


# ---------------------------------------------------------------- 1. is it a conversation?
ASK_PEOPLE = """You get a YouTube video's title, channel and description, and parts of its transcript. The transcript is one stream of words: it doesn't say who is talking, or where one person stops and another starts.

How many different people talk in this video for more than a few sentences each?

The transcript often has no punctuation and no question marks, and a clip cut from an interview starts in the middle, without a greeting. So look for a question by its words ("where did you even start", "have you invested in companies who ...", "so you grew just by word of mouth") and then an answer that says "I" or "we" about the same thing. An interviewer counts even if all they do is ask two or three short questions.

Other signs of more than one: questions that get answered, people greeting, thanking or interrupting each other, "my guest today", a title that names two people or says podcast, interview, debate, panel or "with ...", a reply that turns "you" into "I".

Count as one person: someone talking to the viewer, a lecture, a video essay, a narrator, someone reading out messages or acting out both sides of a conversation. Don't count short clips, jingles, sound tags like [music], a crowd, or someone who only says a line or two. In a documentary or a vlog, count everyone who talks for more than a few sentences.

If you can't tell whether it's one or two, answer 2: the audio gets listened to next. In "why", quote the few words that decided it."""

PEOPLE_SCHEMA = {
    "type": "object",
    "properties": {"why": {"type": "string", "description": "the reason, in under 15 words"},
                   "people": {"type": "integer", "description": "how many people talk for more than a few sentences"}},
    "required": ["why", "people"], "additionalProperties": False}


def _about(d):
    ch = "; ".join(c.get("title", "") for c in d.get("chapters") or [])
    return (f"Title: {d.get('title') or ''}\nChannel: {d.get('channel') or ''}\n"
            f"Description: {(d.get('description') or '')[:1500]}\n" + (f"Chapters: {ch[:800]}\n" if ch else ""))


def people_in(d, key):
    """(how many people talk, why, cost), by reading the start of the transcript and three stretches after it."""
    lines = [" ".join(u[0] for u in row) for row in units(d)]
    sizes = [len(x.split()) for x in lines]
    total, take = sum(sizes), []
    marks = [(0, 1400)] + [(1400 + (total - 1400) * f, 500) for f in (0.2, 0.5, 0.8)] if total > 3200 else [(0, total)]
    for at, n in marks:
        seen, part = 0, []
        for x, size in zip(lines, sizes):
            if at <= seen < at + n:
                part.append(x)
            seen += size
        take.append("\n".join(part))
    text = "\n\n[... later ...]\n\n".join(take)
    answer, cost = excerpt.claude(ASK_PEOPLE, f"{_about(d)}\nTranscript:\n{text}", PEOPLE_SCHEMA, ASK_MODEL, key)
    try:
        return int(answer.get("people")), str(answer.get("why") or "")[:160], cost
    except (TypeError, ValueError):
        raise excerpt.AnswerProblem("Claude didn't say how many people talk", cost)


# ---------------------------------------------------------------- 2. telling the voices apart
def listen(vid, log=print):
    """AssemblyAI on the video's whole audio: {"model", "seconds", "words": [[start, end, word, voice]]}. The request's
    ID is noted while it works, so a restart in the middle picks up the same answer instead of paying again."""
    job = HEARD / f"{vid}.job"
    try:
        tid = job.read_text().strip()
        log(f"    · picking up AssemblyAI's answer from before the restart ({tid[:8]}...)")
    except FileNotFoundError:
        tid = None
    try:
        if not tid:
            tid = _ask_for_voices(correct.download_audio(vid), log)
            excerpt._write(job, tid)
        res = correct.assemblyai_answer(tid)
        job.unlink(missing_ok=True)
    except Exception as e:
        if str(e).startswith("AssemblyAI"):      # it answered, with an error: start over next time
            job.unlink(missing_ok=True)
        correct._note_result("assemblyai", e)
        raise
    correct._note_result("assemblyai")
    ws = [dict(w, speaker=u.get("speaker") or w.get("speaker")) for u in res.get("utterances") or [] for w in u.get("words") or []] \
        or res.get("words") or []
    out = [[round(w["start"] / 1000, 2), round(w["end"] / 1000, 2), w["text"], str(w["speaker"])]
           for w in ws if (w.get("text") or "").strip() and w.get("speaker")]
    out.sort(key=lambda w: w[0])
    return {"model": res.get("speech_model_used") or (res.get("speech_models") or [""])[0],
            "seconds": float(res.get("audio_duration") or 0), "words": out}


def _ask_for_voices(audio, log):
    for n, models in enumerate(MODELS):
        try:
            return correct.assemblyai_ask(audio, {"speech_models": models, "language_detection": True, "speaker_labels": True})
        except RuntimeError as e:                # a model or setting it doesn't take (any more): the older pair
            if n + 1 == len(MODELS) or not re.search(r"AssemblyAI HTTP 4(00|22)", str(e)) or correct.OUT_OF_CREDITS.search(str(e)):
                raise
            log(f"    · AssemblyAI refused {models[0]} ({str(e)[:140]}); trying {MODELS[n + 1][0]}")


# ---------------------------------------------------------------- 3. onto the transcript's own words
def align(ws, heard):
    """For each of the transcript's words, which of the words AssemblyAI heard it is (None: it heard something else
    there). Compared a stretch at a time, near where the times say it should be, with some words either side."""
    starts, match = [h[0] for h in heard], [None] * len(ws)
    said = [correct.norm(h[2]) or f"\0h{j}" for j, h in enumerate(heard)]
    mine = [w.norm or f"\0w{i}" for i, w in enumerate(ws)]
    for a in range(0, len(ws), 160):
        b = min(len(ws), a + 160)
        lo, hi = max(0, a - 40), min(len(ws), b + 40)
        j0, j1 = bisect.bisect_left(starts, ws[lo].t - 8), bisect.bisect_right(starts, ws[hi - 1].t + 10)
        for m in difflib.SequenceMatcher(None, mine[lo:hi], said[j0:j1], autojunk=False).get_matching_blocks():
            for k in range(m.size):
                if a <= lo + m.a + k < b:
                    match[lo + m.a + k] = j0 + m.b + k
    tails, last, back = [], [], {}               # keep the longest run of matches that only moves forward
    for i, j in enumerate(match):
        if j is None:
            continue
        k = bisect.bisect_left(tails, j)
        back[i] = last[k - 1] if k else None
        if k == len(tails):
            tails.append(j)
            last.append(i)
        else:
            tails[k], last[k] = j, i
    keep, i = set(), last[-1] if last else None
    while i is not None:
        keep.add(i)
        i = back[i]
    return [j if i in keep else None for i, j in enumerate(match)]


def voice_of_each(ws, heard, match):
    """A voice for every word: the matched ones are known; the words between two of them share out what was heard
    in between, in order."""
    who = [heard[j][3] if j is not None else None for j in match]
    known = [i for i, j in enumerate(match) if j is not None]
    if not known:
        return who
    for i in range(known[0]):
        who[i] = who[known[0]]
    for i in range(known[-1] + 1, len(ws)):
        who[i] = who[known[-1]]
    for a, b in zip(known, known[1:]):
        between = [h[3] for h in heard[match[a]:match[b] + 1]]
        for i in range(a + 1, b):
            who[i] = between[round((i - a) / (b - a) * (len(between) - 1))]
    return who


_STOP = re.compile(r"[.!?…。！？؟][\"'”’)\]]*$")


def turns_of(ws, who, heard, match, reach=3):
    """[[voice, index of its first word]]. The voices are AssemblyAI's; this only settles the edges:
    - A change among words the two transcripts don't share goes to the end of a sentence there, if there is one.
    - A change in the middle of AssemblyAI's own sentence is the kind it gets wrong by a word or two (a "So" or a
      "Yeah" on the wrong side): it goes to the end of a sentence up to three words away, unless that would eat
      into a short reply. A change where AssemblyAI ended a sentence too stays where it is.
    - A word or two of someone else inside a sentence that just carries on is a slip, not a reply."""
    n, before, after = len(ws), [None] * (len(ws) + 1), [None] * (len(ws) + 1)
    for i in range(n):                           # the nearest shared word before each point, and from it on
        before[i + 1] = i if match[i] is not None else before[i]
    for i in range(n - 1, -1, -1):
        after[i] = i if match[i] is not None else after[i + 1]

    def finished(c, voice):
        """Did AssemblyAI end a sentence where `voice` stops, around word c?"""
        lo, hi = before[c], after[c]
        if lo is None or hi is None:
            return True
        for j in range(match[hi], match[lo], -1):
            if heard[j][3] != voice and heard[j - 1][3] == voice:
                return bool(_STOP.search(heard[j - 1][2]))
        return True

    turns = []
    for i, v in enumerate(who):
        if not turns or turns[-1][0] != v:
            turns.append([v, i])
    k = 1
    while k + 1 < len(turns):                    # slips
        (v0, a), (v, c), (v1, e) = turns[k - 1], turns[k], turns[k + 1]
        if v0 == v1 and e - c <= 2 and not finished(c, v0) and not finished(e, v):
            del turns[k:k + 2]
        else:
            k += 1
    for k in range(1, len(turns)):
        v, a, c = turns[k - 1][0], turns[k - 1][1], turns[k][1]
        e = turns[k + 1][1] if k + 1 < len(turns) else n

        def stops(b):
            return a < b < e and ends_sentence(ws[b - 1].text, ws[b].text)
        lo, hi = before[c], after[c]
        free = [b for b in range((lo if lo is not None else a) + 1, (hi if hi is not None else e - 1) + 1) if stops(b)]
        near = []
        if not free and not finished(c, v):
            near = [b for b in range(c - reach, c + reach + 1) if stops(b)
                    and ((b - a) * 2 >= c - a if b < c else (e - b) * 2 >= e - c)]
        if free or near:
            turns[k][1] = min(free or near, key=lambda b: (abs(b - c), b))
        while ws[turns[k][1]].tag and turns[k][1] > a + 1:      # never inside a [sound tag]
            turns[k][1] -= 1
    return turns


def spoken(d, ws, turns):
    """What each turn says as the page shows it: [(voice, when, words)]."""
    rows, out = units(d), []
    at = [(ws[i].line, ws[i].word) for _, i in turns]
    parts, k = [[] for _ in turns], 0
    for line, row in enumerate(rows):
        for text, first, _ in row:
            while k + 1 < len(at) and at[k + 1] <= (line, first):
                k += 1
            if text:
                parts[k].append(text)
    for (v, i), p in zip(turns, parts):
        out.append((v, ws[i].t, " ".join(p)))
    return out


# ---------------------------------------------------------------- 4. who's who
ASK_NAMES = """You get a YouTube video's title, channel and description, and its transcript split up by voice. Software told the voices apart by their sound and called them A, B, C and so on; it can't know who they are. Say who each voice is.

A wrong name puts one person's words in another person's mouth, so name a voice only when the evidence here settles it. When two voices could be the other way round, or you would be going by what you know about the people instead of by what's in front of you, set sure to false and leave name empty.

Evidence, strongest first:
- A voice says who it is ("I'm David", "my name is ...").
- A voice introduces someone, and that person then answers. The one who introduces is the host.
- A voice is called by name ("Thanks, Alex", "So, Alex, ..."): the name belongs to the person being spoken to, not to the one saying it.
- Who asks and who answers, together with the title: the channel's owner usually asks, and the person the title is about usually answers.
- What a voice says about its own life and work, matched with the description.

For each voice:
- name: the person's name, copied from the title, channel, description, chapters or transcript. If the spelling differs, use the title's or the description's, because the transcript was made by speech recognition. Give the full name if it's there, without titles such as Dr. A person's name or the name they go by, never the name of a show or a company.
- role: what the voice does here: host, guest, interviewer, narrator or reporter; other if that isn't clear.
- sure: true only if the evidence above settles whose voice it is.
- same_as: usually empty. The software sometimes splits one person in two, for example when the intro or the ads were recorded on another microphone. When a voice is clearly the same person as another one, put that other voice's letter here, and give both the same name if they have one.
- why: the evidence, in under 15 words.

List every voice once."""

ROLES = ("host", "guest", "interviewer", "narrator", "reporter", "other")
NAMES_SCHEMA = {
    "type": "object",
    "properties": {"voices": {"type": "array", "items": {
        "type": "object",
        "properties": {"voice": {"type": "string"}, "why": {"type": "string"}, "name": {"type": "string"},
                       "role": {"type": "string", "enum": list(ROLES)}, "sure": {"type": "boolean"},
                       "same_as": {"type": "string"}},
        "required": ["voice", "why", "name", "role", "sure", "same_as"], "additionalProperties": False}}},
    "required": ["voices"], "additionalProperties": False}
_NOT_NAMES = {"host", "guest", "speaker", "interviewer", "narrator", "reporter", "caller", "audience", "voice", "man",
              "woman", "unknown", "announcer", "moderator", "other", "co-host", "cohost", "me", "you", "i"}


def _plain(s):
    s = "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c))
    return re.sub(r"[\W_]+", " ", s.lower()).strip()


def written(name, d):
    """Where the name is written (title, channel, description, chapters, transcript), or None."""
    want = f" {_plain(name)} "
    if not want.strip():
        return None
    for where, text in (("title", d.get("title")), ("channel", d.get("channel")), ("description", d.get("description")),
                        ("chapters", " | ".join(c.get("title", "") for c in d.get("chapters") or [])),
                        ("transcript", " ".join(u[0] for row in units(d) for u in row)),
                        ("transcript", " ".join(s["text"] for s in d["segments"]))):
        if want in f" {_plain(text)} ":
            return where
    return None


def _clock(t):
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def for_naming(said, words=3000):
    """The conversation by voice for Claude: the start in full, then for each voice a few more of its turns (with the
    one before, which is often the question), and the goodbyes."""
    def cut(t, n=90):
        w = t.split()
        return t if len(w) <= n else " ".join(w[:n]) + " ..."

    out, used, k = [], 0, 0
    while k < len(said) and used < words:
        out.append(k)
        used += min(len(said[k][2].split()), 250)
        k += 1
    more = set(range(max(k, len(said) - 12), len(said)))
    for v in {s[0] for s in said}:
        rest = [i for i in range(k, len(said)) if said[i][0] == v]
        for i in rest[:2] + sorted(rest, key=lambda i: -len(said[i][2]))[:3]:
            more |= {i, max(k, i - 1)}
    rows = [f"{said[i][0]} [{_clock(said[i][1])}]: {cut(said[i][2], 250)}" for i in out]
    if more:
        rows.append("[... parts from later on ...]")
        rows += [f"{said[i][0]} [{_clock(said[i][1])}]: {cut(said[i][2])}" for i in sorted(more)]
    return "\n".join(rows)


def names_for(d, said, key, model):
    """({voice: {"name", "from", "role", "why", "same"}}, cost). Only names that are written somewhere on the video's
    page or in its transcript, and that no other voice claims for itself, are kept. same: the voice this one really is."""
    size, first = collections.Counter(), {}
    for v, t, text in said:
        size[v] += len(text.split())
        first.setdefault(v, t)
    voices = ", ".join(f"{v} ({size[v]:,} words, first heard at {_clock(first[v])})" for v in first)
    answer, cost = excerpt.claude(ASK_NAMES, f"{_about(d)}\nVoices: {voices}\n\nTranscript by voice:\n{for_naming(said)}",
                                  NAMES_SCHEMA, model, key)
    out = {v: {"name": "", "from": "", "role": "other", "why": "", "same": ""} for v in first}

    def letter(x):
        return str(x or "").strip().upper().removeprefix("VOICE ").removeprefix("SPEAKER ")
    for a in answer.get("voices") or []:
        v = letter(a.get("voice"))
        if v not in out:
            continue
        name = " ".join(str(a.get("name") or "").split()).strip(" .,;:")
        role = a.get("role") if a.get("role") in ROLES else "other"
        where = written(name, d) if a.get("sure") and name and len(name) <= 40 and len(name.split()) <= 5 \
            and _plain(name) not in _NOT_NAMES else None
        same = letter(a.get("same_as"))
        out[v] = {"name": name if where else "", "from": where or "", "role": role, "why": str(a.get("why") or "")[:160],
                  "same": same if same in out and same != v else ""}
    texts = collections.defaultdict(str)
    for v, _, text in said:
        texts[v] += " " + _plain(text.replace("’", "'").replace("'m ", " am "))
    for v, o in out.items():                     # "I'm David" said by the voice that isn't called David: unsure
        f = _plain(o["name"]).split(" ")[0]
        says = re.compile(rf"\b(?:i am|my name is|my name s) {re.escape(f)}\b") if f else None
        if says and not says.search(texts[v]):
            other = next((x for x in out if x != v and says.search(texts[x]) and _plain(out[x]["name"]).split(" ")[0] != f), None)
            if other:
                out[v].update(name="", **{"from": ""}, why=f"voice {other} says it is {f}")
                out[other].update(name="", **{"from": ""})
    return out, cost


# ---------------------------------------------------------------- ... or known beforehand
_who = {"at": None, "all": {}, "fits": {}}


def hint(vid):
    """Who talks in this video, if its transcript was read beforehand (data/speakers/who.json), or None:
      {"text": fingerprint, "people": [{"name", "role", "from", "why"}, ...],
       "says": [[person, first line, last line], ...],     everything in these lines is that person's
       "only": [[first line, last line, person], ...]}     here only people[0] and this person talk
    Lines count from 0, both ends included. One of the people can have "rest": true: a group ("Audience") that every
    voice nobody was named for goes to. None too when the transcript was fetched again since: its lines may have
    moved."""
    try:
        at = WHO.stat().st_mtime
    except OSError:
        return None
    if at != _who["at"]:
        try:
            _who.update(at=at, all=json.loads(WHO.read_text(encoding="utf-8")), fits={})
        except Exception as e:
            print(f"  can't read {WHO.name}: {e}")
            _who.update(at=at, all={}, fits={})
    h = _who["all"].get(vid)
    if not h:
        return None
    f = DATA / f"{vid}.json"
    try:
        key = (vid, f.stat().st_mtime)
        if key not in _who["fits"]:
            _who["fits"][key] = h["text"] == fingerprint(json.loads(f.read_text(encoding="utf-8"))["segments"])
        return h if _who["fits"][key] else None
    except Exception:
        return None


def by_hint(d, r, h):
    """Put the people of a hint in. A voice is whoever's lines it mostly says; where the hint says who's talking, that
    wins over the voice. Returns how much of those lines the voices alone would have put on the right person."""
    ws = words_of(d["segments"], d.get("duration"))
    at = {(w.line, w.word): i for i, w in enumerate(ws)}
    first, real = {}, collections.Counter(w.line for w in ws if w.norm)
    for i, w in enumerate(ws):
        first.setdefault(w.line, i)
    end = {line: next((first[n] for n in range(line + 1, len(d["segments"])) if n in first), len(ws)) for line in first}
    whose = {line: p for p, a, b in h["says"] for line in range(a, b + 1)}
    only = {line: p for a, b, p in h.get("only") or [] for line in range(a, b + 1)}
    group = next((n for n, p in enumerate(h["people"]) if p.get("rest")), None)      # who everyone else is
    starts = [at[line, word] for _, line, word, _ in r["turns"]] + [len(ws)]
    said = [collections.Counter() for _ in r["people"]]
    for (v, *_), a, b in zip(r["turns"], starts, starts[1:]):
        said[v].update(whose[w.line] for w in ws[a:b] if w.norm and w.line in whose)
    voice = []                                    # the person each voice is, or None
    for c in said:
        p, n = c.most_common(1)[0] if c else (None, 0)
        voice.append(p if n >= 8 and n >= 0.6 * sum(c.values()) else None)

    def by_voice(v, line):
        if line in only:                          # nobody but the first of the people and this one
            return 0 if voice[v] == 0 else only[line]
        return voice[v] if voice[v] is not None else group if group is not None else ("voice", v)
    who, right = [None] * len(ws), 0
    for (v, line, *_), a, b in zip(r["turns"], starts, starts[1:]):
        p = by_voice(v, line)
        right += sum(1 for w in ws[a:b] if w.norm and whose.get(w.line) == by_voice(v, w.line))
        sure = [n for n in range(line, ws[b - 1].line + 1)      # known lines with all their words in this turn; a few
                if n in whose and n in first and a <= first[n] and end[n] <= b and (real[n] >= 6 or whose[n] == p)]
        c = collections.Counter()                 # words may well be someone else's "yeah", which only the voice tells
        for n in sure:
            c[whose[n]] += real[n]
        if c:
            p = c.most_common(1)[0][0]
        who[a:b] = [p] * (b - a)
        for n in sure:
            who[first[n]:end[n]] = [whose[n]] * (end[n] - first[n])
    when, turns, people, seat = {i: t for i, (*_, t) in zip(starts, r["turns"])}, [], [], {}
    heard = [r["people"][v]["voices"] for (v, *_), a, b in zip(r["turns"], starts, starts[1:]) for _ in range(b - a)]
    for i, p in enumerate(who):
        if p not in seat:
            seat[p] = len(people)
            q = h["people"][p] if isinstance(p, int) else {}
            people.append({"name": q.get("name", ""), "role": q.get("role") or "other", "from": q.get("from", ""),
                           "why": q.get("why", ""), "voices": [], "words": 0})
        people[seat[p]]["voices"] += [x for x in heard[i] if x not in people[seat[p]]["voices"]]
        if not turns or turns[-1][0] != seat[p]:
            t = max(when.get(i, ws[i].t), turns[-1][3] if turns else 0.0)
            turns.append([seat[p], ws[i].line, ws[i].word, round(t, 1)])
    r.update(people=people, turns=turns)
    r.pop("names", None)
    _count(r, ws)
    known = sum(real[n] for n in whose if n in real)
    return right / known if known else 0.0


# ---------------------------------------------------------------- one video
def result(vid):
    try:
        return json.loads((SP_DIR / f"{vid}.json").read_text(encoding="utf-8"))
    except Exception:
        return None


def outdated(vid):
    """Was the transcript fetched again since its speakers were worked out? (Then its lines may have moved.)"""
    r = result(vid)
    try:
        return bool(r and r.get("text")) and r["text"] != fingerprint(json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8"))["segments"])
    except Exception:
        return False


def _save(vid, out):
    excerpt._write(SP_DIR / f"{vid}.json", json.dumps(out, ensure_ascii=False, separators=(",", ":")))
    return out


def _heard(vid):
    try:
        with gzip.open(HEARD / f"{vid}.json.gz", "rt", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _keep_heard(vid, got):
    HEARD.mkdir(parents=True, exist_ok=True)
    tmp = HEARD / f"{vid}.json.gz.tmp"
    with gzip.open(tmp, "wt", encoding="utf-8") as f:
        json.dump(got, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, HEARD / f"{vid}.json.gz")


def _one(vid, why, **more):
    return _save(vid, {"made": excerpt._now(), "v": VERSION, "one": True, "why": why, **more})


def lay_out(d, got):
    """AssemblyAI's words onto the transcript's: what's saved before anyone has a name (each voice a person)."""
    segs = d["segments"]
    ws, heard = words_of(segs, d.get("duration")), got["words"]
    match = align(ws, heard)
    real = [i for i, w in enumerate(ws) if w.norm]
    share = sum(match[i] is not None for i in real) / max(1, len(real))
    if share < 0.5:
        raise ValueError(f"only {share:.0%} of the transcript's words are what AssemblyAI heard")
    turns = turns_of(ws, voice_of_each(ws, heard, match), heard, match)
    voices = list(dict.fromkeys(v for v, _ in turns))      # in the order they're first heard

    def when(i, end):
        """When the words from i on really start: AssemblyAI's time for the first one it shares with us."""
        k = next((k for k in range(i, min(i + 4, end)) if match[k] is not None), None)
        return ws[i].t if k is None else max(0.0, heard[match[k]][0] - 0.3 * (k - i))
    times = [when(i, end) for (_, i), end in zip(turns, [i for _, i in turns[1:]] + [len(ws)])]
    for k in range(1, len(times)):
        times[k] = max(times[k], times[k - 1])
    out = {"made": excerpt._now(), "v": VERSION, "text": fingerprint(segs), "model": got.get("model", ""),
           "seconds": round(got.get("seconds") or 0), "matched": round(share, 3),
           "people": [{"name": "", "role": "other", "from": "", "why": "", "voices": [v], "words": 0} for v in voices],
           "turns": [[voices.index(v), ws[i].line, ws[i].word, round(t, 1)] for (v, i), t in zip(turns, times)]}
    return _count(out, ws)


def _count(r, ws):
    """Fill in how many words each person says."""
    at = {(w.line, w.word): i for i, w in enumerate(ws)}
    starts = [at[line, word] for _, line, word, _ in r["turns"]]
    for p in r["people"]:
        p["words"] = 0
    for (p, *_), a, b in zip(r["turns"], starts, starts[1:] + [len(ws)]):
        r["people"][p]["words"] += sum(1 for w in ws[a:b] if w.norm)
    return r


def alone(r):
    """Does only one person really talk?"""
    words = sorted((p["words"] for p in r["people"]), reverse=True)
    return len(words) < 2 or words[1] < MIN_TALK or words[1] < MIN_SHARE * sum(words)


def give_names(d, r, key, model):
    """Ask who's who and put the names in. Returns the cost."""
    ws = words_of(d["segments"], d.get("duration"))
    at = {(w.line, w.word): i for i, w in enumerate(ws)}
    voice = [p["voices"][0] for p in r["people"]]
    names, cost = names_for(d, spoken(d, ws, [[voice[p], at[line, word]] for p, line, word, _ in r["turns"]]), key, model)
    for p, v in zip(r["people"], voice):
        p.update({k: names[v][k] for k in ("name", "role", "from", "why")})
    _join_same(d, r, {v: names[v]["same"] for v in voice if names[v]["same"]})
    r.pop("names", None)
    return cost


def _join_same(d, r, same={}):
    """Voices with the same name are one person, and so are those Claude says are (same: {voice: voice}), unless
    they have different names."""
    def one(p, q):
        if p["name"] and q["name"]:
            return _plain(p["name"]) == _plain(q["name"])
        return any(same.get(v) in q["voices"] for v in p["voices"]) or any(same.get(v) in p["voices"] for v in q["voices"])
    people, seat = [], []
    for p in r["people"]:
        k = next((k for k, q in enumerate(people) if one(p, q)), None)
        if k is None:
            people.append(p)
            k = len(people) - 1
        else:
            keep = people[k] if people[k]["name"] or not p["name"] else p          # the one with a name
            people[k] = dict(keep, voices=people[k]["voices"] + p["voices"])
        seat.append(k)
    turns = []
    for p, *rest in r["turns"]:
        if not turns or turns[-1][0] != seat[p]:
            turns.append([seat[p], *rest])
    r.update(people=people, turns=turns)
    return _count(r, words_of(d["segments"], d.get("duration")))


def make(vid, log=print, force=False, fresh=False):
    """Work out one video's speakers and save them. force: don't ask Claude first whether it's a conversation.
    fresh: listen again even if AssemblyAI's answer from last time is still here. Returns what was saved."""
    st, h = settings(), hint(vid)
    if not (st["audio"] and (st["claude"] or h)):
        raise RuntimeError("needs ASSEMBLYAI_API_KEY and ANTHROPIC_API_KEY")
    d = json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8"))
    if sum(len(split(s["text"])) for s in d["segments"]) < MIN_WORDS:
        return _one(vid, "too short")
    got = None if fresh else _heard(vid)
    seconds = float(d.get("duration") or d["segments"][-1]["start"] + 10)
    if got is None:
        asked = (HEARD / f"{vid}.job").exists()      # already paid for: a restart came in between
        if not asked and spent() >= st["budget"]:
            raise BudgetUsed(f"this month's ${st['budget']:.2f} is used up")
        if not (force or asked or h):
            try:
                n, why, cost = people_in(d, st["claude"])
            except excerpt.AnswerProblem as e:
                _charge("claude", e.cost)
                raise
            _charge("claude", cost)
            if n < 2:
                log(f"  {vid}: one person talks ({why})")
                return _one(vid, why)
            log(f"  {vid}: looks like {n} people ({why})")
        est = seconds / 3600 * PRICE
        if not asked and spent() + est > st["budget"] + 1e-9:
            raise BudgetUsed(f"{vid} would cost ${est:.2f}, and ${spent():.2f} of this month's ${st['budget']:.2f} is used")
        try:
            got = listen(vid, log)
        finally:
            correct.drop_audio(vid)              # audio isn't kept
        seconds = got["seconds"] or seconds
        _charge("assemblyai", seconds / 3600 * PRICE, seconds)
        _keep_heard(vid, got)
    out = lay_out(d, got)
    if h:
        _hinted(d, out, h)
    elif not alone(out):
        _named(d, out, st)
    if alone(out):
        out = _one(vid, "only one voice really talks", seconds=out["seconds"], model=out["model"])
    else:
        _save(vid, out)
    log(f"  {vid}: " + (out["why"] if out.get("one") else describe(out))
        + f"   (${spent():.2f} of ${st['budget']:.2f} this month)")
    return out


def _hinted(d, r, h):
    """by_hint(), but voices that don't fit what's known to be said by whom are worse than no tab at all."""
    n, fit = len(r["people"]), by_hint(d, r, h)
    r["fit"] = round(fit, 3)
    if alone(r) or fit < MIN_FIT:
        raise ValueError(f"the voices don't fit who's known to say what: {n} heard, {fit:.0%} of those lines on the "
                         "right person")


def _named(d, r, st):
    """give_names(), but a failure only means asking again later: the voices are paid for, so they're kept."""
    r["names"] = "pending"
    try:
        _charge("claude", give_names(d, r, st["claude"], st["model"]))
    except Exception as e:
        if getattr(e, "cost", 0):
            _charge("claude", e.cost)
        print(f"  {d['id']}: couldn't ask who's who, trying again later: {str(e)[:200]}")


def names_again(vid, log=print):
    """Ask who's who for a video whose voices are already told apart."""
    r, st = result(vid), settings()
    d = json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8"))
    if not r or not r.get("people") or r.get("text") != fingerprint(d["segments"]):
        raise ValueError(f"{vid} has no speakers to name")
    r["made"], h = excerpt._now(), hint(vid)
    if h:
        _hinted(d, r, h)
    else:
        _named(d, r, st)
    _save(vid, r)
    log(f"  {vid}: {describe(r)}")
    return r


def rename(vid, names):
    """Names given by hand: {person's number (from 1): name}; an empty name goes back to "Speaker 2". The server
    leaves this video's speakers alone from then on."""
    r = result(vid)
    d = json.loads((DATA / f"{vid}.json").read_text(encoding="utf-8"))
    if not r or not r.get("people") or r.get("text") != fingerprint(d["segments"]):
        raise ValueError(f"{vid} has no speakers yet")
    for n, name in names.items():
        if not 1 <= n <= len(r["people"]):
            raise ValueError(f"{vid} has {len(r['people'])} speakers, so there's no number {n}")
        name = " ".join(name.split())
        r["people"][n - 1].update(name=name, why="", **{"from": "hand" if name else ""})
        if not name:
            r["people"][n - 1]["role"] = "other"
    r.pop("names", None)
    r["by"] = "hand"
    return _save(vid, _join_same(d, r))


def hide(vid):
    """No Speakers tab for this video (its voices came out wrong, say)."""
    return _one(vid, "hidden by hand", by="hand")


# ---------------------------------------------------------------- for the page
_TITLES = {"dr", "prof", "professor", "mr", "mrs", "ms", "miss", "sir", "dame", "lord", "lady", "rev", "reverend",
           "president", "senator", "judge", "captain", "coach", "chef", "father", "pastor", "rabbi", "king", "queen",
           "prince", "princess", "saint"}


def labels(people):
    """[(name in full, name in the margin)]: the first name when that's enough, "Host" or "Speaker 2" without one."""
    roles = collections.Counter(p["role"] for p in people if not p["name"] and p.get("role", "other") != "other")
    nth, out, firsts = collections.Counter(), [], collections.Counter()

    def first(name):
        ws = name.split()
        if ws[-1][0].islower():                  # not a name but a description: "Several people"
            return name
        while len(ws) > 1 and ws[0].rstrip(".").lower() in _TITLES:
            ws = ws[1:]
        return name if ws[0].endswith(".") or len(ws[0]) < 2 else ws[0]
    for p in people:
        if p["name"]:
            firsts[first(p["name"]).lower()] += 1
    for n, p in enumerate(people, 1):
        if p["name"]:
            f = first(p["name"])
            out.append((p["name"], p["name"] if firsts[f.lower()] > 1 else f))
            continue
        role = p.get("role", "other")
        label = f"Speaker {n}"
        if role != "other":
            nth[role] += 1
            label = role.capitalize() + (f" {nth[role]}" if roles[role] > 1 else "")
        out.append((label, label))
    return out


def describe(r):
    total = sum(p["words"] for p in r["people"]) or 1
    return ", ".join(f"{full} {p['words'] / total:.0%}" for (full, _), p in zip(labels(r["people"]), r["people"])) \
        + f"; {len(r['turns'])} turns"


def show(vid, d, turns=12):
    """What's saved for a video, for the command line."""
    r = result(vid)
    if not r or not r.get("people"):
        yield f"{vid}: " + ("not looked at yet" if not r else r.get("failed") and f"failed: {r['failed']}" or f"no Speakers tab ({r.get('why')})")
        return
    yield f"{vid}: {describe(r)}; {r.get('matched', 0):.0%} of the words matched, {r.get('model')}"
    if r.get("text") != fingerprint(d["segments"]):
        yield "  (made from an older version of this transcript, so it isn't shown: run it again)"
        return
    names = labels(r["people"])
    for n, (p, (full, _)) in enumerate(zip(r["people"], names), 1):
        yield f"  {n}. {full}" + (f"  (from the {p['from']}: {p['why']})" if p["from"] not in ("", "hand") else "  (named by hand)" if p["from"] else "")
    ws = words_of(d["segments"], d.get("duration"))
    at = {(w.line, w.word): i for i, w in enumerate(ws)}
    said = spoken(d, ws, [[p, at[line, word]] for p, line, word, _ in r["turns"]])
    for (p, _, text), (*_, t) in list(zip(said, r["turns"]))[:turns]:
        yield f"  {_clock(t):>7}  {names[p][1]}: {text if len(text) < 110 else text[:107] + '...'}"


def page_data(vid, d=None):
    """What the page needs: {"people": [[full name, margin name, words]], "turns": [person, line, word, seconds, ...]}
    (one flat list; "read" when nobody listened to the audio for it), or None when there's nothing to show: one
    speaker, not worked out yet, or a transcript that was fetched again since."""
    r = result(vid)
    if not r or not r.get("people") or len(r["people"]) < 2:
        return None
    if d is not None and r.get("text") != fingerprint(d["segments"]):
        return None
    out = {"people": [[full, short, p["words"]] for (full, short), p in zip(labels(r["people"]), r["people"])],
           "turns": [x for t in r["turns"] for x in t]}
    if r.get("how") == "read":                   # worked out from the words alone, without the audio: the page says so
        out["read"] = 1
    return out


def page_json(vid, d):
    return json.dumps(page_data(vid, d), ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")


# ---------------------------------------------------------------- in the background
class Worker:
    """New videos as soon as their word check is over (the audio is still here then); then older ones, the
    most-viewed first, at most YOUSNR_SPEAKERS_PER_HOUR paid ones an hour. While Claude refuses to answer (out of
    credit, say), only the videos that don't need it: see hint()."""

    def __init__(self, on_done, views=None):
        self.on_done, self.views = on_done, views or (lambda: {})
        self.wake, self.lock, self.urgent, self.busy = threading.Event(), threading.Lock(), [], None
        self.paused_until, self.claude_until, self.last_paid, self.again = 0.0, 0.0, 0.0, {}

    def start(self):
        correct.KEEP_AUDIO = self.wants
        threading.Thread(target=self._loop, daemon=True).start()
        return self

    def wants(self, vid):
        """Should the word check leave its audio for this? (Asked when it's done with it.)"""
        if vid == self.busy:
            return True
        return enabled() and time.time() >= self.paused_until and result(vid) is None and self._can_name(vid)

    def _can_name(self, vid):
        return time.time() >= self.claude_until or hint(vid) is not None

    def now(self, vid):
        with self.lock:
            if vid not in self.urgent:
                self.urgent.append(vid)
        self.wake.set()

    def _sleep(self, seconds):
        self.wake.wait(seconds)
        self.wake.clear()

    def _open(self, vid):
        """Is there something to do for this video?"""
        if time.time() < self.again.get(vid, 0):
            return False
        r = result(vid)
        if r is None:
            return self._can_name(vid)
        if r.get("by") == "hand":
            return False
        age = time.time() - excerpt._when(r)
        if r.get("failed"):
            return age > RETRY_FAILED and self._can_name(vid)
        return r.get("names") == "pending" and (hint(vid) is not None or age > RETRY_NAMES and self._can_name(vid))

    def todo(self):
        views, out = self.views(), []
        for f in DATA.glob("*.json"):
            if ID_RE.match(f.stem) and time.time() - f.stat().st_mtime > excerpt.FRESH and self._open(f.stem):
                out.append((-views.get(f.stem, 0), -f.stat().st_mtime, f.stem))
        return [v for *_, v in sorted(out)]

    def _next(self):
        with self.lock:
            while self.urgent:
                vid = self.urgent.pop(0)
                if (DATA / f"{vid}.json").exists() and (self._open(vid) or outdated(vid)):
                    return vid, True
        if time.time() - self.last_paid < 3600 / settings()["per_hour"]:
            return None, False
        return next(iter(self.todo()), None), False

    def _loop(self):
        self._sleep(90)                          # let the server settle first
        correct.drop_audio(older_than=6 * 3600)  # left behind by a restart
        while True:
            if not enabled() or time.time() < self.paused_until or "assemblyai" not in correct.available():
                self._sleep(300)
                continue
            vid, urgent, before = None, False, spent()
            try:
                vid, urgent = self._next()
                if vid:
                    self.busy = vid
                    self.one(vid, urgent)
            except BudgetUsed as e:
                print(f"  speakers paused: {e}")
                self.paused_until = time.time() + 6 * 3600
            except Exception as e:
                self.failed(vid, e)
            finally:
                self.busy = None
                if vid:
                    correct.drop_audio(vid)
            if spent() - before > 0.005 and not urgent:
                self.last_paid = time.time()
            self._sleep(5 if vid else 60)

    def one(self, vid, urgent=False):
        again = (result(vid) or {}).get("names") == "pending"
        r = names_again(vid) if again else make(vid)
        nameless = r.get("names") == "pending"
        if nameless:                             # Claude couldn't be asked: leave it alone for a while
            self.claude_until = time.time() + RETRY_NAMES
        if r.get("people") and not (again and nameless):      # there's something new to show
            self.on_done(vid, urgent)
        return r

    def failed(self, vid, e):
        msg, now = str(e), time.time()
        print(f"  speakers for {vid} failed: {e.__class__.__name__}: {msg[:300]}")
        if "Claude API HTTP 4" in msg and "HTTP 429" not in msg and "too long" not in msg:
            self.claude_until = now + RETRY_NAMES          # its key, credit or model: the same for every video that needs it
            excerpt._set_paused("refused", excerpt._api_message(msg))
        elif correct.OUT_OF_CREDITS.search(msg):
            self.paused_until = now + correct.RETRY_OUT
        elif re.search(r"HTTP 40[13]\b", msg):
            self.paused_until = now + 3600                 # AssemblyAI's key: the same for every video
        elif isinstance(e, correct.BotCheck):              # YouTube's bot check: about our address, so all of it waits
            self.paused_until, self.again[vid] = now + 1200, now + 3600
        elif isinstance(e, OSError) or re.search(r"HTTP (429|5\d\d)|timed? ?out|Connection", msg):
            self.again[vid] = now + 3600                   # the network, or a service having a moment
        elif vid:
            _save(vid, {"made": excerpt._now(), "v": VERSION, "failed": msg[:300]})
