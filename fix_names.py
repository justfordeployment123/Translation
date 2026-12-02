"""Make every dialogue line say its speaker's name clearly, followed by a pause, so a listener hears who speaks.

A line such as «عمار: شیخ! ...» is recorded in one piece. Usually ElevenLabs reads the name and pauses; sometimes it
skips the name or runs it into the line. This script looks at the audio of each such line:

- name, then a pause: the pause is made --pause seconds long, so a change of speaker always sounds the same, and
  the name's highlighting is moved to where the name is spoken;
- name run into the line: it is replaced by a clean recording of the name, then the pause;
- name skipped: the clean recording of the name and the pause are put in front of the line.
ElevenLabs often skips the name and pauses after the first word instead («عمار: شیخ! ...» read as «شیخ! ...»), which
looks just like a name and a pause. So each name is recorded once on its own (cache/names/, a few characters per
name) and the start of every line is compared with it: the same voice says a name much the same way each time.
The clean recording put in front of a line is cut from a line of the book that says the name (it sounds more
natural), or is the recording of the name on its own when no line does.

Usage (needs lameenc and numpy: python3 -m venv .venv && .venv/bin/pip install lameenc numpy):
    .venv/bin/python fix_names.py <tag> <first> <last> [--pause 0.6] [--dry-run]
    .venv/bin/python fix_names.py hk 17 564 --dry-run      # what would change

The original files are kept in out/page_NNN_<tag>/orig/ and every run starts again from them, so the script can
be run again (with another --pause, or after more pages are recorded) as often as needed.
"""
import argparse
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import wave
from array import array
from pathlib import Path

import lameenc
import numpy as np

from make_sample import data_uri, load_env, mp3_seconds, render_player, spread_collapsed, synthesize

ROOT = Path(__file__).parent
RATE = 44_100
STEP = RATE // 50  # loudness is measured in 20 ms steps
QUIET = 300  # mean loudness below which a step counts as silence
NAMES = ROOT / "cache" / "names"  # each name recorded on its own, once
HOP, WIN = 441, 1024  # sound is compared in 23 ms windows every 10 ms
SAID = 30  # match score (lower is closer) under which a sound counts as the name: measured on this book, a line
           # that says its name scores under 29, a line that skips it over 31
# words that make "...:" a reported saying ("رسول اللہ ﷺ نے فرمایا:") rather than a speaker's name
NOT_NAMES = ("فرمایا", "فرماتے", "کہا", "کہتے", "ارشاد", "مروی", "روایت", "ہے", "ہیں", "تھا", "says", "said", "asked", "replied", "(")


def name_words(words):
    """How many words the speaker's name at the start of a line takes, its colon included ("عمار:" -> 1,
    "ابو جمعہ:" -> 2), or 0 when the line does not start with a name."""
    for k, w in enumerate(words[:3]):
        if w["w"].endswith(":"):
            name = " ".join(x["w"] for x in words[:k + 1])
            return 0 if any(n in name for n in NOT_NAMES) or k + 1 == len(words) else k + 1
    return 0


def expected_length(label, lang):
    """About how long a name takes to say, from its letters (measured on this book's recordings)."""
    letters = len(label.replace(":", "").replace(" ", ""))
    return 0.25 + 0.05 * letters if lang == "ur" else 0.2 + 0.045 * letters


def decode(mp3):
    """The MP3's samples (16-bit mono at 44.1 kHz), decoded with macOS afconvert."""
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "a.wav"
        subprocess.run(["afconvert", str(mp3), "-o", str(wav), "-f", "WAVE", "-d", f"LEI16@{RATE}", "-c", "1"], check=True)
        with wave.open(str(wav)) as w:
            return array("h", w.readframes(w.getnframes()))


def encode(samples):
    enc = lameenc.Encoder()
    enc.set_bit_rate(128)
    enc.set_in_sample_rate(RATE)
    enc.set_channels(1)
    enc.set_quality(2)
    return enc.encode(samples.tobytes()) + enc.flush()


def silence(seconds):
    return array("h", bytes(2 * int(seconds * RATE)))


