#!/usr/bin/env python3
"""
normalize.py - even out the volume of movies and TV shows.

Quiet dialogue gets louder, explosions and music get quieter, and the whole
file ends up at a consistent, comfortable loudness. Video and subtitles are
copied untouched; only the audio track(s) are re-encoded. The original file
is replaced once the new one has been written and checked.

Run with no arguments for a small window to pick a file or folder, or:
    python3 normalize.py movie.mkv
    python3 normalize.py "/path/to/Season 1"
    python3 normalize.py ~/Videos --recursive --strength strong --stereo

Requires Python 3.8+. On first run, a private copy of ffmpeg/ffprobe for your
OS is downloaded into ./bin/ next to this script (nothing is installed
system-wide). The launchers (normalize.command / .sh / .bat) also fetch a
private Python into ./runtime/ if the computer doesn't have one.

How it works (per audio track):
    1. Dynamic levelling (ffmpeg `acompressor` + `dynaudnorm`) shrinks the
       gap between quiet and loud passages.
    2. Two-pass EBU R128 loudness normalisation (ffmpeg `loudnorm`) measures
       the result and applies one exact gain so the track lands on the
       target loudness (default -16 LUFS) with peaks kept below -1.5 dBTP.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
from pathlib import Path

VIDEO_EXTENSIONS = {
    ".mkv", ".mp4", ".m4v", ".mov", ".avi", ".wmv", ".ts", ".m2ts",
    ".mts", ".webm", ".flv", ".mpg", ".mpeg",
}

# Tag written into every processed file so it is never processed twice.
MARKER_TAG = "AUDIO_NORMALIZED"

# How hard to squeeze the quiet/loud difference.
#   dynaudnorm: f = frame length (ms), g = smoothing window (frames, odd),
#               m = max gain boost, p = peak target
#   acompressor: catches short, sudden peaks (gunshots, slams)
PRESETS = {
    # Gentle: only evens out scene-to-scene differences (~15 s window).
    "light": "dynaudnorm=f=500:g=31:p=0.9:m=5",
    # Default: evens out within scenes (~5 s window) and tames sharp peaks.
    "medium": (
        "acompressor=threshold=-24dB:ratio=2.5:attack=10:release=300:makeup=2,"
        "dynaudnorm=f=250:g=21:p=0.9:m=10"
    ),
    # Night mode: very flat, whispers and explosions end up close together.
    "strong": (
        "acompressor=threshold=-30dB:ratio=4:attack=5:release=200:makeup=4,"
        "dynaudnorm=f=150:g=15:p=0.9:m=20"
    ),
}


class Fatal(Exception):
    """An error that stops the whole run (shown to the user, no traceback)."""


# --------------------------------------------------------------------------
# Output: works for both the terminal and the GUI log window
# --------------------------------------------------------------------------

class TerminalLog:
    """`temp` lines (progress) are overwritten by whatever is logged next."""

    def __init__(self):
        self.temp_len = 0

    def __call__(self, msg, temp=False):
        if self.temp_len:
            msg = "\r" + msg.ljust(self.temp_len)
        print(msg, end="" if temp else "\n", flush=True)
        self.temp_len = len(msg.lstrip("\r")) if temp else 0


log = TerminalLog()


def fmt_time(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


# --------------------------------------------------------------------------
# Self-contained ffmpeg: downloaded once into ./bin/<os>-<arch>/
# --------------------------------------------------------------------------

FFMPEG = "ffmpeg"
FFPROBE = "ffprobe"

BIN_ROOT = Path(__file__).resolve().parent / "bin"

_RIEDL = "https://ffmpeg.martin-riedl.de/redirect/latest"
_BTBN = "https://github.com/BtbN/FFmpeg-Builds/releases/download/latest"

# For each platform: list of (archive URL, checksum URL, checksum filename).
# Martin Riedl's builds ship ffmpeg and ffprobe as separate zips with a
# "<zip>.sha256" next to each; BtbN's Windows zip holds both, and the release
# has one shared checksums file.
DOWNLOADS = {
    "macos-arm64": [
        (f"{_RIEDL}/macos/arm64/snapshot/ffmpeg.zip", None, None),
        (f"{_RIEDL}/macos/arm64/snapshot/ffprobe.zip", None, None),
    ],
    "macos-x64": [
        (f"{_RIEDL}/macos/amd64/release/ffmpeg.zip", None, None),
        (f"{_RIEDL}/macos/amd64/release/ffprobe.zip", None, None),
    ],
    "linux-x64": [
        (f"{_RIEDL}/linux/amd64/release/ffmpeg.zip", None, None),
        (f"{_RIEDL}/linux/amd64/release/ffprobe.zip", None, None),
    ],
    "linux-arm64": [
        (f"{_RIEDL}/linux/arm64/release/ffmpeg.zip", None, None),
        (f"{_RIEDL}/linux/arm64/release/ffprobe.zip", None, None),
    ],
    "windows-x64": [
        (f"{_BTBN}/ffmpeg-master-latest-win64-gpl.zip",
         f"{_BTBN}/checksums.sha256", "ffmpeg-master-latest-win64-gpl.zip"),
    ],
    "windows-arm64": [
        (f"{_BTBN}/ffmpeg-master-latest-winarm64-gpl.zip",
         f"{_BTBN}/checksums.sha256", "ffmpeg-master-latest-winarm64-gpl.zip"),
    ],
}


def platform_key():
    import platform
    os_name = {"Darwin": "macos", "Linux": "linux",
               "Windows": "windows"}.get(platform.system())
    machine = platform.machine().lower()
    arch = ("arm64" if machine in ("arm64", "aarch64")
            else "x64" if machine in ("x86_64", "amd64") else None)
    if not os_name or not arch:
        return None
    return f"{os_name}-{arch}"


def _fetch_once(url, dest, label):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "audio-normalize"})
    with urllib.request.urlopen(req, timeout=180) as resp:
        final_url = resp.geturl()
        if dest is None:
            return resp.read(), final_url
        total = int(resp.headers.get("Content-Length") or 0)
        done, shown = 0, -1
        with open(dest, "wb") as f:
            while True:
                chunk = resp.read(1 << 16)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                pct = int(done * 100 / total) if total else 0
                if label and total and pct != shown:
                    shown = pct
                    log(f"    {label}: {pct:3d}%  "
                        f"({done >> 20} / {total >> 20} MB)", temp=True)
        if total and done != total:
            raise RuntimeError("connection closed before download finished")
        if label:
            log(f"    {label}: done")
        return None, final_url


def _fetch(url, dest=None, label=None, attempts=3):
    """Download url to dest (or return bytes), retrying on network errors.
    Returns (data_or_None, final_url)."""
    for attempt in range(1, attempts + 1):
        try:
            return _fetch_once(url, dest, label)
        except Exception as e:
            if attempt == attempts or "CERTIFICATE_VERIFY_FAILED" in str(e):
                raise
            log(f"    network problem ({e}); retrying "
                f"({attempt + 1}/{attempts})...")


def _sha256(path):
    import hashlib
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def download_ffmpeg(key, bin_dir):
    import tempfile
    import zipfile

    exe = ".exe" if key.startswith("windows") else ""
    wanted = {f"ffmpeg{exe}", f"ffprobe{exe}"}
    log(f"First run: downloading ffmpeg for {key} (one time only)...")
    bin_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp:
        for url, sum_url, sum_name in DOWNLOADS[key]:
            archive = Path(tmp) / "download.zip"
            name = url.rsplit("/", 1)[-1]
            _, final_url = _fetch(url, archive, f"downloading {name}")

            # Verify the download against the publisher's SHA-256 checksum.
            if sum_url is None:
                sum_url, sum_name = final_url + ".sha256", name
            sums, _ = _fetch(sum_url)
            expected = None
            for line in sums.decode().splitlines():
                parts = line.split()
                if len(parts) >= 2 and parts[-1].lstrip("*") == sum_name:
                    expected = parts[0].lower()
            if expected is None:
                raise RuntimeError(f"no checksum published for {sum_name}")
            if _sha256(archive) != expected:
                raise RuntimeError(f"checksum mismatch for {name}; "
                                   "download corrupted, try again")

            with zipfile.ZipFile(archive) as z:
                for member in z.infolist():
                    base = member.filename.rsplit("/", 1)[-1]
                    if base in wanted:
                        target = bin_dir / base
                        with z.open(member) as src, open(target, "wb") as dst:
                            shutil.copyfileobj(src, dst)
                        target.chmod(0o755)

    missing = [w for w in wanted if not (bin_dir / w).exists()]
    if missing:
        raise RuntimeError(f"download did not contain {', '.join(missing)}")


def setup_tools():
    """Use ./bin/<platform>/ffmpeg, downloading it the first time."""
    global FFMPEG, FFPROBE
    key = platform_key()
    if key is None or key not in DOWNLOADS:
        if shutil.which("ffmpeg") and shutil.which("ffprobe"):
            return  # unsupported platform for auto-download; use system copy
        raise Fatal("no automatic ffmpeg download for this platform; please "
                    "install ffmpeg yourself and make sure it is on your PATH")

    bin_dir = BIN_ROOT / key
    exe = ".exe" if key.startswith("windows") else ""
    ffmpeg, ffprobe = bin_dir / f"ffmpeg{exe}", bin_dir / f"ffprobe{exe}"

    if not (ffmpeg.exists() and ffprobe.exists()):
        try:
            download_ffmpeg(key, bin_dir)
        except Exception as e:  # network, SSL, checksum, ...
            for f in (ffmpeg, ffprobe):   # never leave a half-finished pair
                if f.exists():
                    f.unlink()
            hint = ""
            if "CERTIFICATE_VERIFY_FAILED" in str(e):
                hint = ("\n  (macOS python.org Python: run 'Install "
                        "Certificates.command' from your Python folder)")
            raise Fatal(f"could not download ffmpeg: {e}{hint}")

    FFMPEG, FFPROBE = str(ffmpeg), str(ffprobe)


# --------------------------------------------------------------------------
# ffmpeg / ffprobe wrappers
# --------------------------------------------------------------------------

def _no_console():
    """On Windows, stop each ffmpeg call flashing up a console window."""
    if os.name == "nt":
        return {"creationflags": 0x08000000}  # CREATE_NO_WINDOW
    return {}


def probe(path):
    """Return ffprobe's view of the file (streams + format)."""
    out = subprocess.run(
        [FFPROBE, "-v", "error", "-print_format", "json",
         "-show_streams", "-show_format", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        **_no_console(),
    )
    if out.returncode != 0:
        raise RuntimeError(out.stderr.strip() or "ffprobe failed")
    return json.loads(out.stdout)


def run_ffmpeg(args, duration, label, on_progress=None):
    """
    Run ffmpeg showing a one-line progress indicator; on_progress, if given,
    is called with 0..1 as it goes.
    Returns ffmpeg's stderr (needed to read loudnorm's measurement).
    """
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-progress", "pipe:1",
           "-nostats"] + args
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8", errors="replace", **_no_console(),
    )

    # Read stderr on a thread so the pipe can't fill up and block ffmpeg.
    err_chunks = []
    t = threading.Thread(target=lambda: err_chunks.append(proc.stderr.read()))
    t.daemon = True
    t.start()

    shown = -1
    for line in proc.stdout:
        if line.startswith("out_time_us="):
            try:
                pos = int(line.split("=", 1)[1]) / 1_000_000
            except ValueError:
                continue
            pct = int(min(100.0, pos / duration * 100)) if duration else 0
            if duration and pct != shown:
                shown = pct
                log(f"    {label}: {pct:3d}%  ({fmt_time(pos)} / "
                    f"{fmt_time(duration)})", temp=True)
                if on_progress:
                    on_progress(pct / 100)
    proc.wait()
    t.join()

    stderr = "".join(err_chunks)
    if proc.returncode != 0:
        log(f"    {label}: failed")
        tail = "\n".join(stderr.strip().splitlines()[-15:])
        raise RuntimeError(f"ffmpeg failed during {label}:\n{tail}")
    log(f"    {label}: done")
    return stderr


