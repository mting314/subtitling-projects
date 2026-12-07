#!/usr/bin/env python3
"""Grow the voice bank from an untranslated episode with a mixed-gender cast: audio only.

A fingerprint is banked only when two independent sources name the same VA:
  pitch   each cast member is declared low or high (--cast "Kent Ito=low,Tomomi Jiena Sumi=high");
          a window's median F0 < 150 Hz says the low voice, > 190 Hz the high voice, anything
          between is skipped.
  voice   the bank (other episodes only) agrees: with >= 2 banked cast members, a classifier
          trained on their fingerprints names the same VA with p >= --p; with one banked VA
          (a new co-host), the window must sit on the right side of the midpoint between
          the two pitch groups' similarity to that VA's bank centroid.
Banking from bank predictions alone would teach the bank its own mistakes (fansub-skill
measured self-training making attribution worse), so same-gender casts are refused: bank
those from a subtitled, QC'd episode with voice_speaker_check.py --save-bank instead.

Speech regions come from sherpa-onnx's pyannote segmentation (its speaker clustering is
not used: on Sekaraji 13 it put 24 of 26 minutes of both hosts into one cluster). Regions
are cut into 2 s windows, short enough that most hold a single voice.

Measured on Sekaraji 13 (Jiena + Kent): bank p >= 0.9 and pitch agree on 327 of 373 such
windows; the 327 (186 Jiena, 141 Kent, ~11 min) are what gets banked.

Writes <bank>/<VA>/<--name>.npz in voice_speaker_check.py's bank format, so a later
subtitled run of the same episode (same name, e.g. "Sekaraji Ep 13") replaces it and
--from-bank never trains on the episode it is checking.

Usage (from repo root):
    uv run --with sherpa-onnx --with numpy --with scikit-learn --with librosa \\
        python scripts/voice_bank_build.py AUDIO \\
        --cast "Tomomi Jiena Sumi=high,Kent Ito=low" --name "Sekaraji Ep 13" [--dry-run]
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

import numpy as np
from voice_speaker_check import (
    DEFAULT_MODELS,
    REPO,
    SR,
    classifier,
    embed_all,
    load_audio,
)

SEG_MODEL = REPO / ".cache/voice_models/sherpa-onnx-pyannote-segmentation-3-0/model.onnx"
SEG_URL = ("https://github.com/k2-fsa/sherpa-onnx/releases/download/speaker-segmentation-models/"
           "sherpa-onnx-pyannote-segmentation-3-0.tar.bz2")
WINDOW = 2.0
LOW_HZ, HIGH_HZ = 150, 190


def speech_regions(samples, emb_model):
    import sherpa_onnx

    cfg = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(model=str(SEG_MODEL)),
            num_threads=4),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(emb_model), num_threads=4),
        clustering=sherpa_onnx.FastClusteringConfig(num_clusters=1),
        min_duration_on=0.3, min_duration_off=0.3)
    return [(r.start, r.end) for r in sherpa_onnx.OfflineSpeakerDiarization(cfg).process(samples).sort_by_start_time()]


def load_bank(bank, names, stems, exclude):
    """{VA: (n, dim) fingerprints} from every bank file except `exclude`."""
    out = {}
    for va in names:
        parts = []
        for f in sorted((bank / va).glob("*.npz")) if (bank / va).is_dir() else []:
            if f.stem == exclude:
                continue
            d = np.load(f)
            if all(f"emb_{st}" in d for st in stems):
                parts.append(np.concatenate([d[f"emb_{st}"] for st in stems], axis=1).astype(np.float32))
        if parts:
            out[va] = np.concatenate(parts)
    return out


def median_f0(seg):
    import librosa

    f0, voiced, _ = librosa.pyin(seg, fmin=70, fmax=450, sr=SR, frame_length=1024)
    return float(np.median(f0[voiced])) if voiced.sum() > 10 else float("nan")


def unit(v):
    return v / np.linalg.norm(v, axis=-1, keepdims=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("audio", type=Path)
    ap.add_argument("--cast", required=True, help='"VA=low,VA=high" — bank keys with their pitch register')
    ap.add_argument("--name", required=True, help="bank file name for this episode, e.g. 'Sekaraji Ep 13'")
    ap.add_argument("--bank", type=Path, help="voice bank dir (default: projects/Project Sekai/voice_bank)")
    ap.add_argument("--p", type=float, default=0.9, help="bank classifier probability required (>= 2 banked VAs)")
    ap.add_argument("--force", action="store_true", help="overwrite existing bank files for --name")
    ap.add_argument("--dry-run", action="store_true", help="report only; write nothing to the bank")
    args = ap.parse_args(argv)

    if not SEG_MODEL.exists():
        sys.exit(f"missing {SEG_MODEL}\n  download and untar: {SEG_URL}")
    register = dict(c.strip().split("=", 1) for c in args.cast.split(","))
    cast = list(register)
    lows = [va for va, r in register.items() if r == "low"]
    highs = [va for va, r in register.items() if r == "high"]
    if len(lows) != 1 or len(highs) != 1 or len(cast) != 2:
        sys.exit("needs exactly one low and one high voice; same-gender casts can't be checked by pitch — "
                 "bank them from a QC'd .ass with voice_speaker_check.py --save-bank")
    bank = args.bank or REPO / "projects/Project Sekai/voice_bank"
    models = DEFAULT_MODELS
    stems = [m.stem for m in models]
    existing = [va for va in cast if (bank / va / f"{args.name}.npz").exists()]
    if existing and not args.force and not args.dry_run:
        sys.exit(f"bank already has {args.name} for {existing}; --force to overwrite")
    known = load_bank(bank, cast, stems, exclude=args.name)
    if not known:
        sys.exit(f"none of {cast} is in the bank yet; bank one from a QC'd episode first")
    print(f"{args.name}: low={lows[0]}, high={highs[0]}; in bank: "
          + ", ".join(f"{k} ({len(v)} lines)" for k, v in known.items()))

    samples = load_audio(args.audio)
    regions = speech_regions(samples, models[0])
    segs = []
    for a, b in regions:
        segs += [(round(a + i * WINDOW, 2), round(a + (i + 1) * WINDOW, 2)) for i in range(int((b - a) // WINDOW))]
    print(f"  {sum(b - a for a, b in regions) / 60:.1f} min of speech in {len(regions)} regions -> {len(segs)} windows")
    feats, dims = embed_all(args.audio, samples, sorted(set(segs)), models)
    X = np.array([feats[s] for s in segs])

    print("  measuring pitch ...", file=sys.stderr, flush=True)
    f0 = np.array([median_f0(samples[int(a * SR):int(b * SR)]) for a, b in segs])
    by_pitch = np.where(f0 < LOW_HZ, lows[0], np.where(f0 > HIGH_HZ, highs[0], ""))  # NaN -> ""

    if len(known) == 2:
        names = sorted(known)
        model = classifier().fit(np.concatenate([known[k] for k in names]),
                                 [k for k in names for _ in range(len(known[k]))])
        P = model.predict_proba(X)
        by_voice = np.where(P.max(axis=1) >= args.p, model.classes_[P.argmax(axis=1)], "")
        how = f"bank classifier p >= {args.p}"
    else:  # one banked VA: split on similarity to its centroid, midway between the pitch groups
        va = next(iter(known))
        other = highs[0] if va == lows[0] else lows[0]
        sim = unit(X) @ unit(unit(known[va]).mean(axis=0))
        mid = (np.median(sim[by_pitch == va]) + np.median(sim[by_pitch == other])) / 2
        by_voice = np.where(sim >= mid, va, other)
        how = f"similarity to {va}'s bank centroid (midpoint {mid:.3f})"

    keep = (by_pitch != "") & (by_pitch == by_voice)
    clear = by_pitch != ""
    print(f"  pitch-clear windows: {clear.sum()}; agreeing with {how}: "
          f"{(clear & (by_voice != '') & (by_pitch == by_voice)).sum()}/{(clear & (by_voice != '')).sum()}")
    counts = Counter(by_pitch[keep])
    for va in cast:
        print(f"  {va:20s} banking {counts[va]} windows ({counts[va] * WINDOW / 60:.1f} min)")

    if args.dry_run:
        print("  [dry-run] bank not written")
        return
    for va in cast:
        idx = np.nonzero(keep & (by_pitch == va))[0]
        if not len(idx):
            continue
        arrays, off = {}, 0
        for st, dim in zip(stems, dims):
            arrays[f"emb_{st}"] = X[idx][:, off:off + dim].astype(np.float16)
            off += dim
        (bank / va).mkdir(parents=True, exist_ok=True)
        np.savez_compressed(bank / va / f"{args.name}.npz", start=np.array([segs[i][0] for i in idx]),
                            end=np.array([segs[i][1] for i in idx]), source=str(args.audio.name), **arrays)
        print(f"  banked -> {bank / va / (args.name + '.npz')}")


if __name__ == "__main__":
    main()
