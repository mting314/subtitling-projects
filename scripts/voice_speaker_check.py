#!/usr/bin/env python3
"""Check each Dialogue line's speaker against the voice actually speaking.

For videos without speaker-coloured telops (Sekaraji, AfterTalks) the audio is the only
independent speaker evidence. Each speaker line's audio is turned into a voice
fingerprint by local speaker-recognition models (sherpa-onnx CAM++ and ERes2NetV2, the
pair fansub-skill uses), and a classifier compares fingerprints with the line's style.

Two modes:
  default      Train on this file's own labels and predict every line out-of-fold
               (10 folds, split by minute so neighbouring cues of one utterance can't
               leak between train and test). Measures how separable the voices are and
               flags lines whose voice disagrees with their style — leftover QC misses.
  --from-bank  Train only on other episodes' fingerprints from the voice bank (no labels
               from this file) — the check for a fresh pipeline output before QC.

--save-bank stores this episode's clean fingerprints (lines >= --min-dur whose
out-of-fold prediction agrees with the label) in the bank, one file per speaker per
episode: <bank>/<speaker>/<ass name>.npz. Speakers are keyed by VA name: styles named
after a VA (Sekaraji) work as-is; map character styles with --name Ichika="Ruriko Noguchi".

Speakers are style groups (name before " - "); groups with fewer than 5 lines (e.g. a
unison "Leo/need" style) are left out of training and listed separately. A disagreeing line
sandwiched between two lines of the speaker the voice points to is reported as an overlap
(a reaction under the other host's speech), not a flag. Lines under
--min-dur are scored but never flagged: fansub-skill measured 94% accuracy on >= 1 s
utterances vs 57% under 1 s. A flag is a lead for a listening check, not a verdict.

Fingerprints are cached next to the video (<video>.voice.npz), keyed by model and span.

Usage (from repo root):
    uv run --with sherpa-onnx --with numpy --with scikit-learn python scripts/voice_speaker_check.py \\
        VIDEO.mkv SUBS.ass [--save-bank] [--from-bank] [--bank DIR] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path

import numpy as np
from telop_speaker_check import fmt, read_ass

SR = 16000
REPO = Path(__file__).resolve().parent.parent
DEFAULT_MODELS = [
    REPO / ".cache/voice_models/3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx",
    REPO / ".cache/voice_models/3dspeaker_speech_eres2netv2_sv_zh-cn_16k-common.onnx",
]
MODEL_URL = "https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-recongition-models/"


def load_audio(video):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(video), "-ac", "1", "-ar", str(SR),
                          "-f", "s16le", "-"], capture_output=True, check=True).stdout
    return np.frombuffer(raw, np.int16).astype(np.float32) / 32768


def span_key(model, a, b):
    return f"{model}|{a:.2f}|{b:.2f}"


def embed_all(video, audio, spans, models):
    """({(a, b): concatenated unit embeddings}, [dim per model]) for every span, using/updating the cache."""
    import sherpa_onnx

    cache_path = video.with_name(video.name + ".voice.npz")
    cache = dict(np.load(cache_path)) if cache_path.exists() else {}
    out = {s: [] for s in spans}
    dirty = False
    for m in models:
        missing = [s for s in spans if span_key(m.stem, *s) not in cache]
        if missing:
            print(f"  fingerprinting {len(missing)} lines with {m.stem} ...", file=sys.stderr, flush=True)
            ext = sherpa_onnx.SpeakerEmbeddingExtractor(
                sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(m), num_threads=4))
            for a, b in missing:
                i0 = max(0, int(a * SR))
                i1 = max(i0 + int(0.4 * SR), int(b * SR))  # models need ~0.4 s minimum
                stream = ext.create_stream()
                stream.accept_waveform(SR, audio[i0:i1])
                stream.input_finished()
                v = np.array(ext.compute(stream), dtype=np.float32)
                cache[span_key(m.stem, a, b)] = v / np.linalg.norm(v)
            dirty = True
        for s in spans:
            out[s].append(cache[span_key(m.stem, *s)])
    if dirty:
        np.savez(cache_path, **cache)
    dims = [len(v) for v in out[spans[0]]]
    return {s: np.concatenate(v) for s, v in out.items()}, dims


def find_bank(start):
    for d in [start, *start.parents]:
        if (d / "voice_bank").is_dir():
            return d / "voice_bank"
    return None


def classifier():
    from sklearn.linear_model import LogisticRegression
    return LogisticRegression(C=1.0, max_iter=3000, class_weight="balanced")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", type=Path)
    ap.add_argument("ass", type=Path)
    ap.add_argument("--model", type=Path, action="append", help="sherpa-onnx speaker model (repeatable)")
    ap.add_argument("--name", action="append", default=[], metavar="STYLE=VA",
                    help="bank key for a style group, e.g. Ichika='Ruriko Noguchi' (default: the style name)")
    ap.add_argument("--min-dur", type=float, default=1.0, help="shortest line that can be flagged / banked")
    ap.add_argument("--flag-p", type=float, default=0.9, help="flag when the other speaker has this probability")
    ap.add_argument("--bank", type=Path, help="voice bank dir (default: nearest voice_bank/ above the .ass)")
    ap.add_argument("--save-bank", action="store_true", help="store this episode's clean fingerprints in the bank")
    ap.add_argument("--from-bank", action="store_true", help="train on the bank only (other episodes)")
    ap.add_argument("--words", type=Path, help="autosub SubtitleDocument JSON (e.g. *_postprocessed.json); "
                                           "fingerprint only the words inside each line, not its display span")
    ap.add_argument("--json", type=Path, help="write the per-line report here")
    ap.add_argument("--all", action="store_true", help="also list uncertain lines")
    args = ap.parse_args(argv)

    models = args.model or DEFAULT_MODELS
    for m in models:
        if not m.exists():
            sys.exit(f"missing model {m}\n  download: curl -L -o '{m}' '{MODEL_URL}{m.name}'")
    names = dict(n.split("=", 1) for n in args.name)
    # Bank key: the .ass name without its stage suffix ("Sekaraji Ep 78_final" -> "Sekaraji Ep 78");
    # folder names like "Episode 78" repeat across shows.
    episode = re.sub(r"_(final|translated|postprocessed|original)$", "", args.ass.stem)

    _, cues = read_ass(args.ass)
    lines = []
    for c in cues:
        text = re.sub(r"\{[^}]*\}", "", c["text"]).strip()
        if not text or c["end"] - c["start"] < 0.2:
            continue
        group = c["style"].split(" - ")[0]
        lines.append({**c, "text": text, "speaker": names.get(group, group), "dur": round(c["end"] - c["start"], 2)})
    counts = Counter(ln["speaker"] for ln in lines)
    speakers = sorted(s for s, n in counts.items() if n >= 5)
    skipped = {s: n for s, n in counts.items() if n < 5}
    if len(speakers) < 2:
        sys.exit(f"need at least 2 speakers with >= 5 lines; got {dict(counts)}")

    print(f"{len(lines)} lines, speakers: " + ", ".join(f"{s} ({counts[s]})" for s in speakers)
          + (f"; left out (< 5 lines): {skipped}" if skipped else ""))
    if args.words:
        # Display spans include reading linger and often the other host's reply; the words
        # inside the line give the actual speech span.
        doc = json.loads(args.words.read_text(encoding="utf-8"))
        words = sorted((w["start_time"], w["end_time"]) for c in doc["cues"] for w in c.get("words", [])
                       if w.get("start_time") is not None and w.get("end_time") is not None)
        tight = 0
        for ln in lines:
            inside = [w for w in words if ln["start"] - 0.05 <= (w[0] + w[1]) / 2 <= ln["end"] + 0.05]
            if inside:
                ln["a"], ln["b"] = inside[0][0], max(w[1] for w in inside)
                tight += 1
        print(f"speech spans from {args.words.name}: {tight}/{len(lines)} lines matched words")
    for ln in lines:
        ln["a"], ln["b"] = round(ln.get("a", ln["start"]), 2), round(ln.get("b", ln["end"]), 2)
        ln["dur"] = round(ln["b"] - ln["a"], 2)
    audio = load_audio(args.video)
    spans = sorted({(ln["a"], ln["b"]) for ln in lines})
    feats, dims = embed_all(args.video, audio, spans, models)
    X = np.array([feats[(ln["a"], ln["b"])] for ln in lines])
    y = np.array([ln["speaker"] for ln in lines])
    train = np.array([ln["speaker"] in speakers for ln in lines])

    bank = args.bank or find_bank(args.ass.parent)
    stems = [m.stem for m in models]
    if args.from_bank:
        if not bank:
            sys.exit("--from-bank: no voice_bank/ found; pass --bank")
        bx, by, used = [], [], Counter()
        for s in speakers:
            for f in sorted((bank / s).glob("*.npz")) if (bank / s).is_dir() else []:
                if f.stem == episode:
                    continue  # never train on this episode
                d = np.load(f)
                if all(f"emb_{st}" in d for st in stems):
                    e = np.concatenate([d[f"emb_{st}"] for st in stems], axis=1)
                    bx.append(e)
                    by += [s] * len(e)
                    used[s] += 1
        missing = [s for s in speakers if not used[s]]
        if missing:
            sys.exit(f"--from-bank: no other-episode fingerprints for {missing} in {bank}")
        model = classifier().fit(np.concatenate(bx), by)
        proba = model.predict_proba(X)
        classes = list(model.classes_)
        print("trained on bank: " + ", ".join(f"{s} ({used[s]} episode(s), {by.count(s)} lines)" for s in speakers))
    else:
        from sklearn.model_selection import GroupKFold
        groups = np.array([int(ln["start"] // 60) for ln in lines])
        classes = speakers
        proba = np.zeros((len(lines), len(classes)))
        idx = np.nonzero(train)[0]
        for tr, te in GroupKFold(n_splits=10).split(X[idx], y[idx], groups[idx]):
            m = classifier().fit(X[idx][tr], y[idx][tr])
            proba[idx[te]] = m.predict_proba(X[idx][te])[:, [list(m.classes_).index(c) for c in classes]]
        rest = np.nonzero(~train)[0]
        if len(rest):  # left-out styles (unison etc.): scored by a model on all trained lines
            proba[rest] = classifier().fit(X[idx], y[idx]).predict_proba(X[rest])

    report = []
    for ln, p in zip(lines, proba):
        k = int(p.argmax())
        pred, conf = classes[k], float(p[k])
        if ln["speaker"] not in classes:
            verdict = "unscored"
        elif pred == ln["speaker"]:
            verdict = "agree"
        elif ln["dur"] >= args.min_dur and conf >= args.flag_p:
            verdict = "FLAG"
        else:
            verdict = "disagree-weak"
        report.append({"line": ln["line"], "start": ln["start"], "end": ln["end"], "dur": ln["dur"],
                       "style": ln["style"], "speaker": ln["speaker"], "voice": pred, "p": round(conf, 3),
                       "verdict": verdict, "text": ln["text"]})

    # A short reaction inside the other speaker's turn ("Yeah." between two of their lines) is
    # dominated by that speaker's voice, so the model and pitch both side with them while the
    # label is usually right. Sekaraji 78: 30 of 44 strong disagreements had this shape, and
    # reading them in context supported only 1 relabel. Report them apart from real flags.
    order = sorted(range(len(report)), key=lambda i: report[i]["start"])
    for k, i in enumerate(order):
        r = report[i]
        if (r["verdict"] in ("FLAG", "disagree-weak") and 0 < k < len(order) - 1
                and report[order[k - 1]]["speaker"] == report[order[k + 1]]["speaker"] == r["voice"]):
            r["verdict"] = "overlap"

    scored = [r for r in report if r["verdict"] != "unscored"]

    def acc(rs):
        return f"{sum(r['voice'] == r['speaker'] for r in rs)}/{len(rs)}" + (
            f" ({sum(r['voice'] == r['speaker'] for r in rs) / len(rs):.1%})" if rs else "")

    mode = "bank-trained" if args.from_bank else "out-of-fold"
    print(f"\n{mode} agreement with styles: {acc(scored)}")
    print(f"  lines >= {args.min_dur:g} s: {acc([r for r in scored if r['dur'] >= args.min_dur])}"
          f"   lines < {args.min_dur:g} s: {acc([r for r in scored if r['dur'] < args.min_dur])}")
    for s in classes:
        print(f"  {s}: {acc([r for r in scored if r['speaker'] == s])}")
    flags = [r for r in report if r["verdict"] == "FLAG"]
    print(f"\nFLAG ({len(flags)}): voice says the other speaker, p >= {args.flag_p}, line >= {args.min_dur:g} s")
    for r in flags:
        print(f"  L{r['line']:<4d} {fmt(r['start'])} {r['dur']:4.1f}s  {r['style']} -> voice {r['voice']} "
              f"(p={r['p']:.2f})  {r['text'][:70]}")
    overlaps = [r for r in report if r["verdict"] == "overlap"]
    print(f"\n{len(overlaps)} reactions inside the other speaker's turn (label usually right; not flagged)")
    weak = [r for r in report if r["verdict"] == "disagree-weak"]
    print(f"\n{len(weak)} weak disagreements (short or low confidence)" + ("" if args.all else "; --all lists them"))
    if args.all:
        for r in weak:
            print(f"  L{r['line']:<4d} {fmt(r['start'])} {r['dur']:4.1f}s  {r['style']} -> {r['voice']} "
                  f"(p={r['p']:.2f})  {r['text'][:70]}")

    if args.save_bank:
        if args.from_bank:
            sys.exit("--save-bank needs the default (self-trained) mode so only clean lines are stored")
        if not bank:
            sys.exit("--save-bank: no voice_bank/ found above the .ass; pass --bank")
        for s in speakers:
            keep = [i for i, r in enumerate(report)
                    if r["speaker"] == s and r["verdict"] == "agree" and r["dur"] >= args.min_dur]
            (bank / s).mkdir(parents=True, exist_ok=True)
            arrays, off = {}, 0
            for st, dim in zip(stems, dims):
                arrays[f"emb_{st}"] = X[keep][:, off:off + dim].astype(np.float16)
                off += dim
            np.savez_compressed(bank / s / f"{episode}.npz", start=np.array([report[i]["start"] for i in keep]),
                                end=np.array([report[i]["end"] for i in keep]), source=str(args.ass), **arrays)
            print(f"banked {len(keep)} clean lines for {s} -> {bank / s / (episode + '.npz')}")
    if args.json:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"wrote {args.json}")


if __name__ == "__main__":
    main()