def parse_loudnorm_json(stderr):
    """loudnorm prints a JSON block at the end of stderr; grab the last one."""
    blocks = re.findall(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, re.S)
    if not blocks:
        raise RuntimeError("could not read loudness measurement from ffmpeg")
    return json.loads(blocks[-1])


# --------------------------------------------------------------------------
# Core processing
# --------------------------------------------------------------------------

def build_chain(stream, opts):
    """Filters applied before loudnorm for one audio stream."""
    parts = []
    channels = int(stream.get("channels") or 2)
    if opts.stereo and channels > 2:
        # Downmix surround to stereo with the centre (dialogue) channel
        # weighted up, which is what usually makes dialogue hard to hear
        # on TV speakers / headphones.
        parts.append(
            "aresample=out_chlayout=stereo:center_mix_level=1.0:"
            "surround_mix_level=0.5:lfe_mix_level=0"
        )
    parts.append(PRESETS[opts.strength])
    return ",".join(parts)


def pick_codec(ext, channels):
    """Audio encoder + bitrate that suit the output container."""
    if ext == ".webm":
        return "libopus", f"{max(128, 64 * channels)}k"
    return "aac", ("192k" if channels <= 2 else f"{64 * channels}k")


def output_ext(src):
    ext = src.suffix.lower()
    if ext in (".mkv", ".mp4", ".m4v", ".mov", ".webm", ".ts", ".m2ts"):
        return src.suffix
    return ".mkv"   # safest container for anything unusual (avi, wmv, ...)


def already_normalized(info):
    tags = (info.get("format") or {}).get("tags") or {}
    return any(k.upper() == MARKER_TAG for k in tags)


