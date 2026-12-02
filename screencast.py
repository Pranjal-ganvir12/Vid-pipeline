#!/usr/bin/env python3
"""Turn a PDF and a voice-over into a screencast that scrolls in sync with the speech.

Pipeline:
  1. transcribe  audio -> timestamped transcript (whisper.cpp, runs offline)
  2. locate      list every heading/line in the PDF with its page and y position
  3. (you)       write a config: at time T, scroll so page P, y Y is at the top
  4. render      PDF + audio + config -> MP4 (1280x720, smooth eased scrolls)
  5. check       grab a frame just after every scroll into a contact sheet

Run `python3 screencast.py <step> -h` for options.
"""
import argparse
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent
MODELS = ROOT / "models"
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-{name}.bin"

W, H, FPS = 1280, 720, 30
PAGE_W = 1120          # page width in px; leaves a grey margin like a PDF viewer
GAP = 18               # grey gap between pages
BG = (82, 86, 89)


def path(p):
    return Path(p).expanduser()


def run(cmd, **kw):
    return subprocess.run(cmd, check=True, **kw)


def duration_of(media):
    out = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                   "-of", "csv=p=0", str(media)])
    return float(out)


# ---------------------------------------------------------------- transcribe
def cmd_transcribe(a):
    model = MODELS / f"ggml-{a.model}.bin"
    if not model.exists():
        MODELS.mkdir(exist_ok=True)
        print(f"Downloading whisper model {a.model} ...", file=sys.stderr)
        urllib.request.urlretrieve(MODEL_URL.format(name=a.model), model)
    out = path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        wav = Path(tmp) / "audio16k.wav"
        run(["ffmpeg", "-v", "error", "-y", "-i", str(path(a.audio)), "-ar", "16000", "-ac", "1", str(wav)])
        run(["whisper-cli", "-m", str(model), "-f", str(wav), "-l", "en", "-osrt", "-of", str(out),
             "-t", str(a.threads)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    srt = out.with_suffix(".srt")
    for block in srt.read_text().strip().split("\n\n"):
        lines = block.split("\n")
        print(lines[1][:8], " ".join(lines[2:]))
    print(f"\nWrote {srt}", file=sys.stderr)


# ---------------------------------------------------------------- locate
def pdf_lines(pdf):
    """Yield (page, y_points, text) for every text line in the PDF."""
    with tempfile.TemporaryDirectory() as tmp:
        html = Path(tmp) / "bbox.html"
        run(["pdftotext", "-bbox", str(pdf), str(html)])
        pages = re.split(r"<page ", html.read_text())[1:]
    for pi, page in enumerate(pages, 1):
        rows = {}
        for x, y, w in re.findall(r'<word xMin="([\d.]+)" yMin="([\d.]+)"[^>]*>([^<]*)</word>', page):
            rows.setdefault(round(float(y)), []).append((float(x), w))
        for y in sorted(rows):
            yield pi, y, " ".join(w for _, w in sorted(rows[y]))


def cmd_locate(a):
    pattern = re.compile(a.grep, re.I) if a.grep else None
    for page, y, text in pdf_lines(path(a.pdf)):
        if pattern is None or pattern.search(text):
            print(f"page {page:>2}  y {y:>4}  {text[:100]}")


# ---------------------------------------------------------------- render
def load_config(cfg_path):
    cfg = json.loads(path(cfg_path).read_text())
    base = path(cfg_path).parent
    for key in ("pdf", "audio", "out"):
        p = path(cfg[key])
        cfg[key] = p if p.is_absolute() else (base / p).resolve()
    cfg.setdefault("scroll_seconds", 1.4)
    return cfg


def resolve_keyframes(cfg):
    """A keyframe gives either page+y directly, or find (text) and an optional pad above it."""
    lines = None
    out = []
    for k in cfg["keyframes"]:
        if "find" in k:
            lines = lines if lines is not None else list(pdf_lines(cfg["pdf"]))
            hit = next(((p, y) for p, y, t in lines if k["find"] in t), None)
            if hit is None:
                sys.exit(f"Keyframe at {k['t']}s: text not found in PDF: {k['find']!r}")
            page, y = hit[0], hit[1] - k.get("pad", 14)
        else:
            page, y = k["page"], k["y"]
        out.append((float(k["t"]), page, max(y, 0)))
    if [t for t, _, _ in out] != sorted(t for t, _, _ in out):
        sys.exit("Keyframe times must be in increasing order")
    return out


def build_document(pdf):
    import numpy as np
    from PIL import Image
    scale = PAGE_W / 612
    page_h = round(792 * scale)
    with tempfile.TemporaryDirectory() as tmp:
        run(["pdftoppm", "-png", "-scale-to-x", str(PAGE_W), "-scale-to-y", str(page_h),
             str(pdf), f"{tmp}/p"])
        files = sorted(Path(tmp).glob("p-*.png"))
        doc = Image.new("RGB", (W, len(files) * (page_h + GAP) + GAP + H), BG)
        for i, f in enumerate(files):
            doc.paste(Image.open(f).convert("RGB"), ((W - PAGE_W) // 2, GAP + i * (page_h + GAP)))
    return np.asarray(doc), scale, page_h


def ease(u):
    return 4 * u ** 3 if u < 0.5 else 1 - (-2 * u + 2) ** 3 / 2


def scroll_at(t, stops, seconds):
    """Hold at each stop; ease into the next one, centred on its keyframe time."""
    y = stops[0][1]
    for (_, y0), (t1, y1) in zip(stops, stops[1:]):
        start, end = t1 - seconds / 2, t1 + seconds / 2
        if t < start:
            return y
        if t < end:
            return y0 + (y1 - y0) * ease((t - start) / seconds)
        y = y1
    return y


def cmd_render(a):
    cfg = load_config(a.config)
    keyframes = resolve_keyframes(cfg)
    doc, scale, page_h = build_document(cfg["pdf"])
    max_top = doc.shape[0] - H
    stops = [(t, min(max(GAP + (p - 1) * (page_h + GAP) + round(y * scale) - GAP, 0), max_top))
             for t, p, y in keyframes]
    duration = duration_of(cfg["audio"])
    out = cfg["out"]
    out.parent.mkdir(parents=True, exist_ok=True)
    ff = subprocess.Popen([
        "ffmpeg", "-v", "error", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
        "-i", str(cfg["audio"]), "-map", "0:v", "-map", "1:a",
        "-c:v", "libx264", "-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p", "-tune", "stillimage",
        "-c:a", "aac", "-b:a", "128k", "-shortest", "-movflags", "+faststart", str(out)],
        stdin=subprocess.PIPE)
    for i in range(int(duration * FPS) + 1):
        top = round(scroll_at(i / FPS, stops, cfg["scroll_seconds"]))
        ff.stdin.write(doc[top:top + H].tobytes())
        if i % (FPS * 60) == 0:
            print(f"{i // (FPS * 60)} of {int(duration // 60)} min", file=sys.stderr)
    ff.stdin.close()
    if ff.wait():
        sys.exit("ffmpeg failed")
    size_mb = out.stat().st_size / 1e6
    print(f"Wrote {out} ({duration / 60:.1f} min, {size_mb:.0f} MB)")


# ---------------------------------------------------------------- check
def cmd_check(a):
    from PIL import Image
    cfg = load_config(a.config)
    times = [t + cfg["scroll_seconds"] for t, _, _ in resolve_keyframes(cfg)]
    sheet_path = path(a.out)
    with tempfile.TemporaryDirectory() as tmp:
        frames = []
        for i, t in enumerate(times):
            f = Path(tmp) / f"{i:03}.png"
            run(["ffmpeg", "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(cfg["out"]),
                 "-frames:v", "1", "-vf", "scale=640:-1", str(f)])
            frames.append(Image.open(f).copy())
    cols = 3
    w, h = frames[0].size
    sheet = Image.new("RGB", (w * cols, h * ((len(frames) + cols - 1) // cols)), "white")
    for i, im in enumerate(frames):
        sheet.paste(im, ((i % cols) * w, (i // cols) * h))
    sheet.save(sheet_path)
    print(f"Wrote {sheet_path} ({len(frames)} frames, one after each scroll)")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="step", required=True)

    t = sub.add_parser("transcribe", help="audio -> timestamped transcript")
    t.add_argument("audio")
    t.add_argument("--out", default="build/transcript", help="output path without extension")
    t.add_argument("--model", default="small.en", help="whisper.cpp model name (base.en is faster)")
    t.add_argument("--threads", type=int, default=8)
    t.set_defaults(fn=cmd_transcribe)

    l = sub.add_parser("locate", help="list PDF lines with page and y, to write keyframes")
    l.add_argument("pdf")
    l.add_argument("--grep", help="only lines matching this regex, e.g. '^\\d+(\\.\\d+)? '")
    l.set_defaults(fn=cmd_locate)

    r = sub.add_parser("render", help="config -> MP4")
    r.add_argument("config")
    r.set_defaults(fn=cmd_render)

    c = sub.add_parser("check", help="contact sheet of a frame after every scroll")
    c.add_argument("config")
    c.add_argument("--out", default="build/check.png")
    c.set_defaults(fn=cmd_check)

    a = p.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
