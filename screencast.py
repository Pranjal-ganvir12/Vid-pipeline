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
    for pdf in a.pdf:
        if len(a.pdf) > 1:
            print(f"== {pdf}")
        for page, y, text in pdf_lines(path(pdf)):
            if pattern is None or pattern.search(text):
                print(f"page {page:>2}  y {y:>4}  {text[:100]}")


# ---------------------------------------------------------------- render
def load_config(cfg_path):
    """Config gives one PDF ("pdf": path) or several ("pdfs": {name: path}); first one opens first."""
    cfg = json.loads(path(cfg_path).read_text())
    base = path(cfg_path).parent

    def resolve(p):
        p = path(p)
        return p if p.is_absolute() else (base / p).resolve()

    if "pdfs" in cfg:
        cfg["pdfs"] = {name: resolve(p) for name, p in cfg["pdfs"].items()}
    elif "pdf" in cfg:
        cfg["pdfs"] = {"main": resolve(cfg["pdf"])}
    else:
        sys.exit('Config needs "pdf" or "pdfs"')
    for name, p in cfg["pdfs"].items():
        if not p.exists():
            sys.exit(f"PDF not found for {name!r}: {p}")
    cfg["audio"], cfg["out"] = resolve(cfg["audio"]), resolve(cfg["out"])
    cfg.setdefault("scroll_seconds", 1.4)
    return cfg


def resolve_keyframes(cfg):
    """Each keyframe: t, optional doc (defaults to the first PDF), and page+y or find(+pad)."""
    names = list(cfg["pdfs"])
    lines = {}
    out = []
    for k in cfg["keyframes"]:
        doc = k.get("doc", names[0])
        if doc not in cfg["pdfs"]:
            sys.exit(f"Keyframe at {k['t']}s: unknown doc {doc!r}; config has {names}")
        if "find" in k:
            if doc not in lines:
                lines[doc] = list(pdf_lines(cfg["pdfs"][doc]))
            hit = next(((p, y) for p, y, t in lines[doc] if k["find"] in t), None)
            if hit is None:
                sys.exit(f"Keyframe at {k['t']}s: text not found in {doc!r}: {k['find']!r}")
            page, y = hit[0], hit[1] - k.get("pad", 14)
        else:
            page, y = k["page"], k["y"]
        out.append((float(k["t"]), doc, page, max(y, 0)))
    times = [k[0] for k in out]
    if times != sorted(times):
        sys.exit("Keyframe times must be in increasing order")
    return out


def page_sizes(pdf):
    """[(width_pt, height_pt), ...] for every page, so A4, Letter and slides all keep their shape."""
    info = subprocess.check_output(["pdfinfo", "-f", "1", "-l", "100000", str(pdf)], text=True)
    sizes = re.findall(r"Page\s+\d+ size:\s+([\d.]+) x ([\d.]+)", info)
    return [(float(w), float(h)) for w, h in sizes]


class Document:
    """All pages of one PDF stacked vertically at PAGE_W wide, on a grey viewer background."""

    def __init__(self, pdf):
        import numpy as np
        from PIL import Image
        sizes = page_sizes(pdf)
        self.scales = [PAGE_W / w for w, _ in sizes]
        heights = [round(h * s) for (_, h), s in zip(sizes, self.scales)]
        self.tops = []
        y = GAP
        for h in heights:
            self.tops.append(y)
            y += h + GAP
        canvas = Image.new("RGB", (W, y + H), BG)
        with tempfile.TemporaryDirectory() as tmp:
            for i, h in enumerate(heights, 1):
                run(["pdftoppm", "-png", "-f", str(i), "-l", str(i), "-singlefile",
                     "-scale-to-x", str(PAGE_W), "-scale-to-y", str(h), str(pdf), f"{tmp}/p{i}"])
                canvas.paste(Image.open(f"{tmp}/p{i}.png").convert("RGB"), ((W - PAGE_W) // 2, self.tops[i - 1]))
        self.pixels = np.asarray(canvas)
        self.max_top = self.pixels.shape[0] - H

    def top_for(self, page, y_pt):
        if not 1 <= page <= len(self.tops):
            sys.exit(f"Page {page} out of range (document has {len(self.tops)} pages)")
        top = self.tops[page - 1] + round(y_pt * self.scales[page - 1]) - GAP
        return min(max(top, 0), self.max_top)


def ease(u):
    return 4 * u ** 3 if u < 0.5 else 1 - (-2 * u + 2) ** 3 / 2


def view_at(t, stops, seconds):
    """(doc, top) at time t. Within one PDF, ease into each stop centred on its time.
    Switching PDFs is an instant cut at the keyframe time, like changing windows."""
    _, doc, y = stops[0]
    for (_, d0, y0), (t1, d1, y1) in zip(stops, stops[1:]):
        if d1 != d0:
            if t < t1:
                return doc, y
        else:
            start = t1 - seconds / 2
            if t < start:
                return doc, y
            if t < start + seconds:
                return doc, y0 + (y1 - y0) * ease((t - start) / seconds)
        doc, y = d1, y1
    return doc, y


def cmd_render(a):
    cfg = load_config(a.config)
    keyframes = resolve_keyframes(cfg)
    used = list(dict.fromkeys(d for _, d, _, _ in keyframes))
    docs = {name: Document(cfg["pdfs"][name]) for name in used}
    stops = [(t, d, docs[d].top_for(p, y)) for t, d, p, y in keyframes]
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
        doc, top = view_at(i / FPS, stops, cfg["scroll_seconds"])
        top = round(top)
        ff.stdin.write(docs[doc].pixels[top:top + H].tobytes())
        if i % (FPS * 60) == 0:
            print(f"{i // (FPS * 60)} of {int(duration // 60)} min", file=sys.stderr)
    ff.stdin.close()
    if ff.wait():
        sys.exit("ffmpeg failed")
    size_mb = out.stat().st_size / 1e6
    print(f"Wrote {out} ({duration / 60:.1f} min, {size_mb:.0f} MB, {len(docs)} PDF(s))")


# ---------------------------------------------------------------- check
def cmd_check(a):
    from PIL import Image
    cfg = load_config(a.config)
    times = [k[0] + cfg["scroll_seconds"] for k in resolve_keyframes(cfg)]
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
    l.add_argument("pdf", nargs="+")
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