def verify_output(path, src_info):
    """Make sure the new file is complete before the original is touched."""
    info = probe(path)

    def count(i, kind):
        return sum(1 for s in i["streams"] if s.get("codec_type") == kind)

    for kind in ("video", "audio"):
        if count(info, kind) != count(src_info, kind):
            raise RuntimeError(f"check failed: {kind} track count changed")
    src_dur = float((src_info.get("format") or {}).get("duration") or 0)
    new_dur = float((info.get("format") or {}).get("duration") or 0)
    if src_dur and abs(new_dur - src_dur) > max(2.0, src_dur * 0.01):
        raise RuntimeError(f"check failed: length changed from "
                           f"{fmt_time(src_dur)} to {fmt_time(new_dur)}")


def process_file(src, opts, report=lambda frac: None):
    """Normalize one file. report(0..1) is called as the work progresses."""
    # Fail fast instead of after a long analysis: the new file is written
    # next to the original, so its folder must be writable.
    if not os.access(src.parent, os.W_OK):
        raise RuntimeError(f"Permission denied: can't write in {src.parent}")
    info = probe(src)
    if already_normalized(info) and not opts.force:
        log("    skipped: already normalized (to redo it, tick 'Redo videos...' "
            "or use --force)")
        return "skipped"
    audio = [s for s in info["streams"] if s.get("codec_type") == "audio"]
    if not audio:
        log("    skipped: no audio tracks")
        return "skipped"
    duration = float(info.get("format", {}).get("duration") or 0)

    ext = output_ext(src)
    if opts.keep_original:
        dst = src.with_name(src.stem + ".normalized" + ext)
        if dst.exists() and not opts.force:
            log(f"    skipped: {dst.name} already exists")
            return "skipped"
    else:
        dst = src.with_suffix(ext)

    target = f"I={opts.target}:TP={opts.true_peak}:LRA={opts.lra}"
    log(f"    {len(audio)} audio track(s), {fmt_time(duration)} long, "
        f"strength={opts.strength}, target={opts.target} LUFS")

    # Progress through this file: one stage per analysed track + the write.
    stages = len(audio) + 1

    def stage(k):
        return lambda frac: report((k + frac) / stages)

    # ---- Pass 1: measure each audio track after levelling ----------------
    measurements = []
    for i, s in enumerate(audio):
        stderr = run_ffmpeg(
            ["-i", str(src), "-map", f"0:a:{i}", "-vn", "-sn", "-dn",
             "-af", f"{build_chain(s, opts)},loudnorm={target}"
                    ":print_format=json",
             "-f", "null", "-"],
            duration, f"analysing track {i + 1}/{len(audio)}", stage(i),
        )
        m = parse_loudnorm_json(stderr)
        measurements.append(m)
        log(f"      measured {float(m['input_i']):.1f} LUFS, "
            f"peak {float(m['input_tp']):.1f} dBTP, "
            f"range {float(m['input_lra']):.1f} LU")

    # ---- Pass 2: apply and write a temporary output ----------------------
    graphs, maps, codec_args = [], [], []
    for i, (s, m) in enumerate(zip(audio, measurements)):
        rate = s.get("sample_rate") or "48000"
        ln = (f"loudnorm={target}"
              f":measured_I={m['input_i']}:measured_TP={m['input_tp']}"
              f":measured_LRA={m['input_lra']}"
              f":measured_thresh={m['input_thresh']}"
              f":offset={m['target_offset']}:linear=true")
        # loudnorm works internally at 192 kHz; resample back afterwards.
        graphs.append(f"[0:a:{i}]{build_chain(s, opts)},{ln},"
                      f"aresample={rate}[a{i}]")
        maps += ["-map", f"[a{i}]"]

        channels = int(s.get("channels") or 2)
        if opts.stereo and channels > 2:
            channels = 2
        codec, bitrate = pick_codec(ext.lower(), channels)
        is_default = (s.get("disposition") or {}).get("default") == 1
        codec_args += [f"-c:a:{i}", codec, f"-b:a:{i}", bitrate,
                       f"-map_metadata:s:a:{i}", f"0:s:a:{i}",
                       f"-disposition:a:{i}", "default" if is_default else "0"]

    tmp = src.with_name(src.stem + ".partial" + ext)
    args = (
        ["-y", "-i", str(src), "-filter_complex", ";".join(graphs),
         "-map", "0:v?"] + maps +
        ["-map", "0:s?", "-map", "0:t?",
         "-map_metadata", "0", "-map_chapters", "0",
         "-metadata", f"{MARKER_TAG}={opts.strength} {opts.target} LUFS",
         "-c:v", "copy", "-c:s", "copy", "-c:t", "copy"] +
        codec_args
    )
    if ext.lower() in (".mp4", ".m4v", ".mov"):
        # MP4 carries text subtitles as mov_text; use_metadata_tags lets the
        # "already normalized" marker be stored; faststart helps streaming.
        args += ["-c:s", "mov_text",
                 "-movflags", "+faststart+use_metadata_tags"]
    args.append(str(tmp))

    try:
        run_ffmpeg(args, duration, "writing", stage(len(audio)))
        verify_output(tmp, info)
        os.replace(tmp, dst)           # atomic swap over the original
    finally:
        if tmp.exists():
            tmp.unlink()

    if not opts.keep_original and dst != src:
        src.unlink()                   # container changed, e.g. .avi -> .mkv
        log(f"    replaced: {src.name} -> {dst.name}")
    elif opts.keep_original:
        log(f"    saved: {dst.name}")
    else:
        log("    replaced original")
    return "done"


def collect_files(target, recursive):
    if target.is_file():
        return [target]
    pattern = "**/*" if recursive else "*"
    return [
        p for p in sorted(target.glob(pattern))
        if p.is_file()
        and p.suffix.lower() in VIDEO_EXTENSIONS
        and not p.stem.endswith(".partial")
        and not p.name.startswith("._")      # macOS metadata files
    ]


# Known error messages (from ffmpeg, ffprobe or the OS) -> a plain reason.
FAILURE_REASONS = [
    (("No space left on device",),
     "The disk is full. Free up space and try again."),
    (("Permission denied", "Operation not permitted", "Access is denied"),
     "No permission to change this file. It may be read-only, or open in "
     "another program."),
    (("being used by another process",),
     "The file is open in another program (e.g. a video player). Close it "
     "and try again."),
    (("moov atom not found", "Invalid data found when processing input",
      "End of file", "Truncating packet", "partial file"),
     "The file looks damaged or incomplete (for example an unfinished "
     "download)."),
    (("check failed: length changed",),
     "The new version came out a different length from the original, so the "
     "original was kept."),
    (("check failed:",),
     "The new version didn't match the original's tracks, so the original "
     "was kept."),
    (("could not read loudness measurement",),
     "The audio couldn't be measured. The audio track may be damaged."),
    (("codec not currently supported in container", "Could not find tag for codec",
      "Subtitle encoding currently only possible from text to text",
      "subtitle codec", "Subtitle codec"),
     "This file has a track (often image-based subtitles) that can't be "
     "stored in its format. Try converting it to .mkv first."),
    (("Decoder (codec", "Unknown decoder", "decoding for stream"),
     "The audio is in a format the bundled ffmpeg can't decode."),
]


