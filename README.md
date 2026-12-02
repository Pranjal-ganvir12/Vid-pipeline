# Vid-pipeline: PDF + voice-over → synced screencast

Turns a PDF and an audio recording into an MP4 that scrolls through the PDF as the speaker
reaches each section. No overlays or highlights: it looks like a plain screen share of a PDF viewer.

Built for the CSE 360 TP3 Requirements Screencast (`configs/requirements-screencast.json`).

## Requirements

macOS with Homebrew:

```bash
brew install ffmpeg poppler whisper-cpp
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

## Pipeline

| Step | Command | Output |
|---|---|---|
| 1. Transcribe | `.venv/bin/python screencast.py transcribe "audio.m4a"` | `build/transcript.srt` with a timestamp per line. Runs offline; downloads the whisper model (`small.en`, 466 MB) into `models/` the first time |
| 2. Locate | `.venv/bin/python screencast.py locate doc.pdf --grep '^\d+(\.\d+)? '` | Page and y position (in points) of every heading, to aim the scrolls |
| 3. Config | edit a file in `configs/` | One keyframe per topic change: time from the transcript, page and y from step 2 |
| 4. Render | `.venv/bin/python screencast.py render configs/x.json` | The MP4: 1280×720, 30 fps, H.264 + AAC |
| 5. Check | `.venv/bin/python screencast.py check configs/x.json` | `build/check.png`, one frame just after each scroll |

Or run everything for the TP3 video with `make` (`make transcribe`, `make render`, `make check`).

## Config format

One PDF:

```json
{
  "pdf": "~/path/doc.pdf",
  "audio": "~/path/voice.m4a",
  "out": "../build/Video.mp4",
  "scroll_seconds": 1.4,
  "keyframes": [
    {"t": 0.0,  "page": 1, "y": 0},
    {"t": 33.0, "page": 4, "y": 62, "note": "0:35 'we're in section 4.3'"},
    {"t": 63.0, "find": "CL-3 (received", "pad": 14}
  ]
}
```

Several PDFs: name them under `pdfs` and say which one each keyframe shows with `doc`.
Keyframes without `doc` use the first PDF listed.

```json
{
  "pdfs": {
    "arch":   "~/cse360-tp3/Architecture.pdf",
    "design": "~/cse360-tp3/Detailed Design.pdf"
  },
  "audio": "~/Desktop/design audio.m4a",
  "out": "../build/Design Screencast.mp4",
  "keyframes": [
    {"t": 0,   "doc": "arch",   "page": 1, "y": 0},
    {"t": 60,  "doc": "arch",   "find": "A4"},
    {"t": 240, "doc": "design", "find": "D1. Use-case diagram"},
    {"t": 300, "doc": "design", "find": "D4"}
  ]
}
```

- `t`: seconds into the audio. A scroll within one PDF is centred on `t`, so it starts `scroll_seconds / 2` early.
- `doc`: which PDF is on screen. Changing `doc` is an instant cut at `t`, like switching windows in a screen share. Each PDF remembers nothing; give the page and position you want to land on.
- `page` + `y`: the point of the PDF (in points, from `locate`) that should be at the top of the frame.
- `find` (instead of page + y): the first line in that PDF containing the text, minus `pad` points (default 14) so the heading isn't flush with the top edge.
- `note`: free text, ignored. Recording the transcript line that justified the time makes later fixes easy.
- Relative paths are resolved from the config file's folder.

Pages keep their real size and shape (Letter, A4, landscape slides); each is scaled to the same width.
`locate` takes several PDFs at once: `screencast.py locate a.pdf b.pdf --grep '^D\d'`.

To fix a scroll that is early or late, change its `t` and re-run `render` (about 40 seconds for 9 minutes of video).

## Limits

- PDFs only. Eclipse, web pages, or running programs still need a real screen recording.
- The keyframe config is written by hand from the transcript; nothing matches speech to sections automatically.

## What is not in the repo

Audio, PDFs, rendered videos, and whisper models are git-ignored. The audio is a personal
recording and the PDF belongs to the TP3 team repo, so the config points at local copies.
