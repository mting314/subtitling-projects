#!/usr/bin/env python3
"""Split long-lived \\p (vector drawing) events into short chunks, optionally frame-snapped.

libass drops a long-lived \\p drawing when a player seeks into the middle of it (mpv
playing soft subs, see fansub-skill's `max_shape_event`). Hardsubbing with ffmpeg and
scrubbing in Aegisub are NOT affected — both load the whole script up front — so this
only matters for soft-sub releases. Splitting into <= --max second chunks avoids it.

Per drawing event longer than --max:
  - split into N equal chunks (N = ceil(dur / max)), contiguous, same layer/style/tags;
  - \\fad(in,out) keeps its fade-in on the first chunk and fade-out on the last only,
    so the shape doesn't re-fade at every chunk boundary;
  - events with time-relative animation (\\t, \\move, \\fade, karaoke) are skipped with
    a warning — splitting would restart the animation in every chunk.

--fps additionally snaps every start/end of the split events to a frame boundary,
(n - 0.5) / fps, so centisecond rounding can't land a sign one frame early or late on
a hard cut.

Idempotent: re-running produces no further changes.

Usage:
    split_long_shapes.py TARGET.ass [--max 10] [--fps 59.94] [--dry-run]
"""
from __future__ import annotations

import argparse
import math
import re
import sys
from pathlib import Path

DRAWING = re.compile(r"\{[^}]*\\p[1-9]")
ANIMATED = re.compile(r"\\(t|move|fade|k|kf|ko|K)\(|\\(k|kf|ko|K)\d")
FAD = re.compile(r"\\fad\(\s*(\d+)\s*,\s*(\d+)\s*\)")


def cs(t):
    h, m, s = t.split(":")
    return int(h) * 3600 + int(m) * 60 + float(s)


def fmt(x):
    c = round(x * 100)
    h, c = divmod(c, 360000)
    m, c = divmod(c, 6000)
    s, c = divmod(c, 100)
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def snap(t, fps):
    """Nearest frame boundary (n - 0.5) / fps."""
    return (round(t * fps + 0.5) - 0.5) / fps


def refade(text, i, n):
    """Keep \\fad's fade-in on chunk 0 and fade-out on chunk n-1 only."""
    def sub(m):
        fin = m.group(1) if i == 0 else "0"
        fout = m.group(2) if i == n - 1 else "0"
        return "" if fin == fout == "0" else f"\\fad({fin},{fout})"
    return FAD.sub(sub, text)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ass")
    ap.add_argument("--max", type=float, default=10.0, help="max seconds per drawing event")
    ap.add_argument("--fps", type=float, help="snap split events to frame boundaries")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    lines = Path(args.ass).read_text(encoding="utf-8").split("\n")
    out, changed = [], 0
    for no, ln in enumerate(lines, 1):
        if not ln.startswith("Dialogue:") or not DRAWING.search(ln):
            out.append(ln)
            continue
        p = ln.split(",", 9)
        start, end = cs(p[1]), cs(p[2])
        if end - start <= args.max + 0.005:
            out.append(ln)
            continue
        if ANIMATED.search(p[9]):
            print(f"line {no}: skipped — time-relative animation tag ({p[1]}–{p[2]})",
                  file=sys.stderr)
            out.append(ln)
            continue
        n = math.ceil((end - start) / args.max - 1e-9)
        bounds = [start + (end - start) * k / n for k in range(n + 1)]
        if args.fps:
            bounds = [snap(b, args.fps) for b in bounds]
        head = p[0]
        for i in range(n):
            text = refade(p[9], i, n)
            out.append(",".join([head, fmt(bounds[i]), fmt(bounds[i + 1])] + p[3:9]) + "," + text)
        changed += 1
        print(f"line {no}: {p[3]} {p[1]}–{p[2]} ({end - start:.1f}s) -> {n} chunks"
              f" of ~{(end - start) / n:.2f}s")

    if not changed:
        print("no drawing events longer than --max; nothing to do.")
        return
    if args.dry_run:
        print("[dry-run] not written")
        return
    Path(args.ass).write_text("\n".join(out), encoding="utf-8")
    print(f"written ({changed} event(s) split).")


if __name__ == "__main__":
    main()