def explain_failure(details):
    for needles, reason in FAILURE_REASONS:
        if any(n in details for n in needles):
            return reason
    first = details.strip().splitlines()[0] if details.strip() else "unknown"
    return f"Unexpected error: {first}"


def no_progress(index, total, name, frac, results):
    """Progress hook; the GUI replaces it to drive its progress bar.
    index/total: which file (1-based) of how many; frac: 0..1 through it."""


progress = no_progress


def run_batch(target, opts):
    """Process a file or folder. Returns (done, skipped, failed)."""
    setup_tools()
    target = Path(target).expanduser()
    if not target.exists():
        raise Fatal(f"{target} does not exist")
    files = collect_files(target, opts.recursive)
    if not files:
        raise Fatal(f"no video files found in {target}")

    log(f"Found {len(files)} video file(s).")
    pending = list(files)
    return run_files(lambda: pending.pop(0) if pending else None,
                     lambda: len(pending), opts)


def run_files(next_file, remaining, opts):
    """Process files one at a time until next_file() returns None.
    remaining() says how many are still waiting, so the total can grow while
    this runs (the GUI queue adds to it)."""
    setup_tools()
    # "failures": one {"path", "reason", "details"} per file that failed.
    results = {"done": 0, "skipped": 0, "failed": 0, "failures": []}
    i = 0
    while True:
        f = next_file()
        if f is None:
            break
        i += 1
        total = i + remaining()
        log(f"\n==> [{i}/{total}] {f.name}")
        progress(i, total, f.name, 0.0, results)

        def report(frac, i=i, name=f.name):
            progress(i, i + remaining(), name, frac, results)

        try:
            results[process_file(f, opts, report)] += 1
        except (RuntimeError, OSError) as e:   # OSError: disk full, no access
            details = str(e) or type(e).__name__
            reason = explain_failure(details)
            results["failed"] += 1
            results["failures"].append(
                {"path": str(f), "reason": reason, "details": details})
            log(f"    FAILED (original left untouched): {reason}")
            log("    details: " + details.replace("\n", "\n      "))
        progress(i, i + remaining(), f.name, 1.0, results)

    log(f"\nFinished: {results['done']} normalized, "
        f"{results['skipped']} skipped, {results['failed']} failed.")
    if results["failures"]:
        log("\nFailed files:")
        for fail in results["failures"]:
            log(f"  {fail['path']}\n      {fail['reason']}")
    return results


# --------------------------------------------------------------------------
# GUI (used when the program is started without a file/folder argument)
# --------------------------------------------------------------------------