def first_burst(samples, min_pause=0.25):
    """(start, end) in samples of the first stretch of speech that is followed by at least min_pause seconds of
    silence within the first 3 seconds, and the length of that silence; None when there is no such pause."""
    loud = [sum(abs(x) for x in samples[i:i + STEP]) // STEP > QUIET for i in range(0, min(len(samples), 3 * RATE), STEP)]
    if True not in loud:
        return None
    on = i = loud.index(True)
    while i < len(loud):
        if loud[i]:
            i += 1
            continue
        j = i
        while j < len(loud) and not loud[j]:
            j += 1
        if (j - i) * STEP >= min_pause * RATE and j < len(loud):
            return on * STEP, i * STEP, (j - i) * STEP
        i = j
    return None


def onset(samples):
    """Where speech starts (10 ms early), in samples."""
    x = np.abs(np.frombuffer(samples, dtype=np.int16).astype(np.int32))
    step = RATE // 100
    for i in range(0, len(x) - step, step):
        if x[i:i + step].mean() > QUIET:
            return max(0, i - step)
    return 0


_EDGES = (np.geomspace(100, 8000, 27) / (RATE / WIN)).astype(int)
_DCT = np.cos(np.pi / 26 * (np.arange(26)[None, :] + 0.5) * np.arange(1, 14)[:, None])


def features(samples):
    """Cepstral coefficients and loudness of each 10 ms step: what a voice sounds like, not how loud it is."""
    x = np.frombuffer(samples, dtype=np.int16).astype(np.float32) / 32768
    if len(x) < WIN:
        x = np.pad(x, (0, WIN - len(x)))
    frames = np.stack([x[i * HOP:i * HOP + WIN] for i in range(1 + (len(x) - WIN) // HOP)]) * np.hanning(WIN)
    power = np.abs(np.fft.rfft(frames, axis=1)) ** 2
    bands = np.stack([power[:, a:max(b, a + 1)].sum(1) for a, b in zip(_EDGES[:-1], _EDGES[1:])], 1)
    return np.hstack([np.log(bands + 1e-7) @ _DCT.T, 2 * np.log(power.sum(1) + 1e-7)[:, None]])


def match(name, speech):
    """How closely the start of speech sounds like name (dynamic time warping, both from their start, the end in
    speech free): (mean distance per step, steps of speech the name takes)."""
    n, m = len(name), len(speech)
    d = np.sqrt(((name[:, None, :] - speech[None, :, :]) ** 2).sum(-1))
    total, length = np.full((n + 1, m + 1), np.inf), np.zeros((n + 1, m + 1))
    total[0, 0] = 0
    for i in range(1, n + 1):
        for j in range(max(1, i // 2), min(m, 2 * i) + 1):
            options = ((total[i - 1, j - 1], length[i - 1, j - 1]), (total[i - 1, j], length[i - 1, j]), (total[i, j - 1], length[i, j - 1]))
            best = min(options, key=lambda o: o[0] / (o[1] + 1))
            total[i, j], length[i, j] = best[0] + d[i - 1, j - 1], best[1] + 1
    mean = total[n, 1:] / np.maximum(length[n, 1:], 1)
    j = int(np.argmin(mean))
    return float(mean[j]), j + 1


def said_alone(label, lang):
    """The name recorded on its own in the book's voice ("عمار۔"), trimmed to the speech. It is recorded once and
    kept in cache/names/, so it is the one recording of a name that is certain to say that name."""
    mp3 = NAMES / lang / (label.rstrip(":").replace("/", "-") + ".mp3")
    if not mp3.exists():
        load_env()
        api_key = os.environ.get("ELEVENLABS_API_KEY") or sys.exit("ELEVENLABS_API_KEY is missing")
        # the same voices as make_sample.py: Urdu's own, and the fallback voice for English
        voice = (os.environ.get("ELEVENLABS_VOICE_UR") if lang == "ur" else None) or os.environ.get("ELEVENLABS_VOICE_ID")
        stop = "." if lang == "en" else "۔"
        for text in (label.rstrip(":") + stop, label, label.rstrip(":") + stop + " " + label.rstrip(":") + stop):
            audio, _ = synthesize(text, lang, voice, api_key, "eleven_v3")
            if len(audio) > 2000:  # a very short text («اول۔») can come back empty
                break
        else:
            sys.exit(f"ElevenLabs returned no audio for the name {label}")
        mp3.parent.mkdir(parents=True, exist_ok=True)
        mp3.write_bytes(audio)
    x = decode(mp3)
    # speech is two loud steps in a row, so a click at the start does not count
    loud = [sum(abs(v) for v in x[i:i + STEP]) // STEP > QUIET for i in range(0, len(x) - STEP, STEP)]
    held = [i for i in range(len(loud) - 1) if loud[i] and loud[i + 1]]
    if not held:
        return fade(x)
    return fade(fade(x[max(0, held[0] * STEP - RATE // 50):(held[-1] + 2) * STEP + RATE // 50]), out=True)


def references(found, lang):
    """For each name: its recording on its own, and up to 5 lines of the book whose first sound, before the pause,
    is that name: {label: {"alone": features, "natural": [(line, features)], "clip": samples to put in front}}."""
    refs = {}
    for label in {l["label"] for l in found}:
        try:
            alone = said_alone(label, lang)
        except SystemExit as e:  # e.g. no credits left: this name's lines wait for the next run
            print(f"  {label} could not be recorded on its own ({str(e)[:80]}); its lines are left as they are for now")
            continue
        heard = features(alone[onset(alone):])
        natural = []
        for l in found:
            if l["label"] != label or not is_clear(l):
                continue
            start, end, _ = l["burst"]
            clip = l["samples"][max(0, start - RATE // 50):end + RATE // 50]
            f = features(clip[onset(clip):])
            score = max(match(heard, f)[0], match(f, heard)[0])
            if score <= SAID:
                natural.append((score, l, fade(fade(clip), out=True), f))
        natural.sort(key=lambda n: n[0])
        refs[label] = {"alone": heard, "natural": [(n[1], n[3]) for n in natural[:5]],
                       "clip": natural[0][2] if natural else alone,
                       "from": f"{natural[0][1]['folder'].name}/{natural[0][1]['file']}" if natural else "alone"}
    return refs


def check(line, refs):
    """Whether the line says its name: line["kind"] becomes "paused" (name, then a pause), "rushed" (name run into
    the line; line["cut"] is where the line itself starts) or "missing"."""
    ref, x = refs[line["label"]], line["samples"]
    if is_clear(line):  # the first sound before the pause: the name, or the line's first word?
        start, end, _ = line["burst"]
        clip = x[max(0, start - RATE // 50):end + RATE // 50]
        f = features(clip[onset(clip):])
        line["score"] = max(match(ref["alone"], f)[0], match(f, ref["alone"])[0])
        if line["score"] <= SAID:
            line["kind"] = "paused"
            return
    start = onset(x)
    speech = features(x[start:start + int(2.5 * RATE)])
    score, steps = min([match(ref["alone"], speech)] + [match(f, speech) for l, f in ref["natural"] if l is not line])
    line["score"] = score
    if score <= SAID:
        line["kind"] = "rushed"
        # cut at the quietest 5 ms within 60 ms of where the name ends
        end, step, reach = start + steps * HOP, RATE // 200, int(0.06 * RATE)
        loud = {i: sum(abs(v) for v in x[i:i + step]) for i in range(max(start, end - reach), min(len(x) - step, end + reach), step)}
        line["cut"] = min(loud, key=loud.get) if loud else end
        if speech_start(x[line["cut"]:]) is None:  # nothing said after the name («حسن: کیسے؟» said as one sound):
            line["kind"] = "missing"              # keep all of it rather than lose a word
    else:
        line["kind"] = "missing"


def speech_start(samples):
    """Where speech starts (two loud 20 ms steps in a row, so a click does not count), in samples; None if never."""
    loud = [sum(abs(v) for v in samples[i:i + STEP]) // STEP > QUIET for i in range(0, len(samples) - STEP, STEP)]
    return next((i * STEP for i in range(len(loud) - 1) if loud[i] and loud[i + 1]), None)


def with_name(line, clip, speech, words, cut, pause):
    """0.1 s of silence, the clean recording of the name, the pause, then speech from sample `cut` on (its words
    timed from the start of speech); the samples and the words with their timings."""
    lead, k = silence(0.1), line["k"]
    begins = speech_start(speech[cut:])  # silence already there (a click is not speech) would lengthen the pause
    cut += max(0, begins - RATE // 20) if begins else 0
    offset = (len(lead) + len(clip)) / RATE + pause
    n = len(clip) / RATE / k
    named = [{**w, "s": round(len(lead) / RATE + i * n, 3), "e": round(len(lead) / RATE + (i + 1) * n, 3)} for i, w in enumerate(line["words"][:k])]
    named[0]["s"] = 0  # clicking the name plays the line from its very start, the name included
    rest, last = [], offset
    for w in words:
        s = max(w["s"] - cut / RATE + offset, last)
        e = max(w["e"] - cut / RATE + offset, s + 0.04)
        rest.append({**w, "s": round(s, 3), "e": round(e, 3)})
        last = s + 0.02
    return lead + clip + silence(pause) + fade(speech[cut:]), named + rest


def fade(samples, out=False, ms=10):
    n = min(len(samples), RATE * ms // 1000)
    for i in range(n):
        j = len(samples) - 1 - i if out else i
        samples[j] = int(samples[j] * i / n)
    return samples


def lines(tag):
    """Every recorded dialogue line of out/page_*_<tag> (headings left out), with its original audio:
    {folder, file, words, k (name words), label, samples, burst}."""
    for folder in sorted((ROOT / "out").glob(f"page_*_{tag}")):
        if not (folder / "sync.json").exists():  # a page still being recorded
            continue
        sync = json.loads((folder / "sync.json").read_text(encoding="utf-8"))
        for seg in sync["segments"]:
            if "audio" not in seg or seg.get("style") == "h" or seg["lang"] not in ("ur", "en"):  # Arabic «قَالَ ...:» is no label
                continue
            file = seg["audio"].replace(".mp3", ".json")
            source = folder / "orig" if (folder / "orig" / file).exists() else folder
            data = json.loads((source / file).read_text(encoding="utf-8"))
            if "names" in data and source == folder:  # copied from a page that was already fixed
                continue
            k = name_words(data["words"])
            if not k:
                continue
            samples = decode(source / seg["audio"])
            yield {"folder": folder, "file": file, "words": data["words"], "k": k, "lang": seg["lang"],
                   "label": " ".join(w["w"] for w in data["words"][:k]), "samples": samples, "burst": first_burst(samples)}


def is_clear(line):
    """True when the line starts with a stretch of speech as long as its name, then a pause."""
    if not line["burst"]:
        return False
    start, end, _ = line["burst"]
    return (end - start) / RATE <= expected_length(line["label"], line["lang"]) + 0.2


def save(line, samples, words, note):
    folder, file = line["folder"], line["file"]
    orig = folder / "orig"
    orig.mkdir(exist_ok=True)
    for f in (file, file.replace(".json", ".mp3")):
        if not (orig / f).exists():
            shutil.copy(folder / f, orig / f)
    data = json.loads((orig / file).read_text(encoding="utf-8"))
    (folder / file.replace(".json", ".mp3")).write_bytes(encode(samples))
    (folder / file).write_text(json.dumps({**data, "words": words, "names": note}, ensure_ascii=False), encoding="utf-8")


def rebuild(folder):
    """sync.json, sample.mp3 and player.html of a page, after some of its segments changed."""
    sync = json.loads((folder / "sync.json").read_text(encoding="utf-8"))
    for seg in sync["segments"]:
        if "audio" in seg:
            words = json.loads((folder / seg["audio"].replace(".mp3", ".json")).read_text(encoding="utf-8"))["words"]
            seg["words"] = spread_collapsed(words, mp3_seconds(folder / seg["audio"]))[0]
    (folder / "sync.json").write_text(json.dumps(sync, ensure_ascii=False, indent=1), encoding="utf-8")
    voiced = [s for s in sync["segments"] if "audio" in s]
    (folder / "sample.mp3").write_bytes(b"".join((folder / s["audio"]).read_bytes() for s in voiced))
    embedded = [{**s, "audio": data_uri(folder / s["audio"], "audio/mpeg")} if "audio" in s else s for s in sync["segments"]]
    image = data_uri(folder / "page.png", "image/png") if "image" in sync else ""
    (folder / "player.html").write_text(render_player(sync["title"], embedded, [{"title": sync["title"], "image": image}]), encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("tag", help="the edition's out/ tag, e.g. hk or hken")
    ap.add_argument("first", type=int)
    ap.add_argument("last", type=int)
    ap.add_argument("--pause", type=float, default=0.6, help="seconds of silence after every name (default 0.6)")
    ap.add_argument("--dry-run", action="store_true", help="only count what would change")
    args = ap.parse_args()

    found = list(lines(args.tag))
    todo = [l for l in found if args.first <= int(l["folder"].name.split("_")[1]) <= args.last]
    # lines recorded again on their own by an earlier version of this script are kept as they are
    todo = [l for l in todo if not json.loads((l["folder"] / l["file"]).read_text(encoding="utf-8")).get("names", {}).get("recorded")]
    refs = references(found, found[0]["lang"] if found else "ur")
    waiting = [l for l in todo if l["label"] not in refs]
    todo = [l for l in todo if l["label"] in refs]
    if waiting:
        print(f"{len(waiting)} lines wait for their name to be recorded:", " ".join(sorted({l["label"] for l in waiting})))
    for line in todo:
        check(line, refs)
    kinds = {k: [l for l in todo if l["kind"] == k] for k in ("paused", "rushed", "missing")}
    print(f"{len(todo)} dialogue lines in {args.tag} pages {args.first}-{args.last}: {len(kinds['paused'])} say the name "
          f"and pause, {len(kinds['rushed'])} run the name into the line, {len(kinds['missing'])} skip the name")
    if args.dry_run:
        for line in kinds["rushed"] + kinds["missing"]:
            print(f"  {line['kind']:8} {line['folder'].name}/{line['file']} {line['score']:.0f}  {' '.join(w['w'] for w in line['words'][:5])}")
        return

    changed = set()
    for line in kinds["paused"]:
        samples, words, k = line["samples"], line["words"], line["k"]
        start, end, gap = line["burst"]
        # the silence after the name becomes exactly --pause long: silence is added in its middle, or taken out
        middle, target = end + gap // 2, int(args.pause * RATE)
        if gap < target:
            joined = samples[:middle] + array("h", bytes(2 * (target - gap))) + samples[middle:]
        else:
            joined = samples[:end + target // 2] + samples[end + gap - (target - target // 2):]
        extra = target - gap  # samples added (or, when negative, taken out) after the middle of the silence
        resume = (end + target) / RATE  # where the line itself starts now
        step = (end - start) / RATE / k
        named = [{**w, "s": round(start / RATE + i * step, 3), "e": round(start / RATE + (i + 1) * step, 3)} for i, w in enumerate(words[:k])]
        named[0]["s"] = 0  # clicking the name plays the line from its very start, the name included
        rest, last = [], resume
        for w in words[k:]:  # timings that fell inside the name are moved after the pause
            s = w["s"] + extra / RATE if w["s"] * RATE >= middle else w["s"]
            s = max(s, last)
            e = max(w["e"] + (extra / RATE if w["e"] * RATE >= middle else 0), s + 0.04)
            rest.append({**w, "s": round(s, 3), "e": round(e, 3)})
            last = s + 0.02
        save(line, joined, named + rest, {"pause": args.pause})
        changed.add(line["folder"])

    for line in kinds["rushed"] + kinds["missing"]:
        ref = refs[line["label"]]
        cut = line["cut"] if line["kind"] == "rushed" else 0
        samples, words = with_name(line, ref["clip"], line["samples"], line["words"][line["k"]:], cut, args.pause)
        save(line, samples, words, {"pause": args.pause, line["kind"]: ref["from"], "score": round(line["score"], 1)})
        changed.add(line["folder"])

    for folder in sorted(changed):
        rebuild(folder)
    print(f"{len(changed)} pages changed")


if __name__ == "__main__":
    main()
