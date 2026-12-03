"""Simple video downloader powered by yt-dlp.

Usage:
    python download.py <url> [url ...]
    python download.py <url> --audio-only        # extract audio as mp3
    python download.py video.mp4                 # convert a local file to mp3
    python download.py <url> -o D:/videos        # output directory
    python download.py --batch urls.txt          # read urls from a file
"""

import argparse
import json
import os
import re
import subprocess
import sys
import threading

if sys.stdout is not None:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr is not None:
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
from datetime import datetime
from pathlib import Path

import imageio_ffmpeg
from yt_dlp import YoutubeDL

def _load_version():
    try:
        if getattr(sys, "frozen", False):
            for base in (Path(sys._MEIPASS), Path(sys.executable).parent):
                p = base / "version.json"
                if p.exists():
                    return json.loads(p.read_text())["version"]
            return "1.0.0"
        p = Path(__file__).resolve().parent / "version.json"
        return json.loads(p.read_text())["version"]
    except Exception:
        return "1.0.0"


__version__ = _load_version()
LOG_PATH = Path.home() / ".video_downloader.log"


def log_failure(url, err):
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {url}\n    {err}\n")


def find_ffmpeg():
    """Locate ffmpeg: a loose ffmpeg.exe beside a packaged exe wins,
    otherwise fall back to the imageio-ffmpeg bundled binary."""
    if getattr(sys, "frozen", False):
        sibling = Path(sys.executable).parent / "ffmpeg.exe"
        if sibling.exists():
            return str(sibling)
    return imageio_ffmpeg.get_ffmpeg_exe()


# Google Drive File Stream (and NTFS generally) caps filename components at
# 255 UTF-16 units, but the Drive mount enforces ~255 UTF-8 *bytes* and rejects
# longer names with Errno 22. yt-dlp's outtmpl precision truncates characters,
# not bytes, so a CJK-heavy title can be 3x over the byte limit. Patch
# prepare_filename to byte-truncate the stem, leaving headroom for the
# ".f<id>v.mp4.part" suffixes yt-dlp appends during fragment downloads.
_NAME_BYTE_CAP = 190


def _utf8_truncate(s, limit):
    if len(s.encode("utf-8")) <= limit:
        return s
    return s.encode("utf-8")[:limit].decode("utf-8", errors="ignore").rstrip(" .")


_orig_prepare_filename = YoutubeDL.prepare_filename


def _prepare_filename_bytesafe(self, info, *args, **kwargs):
    path = _orig_prepare_filename(self, info, *args, **kwargs)
    parent, name = os.path.split(path)
    stem, ext = os.path.splitext(name)
    stem = _utf8_truncate(stem, _NAME_BYTE_CAP - len(ext.encode("utf-8")))
    fixed = stem + ext
    return os.path.join(parent, fixed) if parent else fixed


YoutubeDL.prepare_filename = _prepare_filename_bytesafe


class Logger:
    def debug(self, msg):
        pass

    def warning(self, msg):
        if "JavaScript runtime" not in msg:
            print(msg, file=sys.stderr)

    def error(self, msg):
        print(msg, file=sys.stderr)


def describe_str(info):
    dur = info.get("duration")
    dur_str = f"{dur // 60}:{dur % 60:02d}" if dur else "?"
    views = info.get("view_count")
    views_str = f"{views:,}" if views else "?"
    who = info.get("uploader") or info.get("channel") or info.get("channel_id") or "?"
    return f"{info.get('title', '?')}\n{who} | {dur_str} | {views_str} views"


def describe(info):
    print(f"  {describe_str(info).replace(chr(10), chr(10) + '  ')}")


def confirm(ydl, query, assume_yes):
    info = ydl.extract_info(f"ytsearch5:{query}", download=False)
    entries = list(info.get("entries") or [])
    entry = next((e for e in entries if "watch?v=" in (e.get("url") or "")), None)
    if not entry:
        print("  no video found in search results")
        return None
    describe(entry)
    try:
        ans = input("  Download? [Y/n] ").strip().lower()
    except EOFError:
        return None
    if assume_yes or ans != "n":
        return entry.get("url")
    return None


_DURATION_RE = re.compile(r"Duration: (\d+):(\d+):([\d.]+)")