def run_gui(opts):
    global log, progress
    import queue
    import tkinter as tk
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    root = tk.Tk()
    root.title("Audio Normalize")
    root.minsize(520, 360)

    # Open at 800x600 (smaller only if the screen is), centred.
    def size_window():
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        w, h = min(800, sw - 40), min(600, sh - 80)
        root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(0, (sh - h) // 3)}")
        return w, h

    want_w, want_h = size_window()

    def recheck_size():
        # Some Linux window managers ignore a size set before the window is
        # shown; if it came up much smaller, apply the size again.
        if root.winfo_width() < want_w * 0.8 or root.winfo_height() < want_h * 0.8:
            size_window()

    root.after(250, recheck_size)
    # When started from a shortcut the window can open behind others.
    root.lift()
    root.attributes("-topmost", True)
    root.after(300, lambda: root.attributes("-topmost", False))
    root.focus_force()

    bar = tk.Frame(root, padx=8, pady=8)
    bar.pack(fill="x")

    # Strength dropdown: label shown -> preset key and a one-line explanation.
    strengths = {
        "Light": ("light", "Gentle: only evens out differences between scenes."),
        "Medium": ("medium", "Evens out loud and quiet parts within scenes."),
        "Strong (night mode)": ("strong", "Very even: whispers and explosions "
                                          "end up close in volume."),
    }
    by_key = {key: label for label, (key, _) in strengths.items()}
    strength_var = tk.StringVar(value=by_key[opts.strength])
    tk.Label(bar, text="Strength:").pack(side="left")
    strength_menu = tk.OptionMenu(bar, strength_var, *strengths)
    strength_menu.pack(side="left", padx=(4, 0))

    btn_folder = tk.Button(bar, text="Choose folder...")
    btn_folder.pack(side="right")
    btn_file = tk.Button(bar, text="Choose file...")
    btn_file.pack(side="right", padx=(0, 6))

    hint = tk.Label(root, anchor="w", padx=8, justify="left")
    hint.pack(fill="x", pady=(0, 6))

    def show_hint(*_):
        hint.configure(text=strengths[strength_var.get()][1]
                       + "  Originals are replaced.")

    strength_var.trace_add("write", show_hint)
    show_hint()

    # Force: process videos even if they carry the "already normalized" tag.
    force_var = tk.BooleanVar(value=bool(opts.force))
    force_check = tk.Checkbutton(
        root, variable=force_var, anchor="w", padx=8,
        text="Redo videos that were already normalized "
             "(evens them out again, on top of the last time)")
    force_check.pack(fill="x", pady=(0, 6))

    # Queue: collect videos from several places, then start them in one go.
    import collections
    queued = collections.deque()          # Paths waiting to be processed
    queue_lock = threading.Lock()         # the worker thread pops from it
    qrow = tk.Frame(root, padx=8)
    qrow.pack(fill="x", pady=(0, 6))
    btn_add = tk.Menubutton(qrow, text="Add to queue ▾", relief="raised",
                            padx=8, pady=3)
    add_menu = tk.Menu(btn_add, tearoff=False)
    btn_add.configure(menu=add_menu)
    btn_add.pack(side="left")
    queue_label = tk.Label(qrow, anchor="w", text="")
    queue_label.pack(side="left", padx=(8, 0))
    btn_clear = tk.Button(qrow, text="Clear")
    btn_start_queue = tk.Button(qrow, text="Start queue")

    # Batch progress: overall bar, "File 20 of 210 ..." and the current file.
    prog = tk.Frame(root, padx=8)
    prog.pack(fill="x", pady=(0, 6))
    prog_bar = ttk.Progressbar(prog, mode="determinate", maximum=1000)
    prog_bar.pack(fill="x")
    status_row = tk.Frame(prog)
    status_row.pack(fill="x", pady=(4, 0))
    # Shown only once something has failed; opens the list of failures.
    btn_failed = tk.Button(status_row, text="View failed")
    prog_status = tk.Label(status_row, anchor="w", justify="left",
                           text="Nothing running.")
    prog_status.pack(side="left", fill="x", expand=True)
    prog_file = tk.Label(prog, anchor="w", justify="left", text="")
    prog_file.pack(fill="x")

    text = scrolledtext.ScrolledText(root, height=15, state="disabled",
                                     font="TkFixedFont")
    text.pack(fill="both", expand=True, padx=8, pady=(0, 8))
    text.mark_set("temp_start", "end-1c")
    text.mark_gravity("temp_start", "left")

    q = queue.Queue()
    state = {"busy": False, "temp": False, "queue_running": False}
    log = lambda msg, temp=False: q.put(("log", msg, temp))  # noqa: E731
    progress = lambda i, total, name, frac, results: q.put(  # noqa: E731
        ("progress", i, total, name, frac,
         dict(results, failures=list(results["failures"]))))
    failures = []          # what the "View failed" window lists

    def set_failures(new):
        failures[:] = new
        if failures:
            btn_failed.configure(text=f"View failed ({len(failures)})")
            if not btn_failed.winfo_ismapped():
                btn_failed.pack(side="right", padx=(6, 0), before=prog_status)
        else:
            btn_failed.pack_forget()

    def reveal(path):
        """Show a file in Finder / Explorer / the file manager."""
        import platform
        system = platform.system()
        try:
            if system == "Darwin":
                subprocess.Popen(["open", "-R", path])
            elif system == "Windows":
                subprocess.Popen(["explorer", "/select,", path])
            else:
                subprocess.Popen(["xdg-open", str(Path(path).parent)])
        except OSError as e:
            messagebox.showerror("Audio Normalize",
                                 f"Couldn't open the folder: {e}")

    def show_failures():
        win = tk.Toplevel(root)
        win.title(f"Failed videos ({len(failures)})")
        win.geometry("780x460")
        win.minsize(480, 300)

        buttons = tk.Frame(win, padx=8, pady=8)
        buttons.pack(side="bottom", fill="x")
        details = scrolledtext.ScrolledText(win, height=9, state="disabled",
                                            font="TkFixedFont", wrap="word")
        details.pack(side="bottom", fill="x", padx=8)
        tk.Label(win, anchor="w", padx=8, text="Click a video to see the "
                 "full details. The originals were left unchanged."
                 ).pack(side="top", fill="x", pady=(8, 4))

        table = tk.Frame(win, padx=8)
        table.pack(fill="both", expand=True, pady=(0, 8))
        tree = ttk.Treeview(table, columns=("file", "reason"),
                            show="headings", selectmode="browse")
        tree.heading("file", text="Video")
        tree.heading("reason", text="Why it failed")
        tree.column("file", width=240, stretch=False)
        tree.column("reason", width=500)
        scroll = ttk.Scrollbar(table, orient="vertical", command=tree.yview)
        tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        tree.pack(side="left", fill="both", expand=True)
        for k, f in enumerate(failures):
            tree.insert("", "end", iid=str(k),
                        values=(Path(f["path"]).name, f["reason"]))

        def selected():
            sel = tree.selection()
            return failures[int(sel[0])] if sel else None

        def on_select(_=None):
            f = selected()
            details.configure(state="normal")
            details.delete("1.0", "end")
            if f:
                details.insert("end", f"{f['path']}\n\n{f['reason']}\n\n"
                                      f"Technical details:\n{f['details']}")
            details.configure(state="disabled")

        def copy_all():
            report = "\n\n".join(
                f"{f['path']}\n  {f['reason']}\n  {f['details']}"
                for f in failures)
            win.clipboard_clear()
            win.clipboard_append(report)
            copy_btn.configure(text="Copied")
            win.after(1500, lambda: copy_btn.configure(text="Copy list"))

        tree.bind("<<TreeviewSelect>>", on_select)
        tk.Button(buttons, text="Close", command=win.destroy
                  ).pack(side="right")
        copy_btn = tk.Button(buttons, text="Copy list", command=copy_all)
        copy_btn.pack(side="right", padx=(0, 6))
        tk.Button(buttons, text="Show in folder",
                  command=lambda: selected() and reveal(selected()["path"])
                  ).pack(side="left")
        if failures:
            tree.selection_set("0")
            tree.focus("0")

    btn_failed.configure(command=show_failures)

    # Time estimate: average time of files actually processed so far (skipped
    # files take no time, so they don't count).
    timing = {"index": 0, "start": 0.0, "worked": 0, "times": []}

    def fmt_left(seconds):
        minutes = int(seconds // 60)
        if minutes < 1:
            return "less than a minute left"
        if minutes < 60:
            return f"about {minutes} min left"
        return f"about {minutes // 60} h {minutes % 60:02d} min left"

    def show_progress(i, total, name, frac, results):
        import time
        now = time.monotonic()
        worked = results["done"] + results["failed"]
        if i != timing["index"]:          # moved on to a new file
            if timing["index"] and worked > timing["worked"]:
                timing["times"].append(now - timing["start"])
            timing.update(index=i, start=now, worked=worked)

        prog_bar["value"] = ((i - 1) + frac) / total * 1000
        if timing["times"]:
            per_file = sum(timing["times"]) / len(timing["times"])
        elif frac > 0.05:                 # first file: extrapolate from it
            per_file = (now - timing["start"]) / frac
        else:
            per_file = None
        left = (fmt_left(per_file * ((total - i) + (1 - frac)))
                if per_file else "estimating time left...")
        prog_status.configure(
            text=f"File {i} of {total}  ·  {results['done']} normalized, "
                 f"{results['skipped']} skipped, {results['failed']} failed"
                 f"  ·  {left}")
        prog_file.configure(text=f"Now: {name}  ({int(frac * 100)}%)")
        root.title(f"{i}/{total} · Audio Normalize")
        if len(results["failures"]) != len(failures):
            set_failures(results["failures"])

    def pump():
        while True:
            try:
                kind, *rest = q.get_nowait()
            except queue.Empty:
                break
            if kind == "log":
                msg, temp = rest
                text.configure(state="normal")
                if state["temp"]:
                    text.delete("temp_start", "end-1c")
                text.mark_set("temp_start", "end-1c")
                text.insert("end", msg + "\n")
                text.see("end")
                text.configure(state="disabled")
                state["temp"] = temp
            elif kind == "progress":
                show_progress(*rest)
            elif kind == "queue":
                refresh_queue()
            elif kind == "finished":
                state["busy"] = False
                state["queue_running"] = False
                for w in controls:
                    w.configure(state="normal")
                refresh_queue()
                result = rest[1]
                if result:
                    set_failures(result["failures"])
                    prog_bar["value"] = 1000
                    prog_status.configure(
                        text=f"Finished: {result['done']} normalized, "
                             f"{result['skipped']} skipped, "
                             f"{result['failed']} failed.")
                else:
                    prog_status.configure(text="Stopped.")
                prog_file.configure(text="")
                root.title("Audio Normalize")
                if rest[0]:
                    messagebox.showerror("Audio Normalize", rest[0])
        root.after(100, pump)

    # Settings can't change halfway through a run.
    controls = (btn_file, btn_folder, strength_menu, force_check)

    def refresh_queue():
        with queue_lock:
            n = len(queued)
        if n == 0:
            queue_label.configure(text="Queue is empty.")
        elif state["queue_running"]:
            queue_label.configure(
                text=f"{n} more waiting (they run automatically)")
        else:
            queue_label.configure(
                text=f"{n} video{'s' if n != 1 else ''} in the queue")
        # "Start queue" only when there's something to start and nothing is
        # running; "Clear" whenever something is waiting.
        btn_start_queue.pack_forget()
        btn_clear.pack_forget()
        if n and not state["busy"]:
            btn_start_queue.configure(text=f"Start queue ({n})")
            btn_start_queue.pack(side="right")
        if n:
            btn_clear.pack(side="right", padx=(0, 6))

    def add_paths(paths):
        added = 0
        with queue_lock:
            have = set(queued)
            for p in (Path(p).resolve() for p in paths):
                if p not in have:
                    queued.append(p)
                    have.add(p)
                    added += 1
        dup = len(paths) - added
        log(f"Added {added} video(s) to the queue"
            + (f" ({dup} were already in it)" if dup else "") + ".")
        refresh_queue()

    types = [("Video files", " ".join(f"*{e}" for e in sorted(VIDEO_EXTENSIONS))),
             ("All files", "*")]

    # ---- File/folder pickers ------------------------------------------------
    # Mac and Windows: Tk uses the system's own dialogs, which are fine.
    # Linux: Tk's built-in dialog is small and dated, so use the desktop's own
    # (zenity on GNOME and most others, kdialog on KDE) when installed, and
    # otherwise enlarge Tk's.
    import platform
    on_linux = platform.system() == "Linux"
    last_dir = {"path": str(Path.home())}
    video_globs = " ".join(f"*{e}" for e in sorted(VIDEO_EXTENSIONS))

    def run_dialog(cmd):
        """Run an external dialog while keeping this window responsive.
        Returns its output lines, or None if cancelled / it failed."""
        import time
        try:
            p = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, text=True)
        except OSError:
            return None
        while p.poll() is None:
            root.update()
            time.sleep(0.03)
        out = p.stdout.read()
        if p.returncode != 0:
            return [] if p.returncode == 1 else None   # 1 = cancelled
        return [line for line in out.splitlines() if line.strip()]

    def linux_dialog(title, folder=False, multiple=False):
        """Returns a list of paths ([] if cancelled), or None if no desktop
        dialog program is available."""
        kde = "KDE" in os.environ.get("XDG_CURRENT_DESKTOP", "").upper()
        tools = ["kdialog", "zenity"] if kde else ["zenity", "kdialog"]
        for tool in tools:
            if not shutil.which(tool):
                continue
            if tool == "zenity":
                cmd = ["zenity", "--file-selection", "--title", title,
                       "--filename", last_dir["path"] + "/"]
                if folder:
                    cmd.append("--directory")
                else:
                    cmd += ["--file-filter", f"Video files | {video_globs}",
                            "--file-filter", "All files | *"]
                if multiple:
                    cmd += ["--multiple", "--separator", "\n"]
            else:
                if folder:
                    cmd = ["kdialog", "--title", title,
                           "--getexistingdirectory", last_dir["path"]]
                else:
                    cmd = ["kdialog", "--title", title, "--getopenfilename",
                           last_dir["path"], f"{video_globs} | Video files"]
                    if multiple:
                        cmd += ["--multiple", "--separate-output"]
            result = run_dialog(cmd)
            if result is not None:
                return result
        return None

    def enlarge_tk_dialog():
        # Tk's own dialog windows have fixed names; resize whichever is open.
        for name in (".__tk_filedialog", ".__tk_choosedir"):
            try:
                root.tk.call("wm", "geometry", name, "900x550")
            except tk.TclError:
                pass

    def pick(title, folder=False, multiple=False):
        """Ask for files or a folder. Returns a list of paths ([] if none)."""
        if dialog_open["busy"]:
            return []
        dialog_open["busy"] = True
        try:
            chosen = None
            if on_linux:
                chosen = linux_dialog(title, folder, multiple)
                if chosen is None:            # no zenity/kdialog: use Tk's
                    root.after(60, enlarge_tk_dialog)
            if chosen is None:
                start_dir = last_dir["path"]
                if folder:
                    r = filedialog.askdirectory(title=title, initialdir=start_dir)
                    chosen = [r] if r else []
                elif multiple:
                    chosen = list(filedialog.askopenfilenames(
                        title=title, filetypes=types, initialdir=start_dir))
                else:
                    r = filedialog.askopenfilename(
                        title=title, filetypes=types, initialdir=start_dir)
                    chosen = [r] if r else []
            if chosen:
                first = Path(chosen[0])
                last_dir["path"] = str(first if folder else first.parent)
            return chosen
        finally:
            dialog_open["busy"] = False

    dialog_open = {"busy": False}

    def add_videos():
        picked = pick("Add videos to the queue", multiple=True)
        if picked:
            add_paths(picked)

    def add_folder():
        chosen = pick("Add a folder of videos to the queue", folder=True)
        folder = chosen[0] if chosen else None
        if not folder:
            return
        files = collect_files(Path(folder), recursive=True)
        if not files:
            messagebox.showinfo("Audio Normalize",
                                f"No video files found in {folder}.")
            return
        add_paths(files)

    def clear_queue():
        with queue_lock:
            queued.clear()
        log("Queue cleared.")
        refresh_queue()

    add_menu.add_command(label="Videos...", command=add_videos)
    add_menu.add_command(label="Folder (with sub-folders)...",
                         command=add_folder)
    btn_clear.configure(command=clear_queue)

    def start_job(job, queue_run=False):
        if state["busy"]:
            return
        state["busy"] = True
        state["queue_running"] = queue_run
        opts.strength = strengths[strength_var.get()][0]
        opts.force = force_var.get()
        for w in controls:
            w.configure(state="disabled")
        timing.update(index=0, start=0.0, worked=0, times=[])
        set_failures([])
        prog_bar["value"] = 0
        prog_status.configure(text="Getting ready...")
        prog_file.configure(text="")
        refresh_queue()

        def work():
            err, result = None, None
            try:
                result = job()
            except Fatal as e:
                err = str(e)
                log(f"error: {e}")
            except Exception as e:  # keep the window alive on anything else
                err = f"Unexpected error: {e}"
                log(err)
            q.put(("finished", err, result))

        threading.Thread(target=work, daemon=True).start()

    def start(target):
        if target:
            start_job(lambda: run_batch(target, opts))

    def start_queue():
        # Runs on the worker thread: take the next video, and ask the window
        # (main thread) to update its queue count.
        def next_file():
            with queue_lock:
                f = queued.popleft() if queued else None
            q.put(("queue",))
            return f

        def remaining():
            with queue_lock:
                return len(queued)

        start_job(lambda: run_files(next_file, remaining, opts),
                  queue_run=True)

    btn_start_queue.configure(command=start_queue)
    def first_or_none(paths):
        return paths[0] if paths else None

    btn_file.configure(command=lambda: start(
        first_or_none(pick("Choose a video"))))
    btn_folder.configure(command=lambda: start(
        first_or_none(pick("Choose a folder of videos", folder=True))))

    def on_close():
        if state["busy"] and not messagebox.askokcancel(
                "Audio Normalize",
                "Still working. Quit anyway? (The file being processed is "
                "left unchanged.)"):
            return
        root.destroy()
        os._exit(0)   # stop the worker thread and any running ffmpeg

    root.protocol("WM_DELETE_WINDOW", on_close)
    log("Choose a video or folder to start now, or use Add to queue to "
        "collect videos and start them together.")
    refresh_queue()
    pump()
    root.mainloop()


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------

# --------------------------------------------------------------------------
# Shortcuts: a native, double-clickable launcher that opens the window
# without a terminal (Mac .app, Windows .lnk, Linux .desktop)
# --------------------------------------------------------------------------

APP_NAME = "Audio Normalize"
APP_ID = "local.audio-normalize"
HERE = Path(__file__).resolve().parent
SCRIPT = HERE / "normalize.py"
LOG_FILE = HERE / "normalize.log"


def popup(msg, error=True):
    """Show a message box, for when there may be no terminal to print to."""
    import platform
    system = platform.system()
    try:
        if system == "Windows":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, msg, APP_NAME,
                                             0x10 if error else 0x40)
        elif system == "Darwin":
            subprocess.run(["osascript", "-e",
                            f"display alert {json.dumps(APP_NAME)} message "
                            f"{json.dumps(msg)}"
                            + (" as critical" if error else "")])
        elif shutil.which("zenity"):
            subprocess.run(["zenity", "--error" if error else "--info",
                            "--title", APP_NAME, "--text", msg])
        elif shutil.which("notify-send"):
            subprocess.run(["notify-send", APP_NAME, msg])
    except Exception:
        pass


