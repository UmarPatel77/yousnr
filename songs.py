"""When is a song playing? Listens to the sound itself (not the words), with a small model that runs here for free.

Catch me up (catchup.py) uses it: speech-to-text writes out the lyrics of whatever a streamer plays, and those aren't
what was said. An hour of sound takes about 10 seconds on one processor core.

A stretch counts as a song when there's music and hardly any talking, or when someone's singing or rapping over it,
for 15 seconds or more. Talking over music is talking. When in doubt it's talking: a lyric left in does less harm than
words someone paid for left out."""
import re
import subprocess
from pathlib import Path

import correct

MODEL = Path(__file__).resolve().parent / "models" / "yamnet.tflite"
FRAME = 15600                                   # samples the model hears at once, at 16,000 a second
STEP = FRAME / 16000                            # seconds
TALK, SING, MUSIC = range(0, 4), range(24, 32), range(132, 277)       # its classes; SING has rapping and chanting
AROUND = 4                                      # steps either side that a step is judged with: about 9 seconds in all
GAP, SHORTEST = 6.0, 15.0                       # seconds


def listen(path):
    """[(talking, singing, music)] for each STEP of the sound, 0 to 1."""
    import numpy as np
    from ai_edge_litert.interpreter import Interpreter
    m = Interpreter(str(MODEL), num_threads=1)
    m.allocate_tensors()
    i, o = m.get_input_details()[0], m.get_output_details()[0]
    p = subprocess.Popen([correct.ffmpeg(), "-loglevel", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
                         stdout=subprocess.PIPE)
    out = []
    try:
        while True:
            b = p.stdout.read(FRAME * 4)
            if len(b) < FRAME * 4:
                break
            m.set_tensor(i["index"], np.frombuffer(b, dtype=np.float32).reshape(i["shape"]))
            m.invoke()
            s = m.get_tensor(o["index"])[0]
            out.append(tuple(round(float(s[c.start:c.stop].max()), 3) for c in (TALK, SING, MUSIC)))
    finally:
        p.stdout.close()
        p.wait(30)
    return out


def _mid(xs):
    return sorted(xs)[len(xs) // 2]


def spans(heard):
    """[[from, to], ...] in seconds: where a song is playing."""
    out = []
    for n in range(len(heard)):
        near = heard[max(0, n - AROUND):n + AROUND + 1]
        talk, sing, music = (_mid([h[k] for h in near]) for k in range(3))
        if music >= .5 and talk <= .1 or sing >= .15 and music >= .4 and talk <= .6:
            a, b = n * STEP, (n + 1) * STEP
            if out and a - out[-1][1] <= GAP:
                out[-1][1] = b
            else:
                out.append([a, b])
    return [[round(a, 1), round(b, 1)] for a, b in out if b - a >= SHORTEST]


def without(words, songs):
    """(the words that aren't in a song, how many were in each song). words: [(seconds, word)]."""
    kept, cut = [], [0] * len(songs)
    for w in words:
        n = next((n for n, (a, b) in enumerate(songs) if a <= w[0] < b), None)
        if n is None:
            kept.append(w)
        else:
            cut[n] += 1
    return kept, cut


def label(a, b, sung):
    s = round(b - a)
    long = f"{s // 60} min" + (f" {s % 60} s" if s % 60 and s < 600 else "") if s >= 60 else f"{s} s"
    return f"♪ {'Song' if sung else 'Music'} playing, {long}"


MARK = re.compile(r"^♪ (Song|Music) playing")