# ffmpeg is a console-subsystem exe: when the GUI runs under pythonw (no
# console), Windows allocates a fresh console window per spawn. Suppress it.
if sys.platform == "win32":
    _SI = subprocess.STARTUPINFO()
    _SI.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    _HIDE = {"startupinfo": _SI, "creationflags": subprocess.CREATE_NO_WINDOW}
else:
    _HIDE = {}


def _last_line(text):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    return lines[-1] if lines else ""


def _media_duration(path):
    """Duration in seconds parsed from the `ffmpeg -i` banner, or None."""
    try:
        proc = subprocess.run([find_ffmpeg(), "-hide_banner", "-i", str(path)],
                              capture_output=True, text=True, timeout=30, **_HIDE)
        m = _DURATION_RE.search(proc.stderr or "")
        if m:
            h, mnt, s = m.groups()
            return int(h) * 3600 + int(mnt) * 60 + float(s)
    except Exception:
        pass
    return None


def _run_ffmpeg(cmd, src, out, progress_hook):
    """Run an ffmpeg command, feeding 0-100 progress to the hook if given."""
    if not progress_hook:
        proc = subprocess.run(cmd, capture_output=True, text=True, **_HIDE)
        if proc.returncode != 0:
            raise RuntimeError(_last_line(proc.stderr) or "ffmpeg failed")
        return out

    duration = _media_duration(src)
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, encoding="utf-8", errors="replace", **_HIDE)
    err_tail = []
    state = {}

    def _drain():
        for line in proc.stderr:
            err_tail.append(line)
            # Backup duration source: the converting ffmpeg prints the input
            # duration in its banner before encoding starts.
            if "duration" not in state:
                m = _DURATION_RE.search(line)
                if m:
                    h, mnt, s = m.groups()
                    state["duration"] = int(h) * 3600 + int(mnt) * 60 + float(s)

    drain = threading.Thread(target=_drain, daemon=True)
    drain.start()
    for line in proc.stdout:
        if not line.startswith("out_time="):
            continue
        try:
            h, mnt, s = line[9:].strip().split(":")
            pos = int(h) * 3600 + int(mnt) * 60 + float(s)
        except ValueError:
            continue
        dur = duration or state.get("duration")
        pct = min(pos / dur * 100, 99.9) if dur else 0.0
        progress_hook(pct)
    proc.wait()
    drain.join()
    if proc.returncode != 0:
        raise RuntimeError(_last_line("".join(err_tail)) or "ffmpeg failed")
    progress_hook(100)
    return out


def _convert_cmd(src, out, progress_hook, *codec_args):
    progress = ["-progress", "pipe:1", "-stats_period", "0.2"] if progress_hook else []
    return [find_ffmpeg(), "-y", "-nostats", *progress, "-i", str(src),
            *codec_args, str(out)]


def convert_to_mp3(src, out_dir="downloads", progress_hook=None):
    """Extract audio from a local media file as mp3 at 192 kbps.

    progress_hook, when given, is called with a 0-100 percentage derived
    from ffmpeg's output timestamps."""
    src = Path(src)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    out = Path(out_dir) / (src.stem + ".mp3")
    cmd = _convert_cmd(src, out, progress_hook,
                       "-vn", "-codec:a", "libmp3lame", "-b:a", "192k")
    return _run_ffmpeg(cmd, src, out, progress_hook)


def convert_to_mp4(src, out_dir="downloads", progress_hook=None, crf=None):
    """Convert a local video (e.g. mov) to mp4.

    crf=None (default): remux with stream copy — fast and lossless — falling
    back to a re-encode for codecs mp4 cannot hold. crf=18-28: always
    re-encode to h264 at that quality (higher crf = smaller, lower quality).
    Same progress_hook contract as convert_to_mp3."""
    src = Path(src)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    out = Path(out_dir) / (src.stem + ".mp4")
    if crf is None:
        cmd = _convert_cmd(src, out, progress_hook,
                           "-c", "copy", "-movflags", "+faststart")
        try:
            return _run_ffmpeg(cmd, src, out, progress_hook)
        except RuntimeError:
            crf = 23
    cmd = _convert_cmd(src, out, progress_hook,
                       "-c:v", "libx264", "-preset", "fast", "-crf", str(crf),
                       "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart")
    return _run_ffmpeg(cmd, src, out, progress_hook)