def popup_error(msg):
    popup(msg, error=True)
    print(f"error: {msg}", file=sys.stderr)


def _shortcut_windows():
    pythonw = Path(sys.executable).with_name("pythonw.exe")
    if pythonw.exists():
        # pythonw runs Python without a console window.
        target, args = str(pythonw), f'"{SCRIPT}"'
    else:
        target, args = str(HERE / "normalize.bat"), ""
    icon = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                        "System32", "SndVol.exe") + ",0"
    # Values are passed through environment variables so paths with spaces,
    # quotes or apostrophes need no escaping inside the PowerShell code.
    ps = r"""
$sh = New-Object -ComObject WScript.Shell
foreach ($dir in @([Environment]::GetFolderPath('Desktop'),
                   [Environment]::GetFolderPath('Programs'))) {
    $p = Join-Path $dir ($env:AN_NAME + '.lnk')
    $s = $sh.CreateShortcut($p)
    $s.TargetPath = $env:AN_TARGET
    $s.Arguments = $env:AN_ARGS
    $s.WorkingDirectory = $env:AN_DIR
    $s.Description = 'Even out loud and quiet audio in videos'
    $s.IconLocation = $env:AN_ICON
    $s.Save()
    Write-Output $p
}
"""
    env = dict(os.environ, AN_NAME=APP_NAME, AN_TARGET=target, AN_ARGS=args,
               AN_DIR=str(HERE), AN_ICON=icon)
    out = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
         "-Command", ps],
        env=env, capture_output=True, text=True, **_no_console())
    if out.returncode != 0:
        raise Fatal(f"could not create shortcut: {out.stderr.strip()}")
    return [line for line in out.stdout.splitlines() if line.strip()]


