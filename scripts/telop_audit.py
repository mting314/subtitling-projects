#!/usr/bin/env python3
"""Audit on-screen Japanese text against the .ass: what's spoken, what's typeset, what's missing.

Variety/anniversary videos carry a lot of text that never appears in the audio — side
chips, staff notes, captions on photos, corner titles. This OCRs the video once a second
and sorts every Japanese text it finds into:

  speech      a speaker-coloured talk telop (white fill / black stroke / colour ring):
              telop_speaker_check.py's frame scan shows a speaker ring under the OCR box
              at that moment. The dialogue line covers it — unless no Dialogue event is
              up at the time, which is reported as SPEECH-NO-SUB (a line the pipeline
              dropped or mistimed).
  covered     a sign event in the .ass is on screen over it: a \\p drawing whose box
              overlaps, or a \\pos'd text sign anchored inside it (e.g. Topic Banner).
  UNTRANSLATED anything else — the checklist to typeset or consciously drop. A screen
              spot showing untranslated text for >= --persistent seconds in total, or in
              5+ readings spread over that long (logos, ribbons, watermarks — whatever the
              OCR misreads them as), is collapsed into one PERSISTENT line.

A speech telop must also leave within --max-telop seconds: static card or frame art can
share a speaker's colour but stays up for minutes.

Text with fewer than 2 kana/kanji (logos in English, OCR noise) is ignored. Readings of
the same text in the same place within 2 s are merged into one item.

OCR rows are cached next to the video (<video>.ocr.jsonl) and the scan resumes where it
stopped; the ring scan shares telop_speaker_check.py's <video>.telops.json. Re-running
after editing the .ass is instant. A frame whose 32x18 luminance thumbnail hasn't changed
reuses the previous frame's OCR. First run on a 22-min 1080p video: ~15 min OCR + ~3 min
ring scan.

Usage (from repo root):
    uv run --with numpy --with rapidocr --with onnxruntime --with opencv-python-headless \\
        python scripts/telop_audit.py VIDEO.mkv SUBS.ass [--crops DIR] [--json out.json]
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import unicodedata
from difflib import SequenceMatcher
from pathlib import Path

import numpy as np
from telop_speaker_check import (
    calibrate,
    fmt,
    frame_rings,
    hue_of,
    load_scan,
    read_ass,
    speaker_groups,
)

JP = re.compile(r"[\u3040-\u30ff\u4e00-\u9fff]")
STILL = 1.5


def norm(s):
    return re.sub(r"\W", "", unicodedata.normalize("NFKC", s).casefold())


def overlap(a, b, frac=0.2):
    """Boxes [x, y, w, h] overlap by more than frac of the smaller one."""
    ix = max(0, min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0]))
    iy = max(0, min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1]))
    return ix * iy > frac * min(a[2] * a[3], b[2] * b[3])


def scan(video, cache):
    """OCR one frame per second into cache (jsonl, resumable); return the rows."""
    import cv2
    from rapidocr import LangRec, RapidOCR

    rows = [json.loads(ln) for ln in cache.read_text(encoding="utf-8").splitlines()] if cache.exists() else []
    probe = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                            "stream=width,height:format=duration", "-of", "json", str(video)],
                           capture_output=True, text=True, check=True)
    info = json.loads(probe.stdout)
    vw, vh = info["streams"][0]["width"], info["streams"][0]["height"]
    end = int(float(info["format"]["duration"]))
    start = len(rows)
    if start >= end:
        return rows, vw, vh
    engine = RapidOCR(params={"Rec.lang_type": LangRec.JAPAN, "Global.log_level": "critical",
                              "Det.limit_type": "max", "Det.limit_side_len": 960})
    proc = subprocess.Popen(["ffmpeg", "-v", "error", "-threads", "4", "-ss", str(start), "-i", str(video),
                             "-vf", "fps=1", "-f", "rawvideo", "-pix_fmt", "bgr24", "-"], stdout=subprocess.PIPE)
    sw, sh = 960, round(vh * 960 / vw)  # stillness check only
    last, lines, began = None, [], time.time()
    with cache.open("a", encoding="utf-8") as out:
        for t in range(start, end):
            raw = proc.stdout.read(vw * vh * 3)
            if len(raw) < vw * vh * 3:
                break
            frame = np.frombuffer(raw, np.uint8).reshape(vh, vw, 3)
            small = cv2.resize(frame, (sw, sh), interpolation=cv2.INTER_AREA)
            blocks = cv2.resize(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (32, 18), interpolation=cv2.INTER_AREA).astype(float)
            still = last is not None and np.abs(blocks - last).max() < STILL
            if not still:
                res = engine(frame)
                lines = []
                if res.txts is not None:
                    for quad, text, conf in zip(res.boxes, res.txts, res.scores):
                        x0, y0 = quad.min(axis=0)
                        x1, y1 = quad.max(axis=0)
                        lines.append({"text": text, "conf": round(float(conf), 2),
                                      "box": [round(float(x0)), round(float(y0)), round(float(x1 - x0)), round(float(y1 - y0))]})
                last = blocks
            rows.append({"t": float(t), "lines": lines})
            out.write(json.dumps(rows[-1], ensure_ascii=False) + "\n")
            out.flush()
            if t % 60 == 0:
                rate = (t - start + 1) / (time.time() - began)
                print(f"  ocr {fmt(t)} / {fmt(end)}  {rate:.1f} f/s  eta {(end - t) / rate / 60:.1f} min",
                      file=sys.stderr, flush=True)
    proc.stdout.close()
    proc.wait()
    return rows, vw, vh


def sign_boxes(cues):
    """(start, end, kind, box) for every \\pos'd event: drawings as their box, text as a point."""
    out = []
    for c in cues:
        m = re.search(r"\\pos\(\s*(-?[\d.]+)\s*,\s*(-?[\d.]+)\s*\)", c["text"])
        if not m:
            continue
        x, y = float(m.group(1)), float(m.group(2))
        an = re.search(r"\\an(\d)", c["text"])
        an = int(an.group(1)) if an else 7
        d = re.search(r"\\p[1-9][^}]*\}([^{]*)", c["text"])
        if d:
            nums = [float(v) for v in re.findall(r"-?[\d.]+", d.group(1))]
            xs, ys = nums[0::2], nums[1::2]
            w, h = max(xs) - min(xs), max(ys) - min(ys)
            x0 = x + min(xs) - (w / 2 if an in (2, 5, 8) else w if an in (3, 6, 9) else 0)
            y0 = y + min(ys) - (h / 2 if an in (4, 5, 6) else h if an in (1, 2, 3) else 0)
            out.append((c["start"], c["end"], "drawing", [x0, y0, w, h]))
        else:
            out.append((c["start"], c["end"], "text", [x - 60, y - 60, 120, 120]))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("video", type=Path)
    ap.add_argument("ass", type=Path)
    ap.add_argument("--band", type=float, default=0.6, help="speech telops sit below this fraction of height")
    ap.add_argument("--min-px", type=int, default=400, help="min ring pixels (at 960 wide) for a speech telop")
    ap.add_argument("--max-dist", type=float, default=15, help="max hue distance (deg) to a speaker")
    ap.add_argument("--min-conf", type=float, default=0.6, help="drop OCR readings below this confidence")
    ap.add_argument("--persistent", type=float, default=120, help="seconds on screen to mark an item persistent")
    ap.add_argument("--max-telop", type=float, default=30, help="longest a talk telop stays up (seconds)")
    ap.add_argument("--crops", type=Path, help="write a crop PNG of every flagged item here")
    ap.add_argument("--json", type=Path, help="write the full item list here")
    ap.add_argument("--all", action="store_true", help="also list speech and covered items")
    args = ap.parse_args(argv)

    styles, cues = read_ass(args.ass)
    init = {s: hue_of(rgb) for s, rgb in speaker_groups(styles).items() if max(rgb) - min(rgb) >= 60}
    signs = sign_boxes(cues)
    dialogue = [(c["start"], c["end"]) for c in cues
                if not re.search(r"\\pos\(", c["text"]) and re.sub(r"\{[^}]*\}", "", c["text"]).strip()]

    cache = args.video.with_name(args.video.name + ".ocr.jsonl")
    rows, vw, vh = scan(args.video, cache)
    rings = load_scan(args.video, 0.25, args.band)
    centres = calibrate(rings["frames"], init, args.max_dist)
    k = 960 / vw

    def ring_under(t, box):
        """A speaker ring at least --min-px strong overlaps box's x-range within ±0.25 s of t."""
        step = rings["step"]
        for fr in rings["frames"][max(0, round((t - 0.25) / step)):round((t + 0.25) / step) + 1]:
            for c, x0, x1 in frame_rings(fr, centres, args.max_dist).values():
                if c >= args.min_px and x0 <= (box[0] + box[2]) * k and x1 >= box[0] * k:
                    return True
        return False

    items = []
    for row in rows:
        t = row["t"]
        for ln in row["lines"]:
            if ln["conf"] < args.min_conf or len(JP.findall(ln["text"])) < 2:
                continue
            key = norm(ln["text"])
            box = ln["box"]
            speech = box[1] + box[3] / 2 >= vh * args.band and ring_under(t, box)
            covered = any(a <= t <= b and overlap(box, sb, 0.2 if kind == "drawing" else 0.0)
                          for a, b, kind, sb in signs)
            subbed = any(a <= t <= b for a, b in dialogue)
            it = next((it for it in reversed(items) if t - it["last"] <= 2 and overlap(box, it["box"], 0.3)
                       and SequenceMatcher(None, key, it["key"]).ratio() >= 0.6), None)
            if it is None:
                it = {"key": key, "first": t, "last": t, "box": box, "texts": {}, "n": 0,
                      "speech": 0, "covered": 0, "subbed": 0}
                items.append(it)
            it["last"] = t
            it["n"] += 1
            it["speech"] += speech
            it["covered"] += covered
            it["subbed"] += subbed
            it["texts"][ln["text"]] = max(it["texts"].get(ln["text"], 0), ln["conf"])

    report = []
    for it in items:
        if it["n"] < 2 and len(it["key"]) < 4:
            continue  # one-off short reading: almost always OCR noise
        text = max(it["texts"], key=it["texts"].get)
        # Talk telops come and go with the line (<= 9 s in LeoNeed). Text sitting in one place for
        # longer is card/frame artwork, even when its colours match a speaker (Sekaraji's cyan card).
        if it["speech"] * 2 >= it["n"] and it["last"] - it["first"] + 1 <= args.max_telop:
            kind = "speech" if it["subbed"] * 2 >= it["n"] else "SPEECH-NO-SUB"
        elif it["covered"] * 2 >= it["n"]:
            kind = "covered"
        else:
            kind = "UNTRANSLATED"
        report.append({"kind": kind, "start": it["first"], "end": it["last"] + 1, "seconds": it["n"],
                       "persistent": False, "box": it["box"], "text": text})

    # Logos and watermarks get misread differently every time (初音ミク -> 初音气, 初意气, ...),
    # so they never merge on text. Group untranslated readings by screen position instead:
    # a spot that shows text for >= --persistent seconds in total is a fixture, listed once.
    spots = []
    for r in report:
        if r["kind"] != "UNTRANSLATED":
            continue
        spot = next((s for s in spots if overlap(r["box"], s["box"], 0.5)), None)
        if spot is None:
            spot = {"box": r["box"], "items": []}
            spots.append(spot)
        spot["items"].append(r)
    # OCR reads a small logo only now and then, so also count a spot whose readings are
    # spread over --persistent seconds (5+ separate readings), not just long-lived ones.
    fixtures = [s for s in spots if sum(r["seconds"] for r in s["items"]) >= args.persistent
                or (len(s["items"]) >= 5 and s["items"][-1]["end"] - s["items"][0]["start"] >= args.persistent)]
    for s in fixtures:
        for r in s["items"]:
            r["persistent"] = True

    counts = {k: sum(r["kind"] == k and not r["persistent"] for r in report)
              for k in ("speech", "covered", "SPEECH-NO-SUB", "UNTRANSLATED")}
    print(f"{len(rows)} s scanned: {counts['speech']} speech telops, {counts['covered']} covered by signs, "
          f"{counts['SPEECH-NO-SUB']} speech with no subtitle, {counts['UNTRANSLATED']} untranslated, "
          f"{len(fixtures)} persistent spots")
    flagged = [r for r in report if r["kind"] in ("SPEECH-NO-SUB", "UNTRANSLATED") and not r["persistent"]]
    shown = report if args.all else flagged
    for kind in ("SPEECH-NO-SUB", "UNTRANSLATED") + (("covered", "speech") if args.all else ()):
        sel = [r for r in shown if r["kind"] == kind and not r["persistent"]]
        if not sel:
            continue
        print(f"\n{kind}:")
        for r in sel:
            print(f"  {fmt(r['start'])}-{fmt(r['end'])}  {r['box']}  {r['text']}")
    if fixtures:
        print("\nPERSISTENT (logos / ribbons / watermarks — untranslated, usually fine to leave):")
        for s in fixtures:
            its = s["items"]
            secs = sum(r["seconds"] for r in its)
            sample = max(its, key=lambda r: r["seconds"])["text"]
            print(f"  {s['box']}  {secs} s over {fmt(its[0]['start'])}-{fmt(its[-1]['end'])}, "
                  f"{len(its)} readings, e.g. {sample}")
        flagged += [max(s["items"], key=lambda r: r["seconds"]) for s in fixtures]

    if args.crops:
        args.crops.mkdir(parents=True, exist_ok=True)
        for i, r in enumerate(flagged):
            x, y, w, h = r["box"]
            pad = 40
            x0, y0 = max(0, x - pad), max(0, y - pad)
            w1, h1 = min(vw - x0, w + 2 * pad), min(vh - y0, h + 2 * pad)
            kind = "PERSISTENT" if r["persistent"] else r["kind"]
            name = f"{i:03d}_{int(r['start']) // 60:02d}m{int(r['start']) % 60:02d}s_{kind}.png"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(r["start"] + 0.5), "-i", str(args.video),
                            "-frames:v", "1", "-vf", f"crop={w1}:{h1}:{x0}:{y0}", str(args.crops / name)], check=True)
        print(f"\nwrote {len(flagged)} crops to {args.crops}")
    if args.json:
        args.json.write_text(json.dumps(report, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"wrote {args.json}")


if __name__ == "__main__":
    main()
