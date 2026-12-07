#!/usr/bin/env python3
"""Check each Dialogue line's speaker against the colour of the burned-in Japanese telop.

ProSeka variety/anniversary videos colour-code their talk telops per speaker: white fill,
thin black stroke, and an outer ring in the character's colour. This script measures that
ring and reports lines whose style (speaker) disagrees with it — free speaker ground truth
that doesn't depend on audio diarization.

How it works:
  1. Decode the video at 1/--step fps, downscaled to 960 px wide, bottom band only (--band).
     Per frame, keep saturated pixels just outside a black stroke that itself borders
     white fill (rules out dark clothes / chairs), bucketed by hue with their x-extent.
  2. Speaker hues start from each character style's OutlineColour in the .ass (styles
     grouped by the name before " - ", e.g. "Ichika - 2Line" -> Ichika), then are
     re-centred on the telop hues actually seen (2 k-means passes). The line labels are
     never used for calibration, so the check stays independent of them.
  3. A frame counts as a telop of speaker S only if S's pixels are >= --min-px, span at
     least --min-width px (at 960 wide; a guard against small coloured props — the
     narrowest real telop in LeoNeed was 196), and make up >= 60% of the frame's
     speaker-coloured pixels.
  4. Each line votes over the frames in its central span. The edge trim matters: telops
     often linger past (or appear before) their spoken line, and pooling a line's full
     span picked up the neighbour's telop on 3 of 335 LeoNeed lines. Lines with no
     telop frames are reported as uncaptioned (no evidence either way).

Measured on 5th Anniversary Video LeoNeed: 320/320 captioned lines agree with the
QC'd speaker styles, 12 uncaptioned (all verified by eye), ~3 min scan at 0.25 s.

Frame measurements are cached next to the video (<video>.telops.json) so re-runs after
editing the .ass are instant; pass --rescan to rebuild.

Usage (from repo root):
    uv run --with numpy python scripts/telop_speaker_check.py VIDEO.mkv SUBS.ass \\
        [--speakers Ichika,Saki,Honami,Shiho,Leo/need] [--json report.json] [--all]
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

import numpy as np

W = 960
NBINS = 72  # 5 degree hue bins
BIN = 360 / NBINS


def cs(t):
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def fmt(x):
    m, s = divmod(x, 60)
    return f"{int(m // 60)}:{int(m % 60):02d}:{s:05.2f}"


def hue_of(rgb):
    r, g, b = (float(v) for v in rgb)
    mx, mn = max(r, g, b), min(r, g, b)
    c = mx - mn
    if c == 0:
        return 0.0
    if mx == r:
        h = ((g - b) / c) % 6
    elif mx == g:
        h = (b - r) / c + 2
    else:
        h = (r - g) / c + 4
    return h * 60


def hdist(a, b):
    d = abs(a - b) % 360
    return min(d, 360 - d)


def read_ass(path):
    """Return ({style: (r,g,b) outline}, [cue dicts]) from an .ass file."""
    fmt_fields, styles, cues = None, {}, []
    section = ""
    for no, ln in enumerate(Path(path).read_text(encoding="utf-8").split("\n"), 1):
        s = ln.strip()
        if s.startswith("[") and s.endswith("]"):
            section = s.lower()
            continue
        if section == "[v4+ styles]" and s.startswith("Format:"):
            fmt_fields = [f.strip() for f in s[len("Format:"):].split(",")]
        elif section == "[v4+ styles]" and s.startswith("Style:") and fmt_fields:
            vals = [v.strip() for v in s[len("Style:"):].split(",")]
            col = vals[fmt_fields.index("OutlineColour")].lstrip("&H").rjust(8, "0")
            styles[vals[0]] = (int(col[6:8], 16), int(col[4:6], 16), int(col[2:4], 16))
        elif s.startswith("Dialogue:"):
            p = ln.split(",", 9)
            cues.append({"line": no, "start": cs(p[1]), "end": cs(p[2]), "style": p[3].strip(),
                         "text": p[9].strip()})
    return styles, cues


def ring_pixels(rgb, white_min=210):
    """Telop-ring pixels of an RGB uint8 image (~960 px wide): (ys, xs, 5-degree hue bins).

    Saturated pixels just outside a black stroke that itself borders white fill —
    the white / black / colour telop design. Dark clothes and chairs fail the
    white-fill test, so they don't count as stroke.
    """
    f = rgb.astype(np.int16)
    mx, mn = f.max(axis=2), f.min(axis=2)
    dark, white = mx < 70, mn > white_min
    near_white = np.zeros_like(white)
    for d in (1, 2, 3):
        near_white |= np.roll(white, d, 0) | np.roll(white, -d, 0) | np.roll(white, d, 1) | np.roll(white, -d, 1)
    stroke = dark & near_white
    near_stroke = np.zeros_like(stroke)
    for d in (2, 3, 4, 5):
        near_stroke |= np.roll(stroke, d, 0) | np.roll(stroke, -d, 0) | np.roll(stroke, d, 1) | np.roll(stroke, -d, 1)
    ys, xs = np.nonzero(near_stroke & ~dark & ~white & ((mx - mn) > 70))
    if not len(xs):
        return ys, xs, np.zeros(0, int)
    px = f[ys, xs].astype(float)
    r, g, b = px[:, 0], px[:, 1], px[:, 2]
    c = px.max(1) - px.min(1)
    top = px.max(1)
    h = np.where(top == r, ((g - b) / c) % 6, np.where(top == g, (b - r) / c + 2, (r - g) / c + 4)) * 60
    return ys, xs, (h // BIN).astype(int) % NBINS


def scan(video, step, band):
    """Per frame: hue-bin pixel counts and x-extent of telop-ring candidate pixels."""
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height", "-of", "csv=p=0", str(video)],
                           capture_output=True, text=True, check=True)
    vw, vh = (int(v) for v in probe.stdout.strip().split(",")[:2])
    H = round(vh * W / vw / 2) * 2
    y0 = int(H * band)
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-threads", "8", "-i", str(video), "-vf",
                             f"fps={1 / step},scale={W}:{H}", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                            stdout=subprocess.PIPE)
    frames, n = [], 0
    while True:
        buf = proc.stdout.read(W * H * 3)
        if len(buf) < W * H * 3:
            break
        f = np.frombuffer(buf, np.uint8).reshape(H, W, 3)[y0:]
        _, xs, hb = ring_pixels(f)
        rec = {"t": round(n * step, 3)}
        if len(xs):
            cnt = np.bincount(hb, minlength=NBINS)
            x0 = np.full(NBINS, W)
            x1 = np.full(NBINS, -1)
            np.minimum.at(x0, hb, xs)
            np.maximum.at(x1, hb, xs)
            nz = np.nonzero(cnt)[0]
            rec["bins"] = [[int(i), int(cnt[i]), int(x0[i]), int(x1[i])] for i in nz]
        frames.append(rec)
        n += 1
    proc.wait()
    if proc.returncode:
        sys.exit(f"ffmpeg failed decoding {video}")
    return {"step": step, "band": band, "frames": frames}


def calibrate(frames, init, max_dist):
    """Re-centre speaker hues on observed telop hues (weighted circular k-means)."""
    hist = np.zeros(NBINS)
    for fr in frames:
        for i, c, _, _ in fr.get("bins", []):
            hist[i] += c
    centres = dict(init)
    for _ in range(2):
        acc = {s: [0.0, 0.0, 0.0] for s in centres}
        for i in np.nonzero(hist)[0]:
            hue = (i + 0.5) * BIN
            s = min(centres, key=lambda k: hdist(hue, centres[k]))
            if hdist(hue, centres[s]) <= max_dist:
                a = np.radians(hue)
                acc[s][0] += hist[i] * np.cos(a)
                acc[s][1] += hist[i] * np.sin(a)
                acc[s][2] += hist[i]
        for s, (x, y, w) in acc.items():
            if w:
                centres[s] = float(np.degrees(np.arctan2(y, x)) % 360)
    return centres


def load_scan(video, step, band, rescan=False):
    """Frame scan from the <video>.telops.json cache, scanning (and caching) if needed."""
    cache = video.with_name(video.name + ".telops.json")
    if cache.exists() and not rescan:
        data = json.loads(cache.read_text())
        if data.get("step") == step and data.get("band") == band:
            return data
    print(f"scanning {video.name} every {step}s ...", file=sys.stderr)
    data = scan(video, step, band)
    cache.write_text(json.dumps(data))
    return data


def speaker_groups(styles):
    """{speaker: outline rgb} — styles grouped by the name before ' - ', base style wins."""
    groups = {}
    for name, rgb in styles.items():
        base = name.split(" - ")[0]
        if base == name or base not in groups:
            groups[base] = rgb
    return groups


def frame_rings(fr, centres, max_dist):
    """{speaker: [ring px, x0, x1]} for one scanned frame (x at 960 wide)."""
    agg = {}
    for i, c, x0, x1 in fr.get("bins", []):
        hue = (i + 0.5) * BIN
        s = min(centres, key=lambda k: hdist(hue, centres[k]))
        if hdist(hue, centres[s]) > max_dist:
            continue
        a = agg.setdefault(s, [0, W, -1])
        a[0] += c
        a[1] = min(a[1], x0)
        a[2] = max(a[2], x1)
    return agg


def frame_speaker(fr, centres, max_dist, min_px, min_width):
    agg = frame_rings(fr, centres, max_dist)
    if not agg:
        return None
    best = max(agg, key=lambda k: agg[k][0])
    c, x0, x1 = agg[best]
    total = sum(v[0] for v in agg.values())
    if c >= min_px and x1 - x0 >= min_width and c / total >= 0.6:
        return best
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", type=Path)
    ap.add_argument("ass", type=Path)
    ap.add_argument("--speakers", help="comma list of speaker names (style prefix before ' - '); "
                                       "default: every style group with a saturated outline")
    ap.add_argument("--hue", action="append", default=[], metavar="NAME=DEG",
                    help="override a speaker's starting telop hue (repeatable)")
    ap.add_argument("--step", type=float, default=0.25, help="seconds between sampled frames")
    ap.add_argument("--band", type=float, default=0.6, help="telop band starts at this fraction of height")
    ap.add_argument("--min-px", type=int, default=400, help="min ring pixels per frame (at 960 wide)")
    ap.add_argument("--min-width", type=int, default=120, help="min ring x-extent per frame (at 960 wide)")
    ap.add_argument("--max-dist", type=float, default=15, help="max hue distance (deg) to a speaker")
    ap.add_argument("--rescan", action="store_true", help="ignore the cached frame scan")
    ap.add_argument("--json", type=Path, help="write the full per-line report here")
    ap.add_argument("--all", action="store_true", help="also list uncaptioned lines")
    args = ap.parse_args(argv)

    styles, cues = read_ass(args.ass)
    groups = speaker_groups(styles)
    if args.speakers:
        wanted = [s.strip() for s in args.speakers.split(",")]
        missing = [s for s in wanted if s not in groups]
        if missing:
            sys.exit(f"no style for speaker(s): {', '.join(missing)}")
    else:
        wanted = [b for b, rgb in groups.items() if max(rgb) - min(rgb) >= 60]
    init = {s: hue_of(groups[s]) for s in wanted}
    for o in args.hue:
        k, v = o.split("=", 1)
        init[k] = float(v)

    data = load_scan(args.video, args.step, args.band, args.rescan)
    frames = data["frames"]

    centres = calibrate(frames, init, args.max_dist)
    print("speaker telop hues (style outline -> calibrated):")
    for s in wanted:
        moved = hdist(init[s], centres[s])
        warn = "  <-- moved far from style colour; check with --hue" if moved > args.max_dist else ""
        print(f"  {s:12s} {init[s]:5.0f} -> {centres[s]:5.0f}{warn}")
    close = [(a, b) for i, a in enumerate(wanted) for b in wanted[i + 1:] if hdist(centres[a], centres[b]) < 2 * args.max_dist]
    for a, b in close:
        print(f"  note: {a} and {b} are {hdist(centres[a], centres[b]):.0f} deg apart; "
              f"lower --max-dist if they get confused")

    labels = [frame_speaker(fr, centres, args.max_dist, args.min_px, args.min_width) for fr in frames]
    step = data["step"]
    report, tally = [], Counter()
    for c in cues:
        spk = c["style"].split(" - ")[0]
        if spk not in wanted:
            continue
        trim = min(0.3, (c["end"] - c["start"]) * 0.2)
        i0 = int(np.ceil((c["start"] + trim) / step))
        i1 = int(np.floor((c["end"] - trim) / step))
        votes = Counter(lb for lb in labels[i0:i1 + 1] if lb)
        n = max(1, i1 - i0 + 1)
        if not votes:
            verdict, telop, share = "uncaptioned", None, 0.0
        else:
            telop, k = votes.most_common(1)[0]
            share = k / n
            verdict = "agree" if telop == spk else "MISMATCH"
        tally[verdict] += 1
        suggest = c["style"].replace(spk, telop, 1) if verdict == "MISMATCH" else None
        report.append({**c, "speaker": spk, "telop": telop, "share": round(share, 2),
                       "verdict": verdict, "suggest": suggest})

    captioned = tally["agree"] + tally["MISMATCH"]
    print(f"\n{len(report)} speaker lines: {tally['agree']} agree, {tally['MISMATCH']} mismatch, "
          f"{tally['uncaptioned']} uncaptioned"
          + (f"  ({tally['agree'] / captioned:.1%} of captioned agree)" if captioned else ""))
    shown = [r for r in report if r["verdict"] == "MISMATCH" or (args.all and r["verdict"] == "uncaptioned")]
    if shown:
        print()
    for r in shown:
        tag = f"telop={r['telop']} ({r['share']:.0%} of frames) -> {r['suggest']}" if r["telop"] else "no telop"
        print(f"  L{r['line']:<4d} {fmt(r['start'])}  {r['style']:18s} {tag}")
        print(f"         {r['text'][:90]}")
    if args.json:
        args.json.write_text(json.dumps({"hues": centres, "lines": report}, ensure_ascii=False, indent=1))
        print(f"\nwrote {args.json}")


if __name__ == "__main__":
    main()