def _shortcut_macos():
    import shlex
    apps = Path.home() / "Applications"
    app = apps / f"{APP_NAME}.app"
    plist_path = app / "Contents" / "Info.plist"
    if app.exists():
        # Only ever replace an app bundle this program made.
        if not (plist_path.exists() and APP_ID in plist_path.read_text()):
            raise Fatal(f"{app} already exists and wasn't made by this "
                        "program; move it away and try again")
        shutil.rmtree(app)
    macos_dir = app / "Contents" / "MacOS"
    macos_dir.mkdir(parents=True)
    plist_path.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>CFBundleName</key><string>{APP_NAME}</string>
    <key>CFBundleDisplayName</key><string>{APP_NAME}</string>
    <key>CFBundleIdentifier</key><string>{APP_ID}</string>
    <key>CFBundleExecutable</key><string>launcher</string>
    <key>CFBundlePackageType</key><string>APPL</string>
    <key>CFBundleVersion</key><string>1.0</string>
    <key>LSMinimumSystemVersion</key><string>10.13</string>
    <key>NSHighResolutionCapable</key><true/>
</dict>
</plist>
""")
    # Apps started from Finder get a bare PATH that misses Homebrew/python.org
    # Python, so remember the Python running now, and fall back to the normal
    # launcher (which finds or downloads one) if it later disappears.
    q = shlex.quote
    launcher = macos_dir / "launcher"
    launcher.write_text(f"""#!/bin/sh
exec >>{q(str(LOG_FILE))} 2>&1
if [ -x {q(sys.executable)} ]; then
    exec {q(sys.executable)} {q(str(SCRIPT))}
fi
exec {q(str(HERE / "normalize.sh"))}
""")
    launcher.chmod(0o755)

    made = [str(app)]
    desktop = Path.home() / "Desktop"
    if desktop.is_dir():
        link = desktop / APP_NAME
        if link.is_symlink():
            link.unlink()
        if not link.exists():
            link.symlink_to(app)
            made.append(str(link))
    return made


def _desktop_quote(s):
    """Quote a path for the Exec= line of a .desktop file."""
    for ch in ("\\", '"', "`", "$"):
        s = s.replace(ch, "\\" + ch)
    return '"' + s.replace("%", "%%") + '"'


def _shortcut_linux():
    entry = f"""[Desktop Entry]