def is_local_media(s):
    s = s.strip().strip('"')
    return os.path.isfile(s) and not s.startswith(("http://", "https://"))


def build_opts(out_dir="downloads", audio_only=False, quality=None,
               progress_hook=None):
    opts = {
        "outtmpl": str(Path(out_dir) / "%(title).100s.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "logger": Logger(),
        "progress_hooks": [progress_hook or cli_progress_hook],
        "postprocessors": [],
        "ffmpeg_location": find_ffmpeg(),
        # YouTube requires sign-in cookies to pass its bot check, and a JS
        # runtime (node >=22) plus yt-dlp-ejs to solve signature challenges.
        "cookiesfrombrowser": ("firefox",),
        "js_runtimes": {"node": {}},
    }

    if audio_only:
        opts["format"] = "bestaudio/best"
        opts["postprocessors"].append({
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        })
    else:
        q = 1080 if quality is None else quality
        # Portrait videos have height > width, so cap whichever dimension is
        # the short side; fall back to best so exotic format lists still work.
        opts["format"] = ("bestvideo+bestaudio/best" if q == 0 else
                          f"bestvideo[height<={q}]+bestaudio/"
                          f"bestvideo[width<={q}]+bestaudio/"
                          "bestvideo+bestaudio/best")
        opts["merge_output_format"] = "mp4"
    return opts


def search(query, limit=5):
    """Return yt-dlp search entries for a query (no download)."""
    with YoutubeDL({"quiet": True, "extract_flat": True, "logger": Logger()}) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
    return list(info.get("entries") or [])


def download(urls, out_dir="downloads", audio_only=False, quality=None,
             assume_yes=False, progress_hook=None, item_hook=None):
    opts = build_opts(out_dir, audio_only, quality, progress_hook)
    Path(out_dir).mkdir(parents=True, exist_ok=True)

    failed = []
    with YoutubeDL(opts) as ydl:
        for i, url in enumerate(urls, 1):
            if item_hook:
                item_hook(i, len(urls), url)
            try:
                if is_local_media(url):
                    path = url.strip().strip('"')
                    print(f"  converting: {path}")
                    out = convert_to_mp3(path, out_dir)
                    print(f"  done -> {out}")
                    if progress_hook:
                        progress_hook({"status": "finished",
                                       "filename": str(out)})
                    continue
                if not url.startswith(("http://", "https://")):
                    url = confirm(ydl, url, assume_yes)
                    if not url:
                        print("  skipped\n")
                        continue
                ydl.download([url])
            except Exception as e:
                print(f"\nFAILED: {url} ({e})")
                failed.append((url, str(e)))
                log_failure(url, e)
    return failed


def cli_progress_hook(d):
    if d["status"] == "downloading":
        pct = d.get("_percent_str", "?").strip()
        spd = d.get("_speed_str", "").strip()
        eta = d.get("_eta_str", "").strip()
        print(f"\r  {pct} @ {spd} ETA {eta}   ", end="", flush=True)
    elif d["status"] == "finished":
        print(f"\r  done -> {d['filename']}")


def main():
    p = argparse.ArgumentParser(description="Download videos with yt-dlp")
    p.add_argument("--version", action="version",
                   version=f"%(prog)s {__version__}")
    p.add_argument("urls", nargs="*",
                   help="video URL(s), local media file(s) to convert, or a search term")
    p.add_argument("--batch", metavar="FILE", help="text file with one URL per line")
    p.add_argument("-o", "--out", default="downloads", help="output directory")
    p.add_argument("--audio-only", action="store_true", help="extract audio as mp3")
    p.add_argument("-q", "--quality", type=int, metavar="MAX_HEIGHT",
                   help="max video height (default 1080; 0 = best available)")
    p.add_argument("-y", "--yes", action="store_true",
                   help="skip the confirm prompt for search terms")
    args = p.parse_args()

    urls = list(args.urls)
    if args.batch:
        urls += [l.strip() for l in Path(args.batch).read_text().splitlines()
                 if l.strip() and not l.startswith("#")]
    if not urls:
        p.error("no URLs given (pass URLs as arguments or use --batch)")

    failed = download(urls, args.out, args.audio_only, args.quality, args.yes)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