Type=Application
Name={APP_NAME}
Comment=Even out loud and quiet audio in videos
Exec={_desktop_quote(str(HERE / "normalize.sh"))}
Path={HERE}
Icon=audio-volume-high
Terminal=false
Categories=AudioVideo;Audio;
"""
    places = [Path.home() / ".local" / "share" / "applications"]
    try:
        desktop = subprocess.run(["xdg-user-dir", "DESKTOP"],
                                 capture_output=True, text=True).stdout.strip()
    except OSError:
        desktop = ""
    desktop = Path(desktop) if desktop else Path.home() / "Desktop"
    if desktop.is_dir() and desktop != Path.home():
        places.append(desktop)

    made = []
    for place in places:
        place.mkdir(parents=True, exist_ok=True)
        f = place / "audio-normalize.desktop"
        f.write_text(entry)
        f.chmod(0o755)
        if shutil.which("gio"):   # GNOME: mark the desktop icon as trusted
            subprocess.run(["gio", "set", str(f), "metadata::trusted", "true"],
                           capture_output=True)
        made.append(str(f))
    return made


def create_shortcut():
    import platform
    makers = {"Windows": _shortcut_windows, "Darwin": _shortcut_macos,
              "Linux": _shortcut_linux}
    maker = makers.get(platform.system())
    if maker is None:
        raise Fatal(f"shortcuts aren't supported on {platform.system()}")
    made = maker()
    msg = (f"Created the {APP_NAME} shortcut:\n"
           + "".join(f"  {m}\n" for m in made)
           + "\nDouble-click it to open the program. If you move this "
             "folder, create the shortcut again.")
    print(msg)
    if not sys.stdout.isatty():   # started by double-click, no terminal
        popup(msg, error=False)


# --------------------------------------------------------------------------
# Updating: fetch the newest program files from GitHub
# --------------------------------------------------------------------------

GITHUB_REPO = "divvieesterhuizen/audio_normalize"
GITHUB_BRANCH = "main"
# Never touched by an update: tools downloaded per computer, and local files.
UPDATE_SKIP = ("bin/", "runtime/", "normalize.log", ".DS_Store")


def _git_blob_sha(path):
    """The SHA git uses for a file's contents, to compare with GitHub's."""
    import hashlib
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _github_json(url):
    data, _ = _fetch(url)
    return json.loads(data)


def update_program():
    # A git clone (e.g. the developer's own copy): let git do it, so the
    # working copy stays consistent. --ff-only never overwrites local edits.
    if (HERE / ".git").exists() and shutil.which("git"):
        log("This folder is a git clone; updating with 'git pull'...")
        out = subprocess.run(["git", "-C", str(HERE), "pull", "--ff-only"],
                             capture_output=True, text=True, **_no_console())
        log((out.stdout + out.stderr).strip())
        if out.returncode != 0:
            raise Fatal("git pull failed (see above). If you changed files "
                        "here, commit or undo those changes first.")
        return "Update finished (git pull)."

    api = f"https://api.github.com/repos/{GITHUB_REPO}"
    log(f"Checking GitHub ({GITHUB_REPO}) for a newer version...")
    try:
        tree = _github_json(f"{api}/git/trees/{GITHUB_BRANCH}?recursive=1")
    except Exception as e:
        raise Fatal(f"could not reach GitHub: {e}")

    changed = []
    for entry in tree.get("tree", []):
        path = entry["path"]
        if entry["type"] != "blob" or path.startswith(UPDATE_SKIP) \
                or Path(path).name in UPDATE_SKIP:
            continue
        local = HERE / path
        if local.exists() and _git_blob_sha(local) == entry["sha"]:
            # Same contents; just make sure scripts are still runnable.
            if entry.get("mode") == "100755" and os.name != "nt" \
                    and not os.access(local, os.X_OK):
                local.chmod(0o755)
                log(f"  made {path} runnable again")
            continue
        changed.append(entry)

    if not changed:
        log("Already up to date.")
        return "Audio Normalize is already up to date."

    import base64
    import hashlib
    for entry in changed:
        path = entry["path"]
        log(f"  updating {path}")
        blob = _github_json(f"{api}/git/blobs/{entry['sha']}")
        data = base64.b64decode(blob["content"])
        got = hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()
        if got != entry["sha"]:
            raise Fatal(f"download of {path} was corrupted; nothing more "
                        "was changed, try again")
        local = HERE / path
        local.parent.mkdir(parents=True, exist_ok=True)
        # Write a new file and swap it in, so a script that is running right
        # now keeps reading its old copy instead of a half-changed one.
        tmp = local.with_name(local.name + ".updating")
        tmp.write_bytes(data)
        if entry.get("mode") == "100755":
            tmp.chmod(0o755)
        os.replace(tmp, local)

    msg = (f"Updated {len(changed)} file(s). If the program is open, close "
           "it and open it again to use the new version.")
    log(msg)
    return msg


def main():
    # Started without a console (Windows pythonw, Mac .app, Linux menu):
    # there is nowhere to print, so keep a log file instead.
    if sys.stdout is None or sys.stderr is None:
        sys.stdout = sys.stderr = open(LOG_FILE, "a", encoding="utf-8",
                                       buffering=1)

    ap = argparse.ArgumentParser(
        description="Even out loud/quiet audio in video files so you don't "
                    "have to keep reaching for the remote. Run without a "
                    "path to open a window instead.",
    )
    ap.add_argument("path", nargs="?",
                    help="a video file, or a folder of video files "
                         "(omit to open the window)")
    ap.add_argument("-s", "--strength", choices=PRESETS, default="medium",
                    help="how much to even out loud/quiet parts "
                         "(default: medium; 'strong' = night mode)")
    ap.add_argument("-t", "--target", type=float, default=-16.0,
                    help="target loudness in LUFS (default: -16, typical for "
                         "streaming/laptops; -23 or -24 = broadcast TV level)")
    ap.add_argument("--true-peak", type=float, default=-1.5,
                    help="maximum peak level in dBTP (default: -1.5)")
    ap.add_argument("--lra", type=float, default=11.0,
                    help="loudnorm loudness-range target in LU (default: 11)")
    ap.add_argument("--stereo", action="store_true",
                    help="downmix surround tracks to stereo with boosted "
                         "dialogue (good for TV speakers / headphones)")
    ap.add_argument("-r", "--recursive", action="store_true",
                    help="also process sub-folders (the window always does)")
    ap.add_argument("-k", "--keep-original", action="store_true",
                    help="don't replace originals; write NAME.normalized.EXT")
    ap.add_argument("--force", action="store_true",
                    help="process files even if already normalized")
    ap.add_argument("--create-shortcut", action="store_true",
                    help="add a desktop / app-menu shortcut that opens the "
                         "window without a terminal, then exit")
    ap.add_argument("--update", action="store_true",
                    help="download the newest version of this program from "
                         "GitHub, then exit")
    opts = ap.parse_args()

    if opts.update:
        try:
            msg = update_program()
        except Fatal as e:
            log(f"error: {e}")
            if not sys.stdout.isatty():
                popup_error(f"Update failed: {e}")
            sys.exit(1)
        if not sys.stdout.isatty():   # started by double-click, no terminal
            popup(msg, error=False)
        return

    if opts.create_shortcut:
        try:
            create_shortcut()
        except Exception as e:   # Fatal, permissions, PowerShell missing...
            popup_error(f"Could not create the shortcut: {e}")
            sys.exit(1)
        return

    if opts.path is None:
        opts.recursive = True
        try:
            run_gui(opts)
        except ImportError:
            popup_error("This Python has no tkinter (GUI) support. Start the "
                        "program with the normalize launcher instead, which "
                        "fetches a Python that has it.")
            sys.exit(1)
        except Exception as e:   # anything that stops the window opening
            import traceback
            traceback.print_exc()
            popup_error(f"Could not open the window: {e}\n\n"
                        f"Details are in {LOG_FILE}")
            sys.exit(1)
        return

    try:
        results = run_batch(opts.path, opts)
    except Fatal as e:
        sys.exit(f"error: {e}")
    except KeyboardInterrupt:
        print("\nStopped. The file being processed was left unchanged.")
        sys.exit(130)
    sys.exit(1 if results["failed"] else 0)


if __name__ == "__main__":
    main()
