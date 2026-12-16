#!/usr/bin/env python3
"""
frame_extract.py - ffmpeg frame extraction wrapper for SNES-VideoPlayer

Extracts video frames from any video file as 256x160 PNG images at
24000/1001 fps (~23.976 fps) suitable for MSU-1 playback on SNES.

Supports optional deinterlacing, custom time ranges, progress callbacks,
and three video scaling modes (stretch/fit/crop) with optional aspect
ratio override for handling non-standard source aspect ratios.
"""

import glob
import json
import math
import os
import shutil
import subprocess


# ---------- Constants ----------
FRAME_WIDTH = 256
FRAME_HEIGHT = 160
TARGET_FPS = "24000/1001"
TARGET_FPS_FLOAT = 24000.0 / 1001.0  # ~23.976


# --- Scale mode constants ---
# These control how source video is fitted to the target resolution (e.g. 256x160).
# Important for non-standard aspect ratios like portrait/vertical video (YouTube Shorts).
SCALE_STRETCH = 'stretch'  # Force-fill target dimensions; distorts if AR doesn't match
SCALE_FIT = 'fit'          # Fit inside target, preserving AR; pad remainder with black
SCALE_CROP = 'crop'        # Cover target, preserving AR; center-crop the overflow
SCALE_MODES = [SCALE_STRETCH, SCALE_FIT, SCALE_CROP]


def _build_scale_filter(width, height, scale_mode, aspect_ratio=None):
    """Scale once to square RGB pixels, using the display aspect ratio (including SAR)."""
    if scale_mode not in SCALE_MODES:
        raise ValueError(f"Unknown scale mode: {scale_mode}")
    if width <= 0 or height <= 0:
        raise ValueError("Frame dimensions must be positive")

    w, h = width, height
    if scale_mode != SCALE_STRETCH:
        ratio = 'dar'
        if aspect_ratio:
            try:
                x, y = map(float, aspect_ratio.replace('/', ':').split(':'))
                if x <= 0 or y <= 0 or not math.isfinite(x / y) or x / y == 0:
                    raise ValueError
                ratio = str(x / y)
            except ValueError:
                raise ValueError("Aspect ratio must be positive, e.g. 16:9") from None

        # Compute final dimensions directly. A pre-scale for non-square pixels
        # or an override would resample twice, losing detail before quantization.
        bound = 'min' if scale_mode == SCALE_FIT else 'max'
        w = f"'max(1,round({bound}({width},{height}*{ratio})))'"
        h = f"'max(1,round({bound}({height},{width}/{ratio})))'"

    filters = [
        f'scale={w}:{h}:flags=lanczos+accurate_rnd+full_chroma_int:out_range=full',
        'format=rgb24',
        'setsar=1',
    ]
    if scale_mode == SCALE_FIT:
        filters.append(f'pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:color=black')
    elif scale_mode == SCALE_CROP:
        filters.append(f'crop={width}:{height}')
    return filters


def find_ffmpeg():
    """Find ffmpeg executable. Checks PATH first, then common locations."""
    # Check PATH
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg:
        return ffmpeg

    # Common Windows locations
    common_paths = [
        r'C:\ffmpeg\bin\ffmpeg.exe',
        r'C:\Program Files\ffmpeg\bin\ffmpeg.exe',
        os.path.expanduser('~/ffmpeg/bin/ffmpeg.exe'),
    ]
    for p in common_paths:
        if os.path.isfile(p):
            return p

    return 'ffmpeg'  # Hope it is in PATH


def _video_duration(stream, container):
    """Find the video end on FFmpeg's timeline, excluding any longer audio tail."""
    origin = float(container.get('start_time', 0))
    if stream.get('duration'):
        return float(stream['duration']) + float(stream.get('start_time', origin)) - origin

    # Matroska often reports only an end timestamp in the track tags.
    tag = stream.get('tags', {}).get('DURATION')
    if tag and 'matroska' in container.get('format_name', ''):
        try:
            hours, minutes, seconds = tag.split(':')
            return int(hours) * 3600 + int(minutes) * 60 + float(seconds) - origin
        except ValueError:
            pass
    return float(container.get('duration', 0))


def get_video_info(video_path, ffmpeg='ffmpeg'):
    """Probe the first video stream, skipping embedded cover art. Return None on failure."""
    ffprobe = os.path.join(os.path.dirname(ffmpeg), 'ffprobe' + os.path.splitext(ffmpeg)[1])
    if not os.path.isfile(ffprobe):
        ffprobe = shutil.which('ffprobe') or 'ffprobe'

    cmd = [ffprobe, '-v', 'quiet', '-print_format', 'json',
           '-show_format', '-show_streams', video_path]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=30)
        if result.returncode != 0:
            return None

        data = json.loads(result.stdout)
        for stream in data.get('streams', []):
            if (stream.get('codec_type') != 'video'
                    or stream.get('disposition', {}).get('attached_pic')):
                continue
            duration = _video_duration(stream, data.get('format', {}))
            num, den = map(int, stream.get('r_frame_rate', '0/1').split('/'))
            return {
                'duration_s': duration,
                'fps': num / den if den > 0 else 0.0,
                'width': int(stream.get('width', 0)),
                'height': int(stream.get('height', 0)),
                'num_frames': round(duration * TARGET_FPS_FLOAT),
            }
    except (subprocess.TimeoutExpired, OSError, ValueError, TypeError):
        return None
    return None


def _video_command(video_path, ffmpeg, start_time, deinterlace, width, height,
                   scale_mode, aspect_ratio):
    """Share the same timeline, stream selection and pixel conversion in all previews."""
    start = 0.0 if start_time is None else start_time
    if not math.isfinite(start) or start < 0:
        raise ValueError("Start time must be finite and nonnegative")

    cmd = [ffmpeg, '-nostdin', '-y', '-v', 'error', '-xerror']
    # Keep some video before the cut for yadif and for source frames straddling
    # the requested timestamp. Avoid decoding an entire movie for a late preview.
    seek = max(0, int(start) - 1)
    if seek:
        cmd.extend(['-ss', str(seek)])
    cmd.extend(['-i', video_path, '-map', '0:V:0'])
    filters = ['yadif'] if deinterlace else []
    if start:
        filters.extend(['settb=AVTB', f'setpts=PTS-{start - seek:.6f}/TB'])
    # Anchor output frame zero at the cut, even for variable-rate sources.
    filters.append(f'fps={TARGET_FPS}:start_time=0')
    filters.extend(_build_scale_filter(width, height, scale_mode, aspect_ratio))
    cmd.extend(['-vf', ','.join(filters), '-c:v', 'png'])
    return cmd


def _run_video(cmd, timeout):
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"ffmpeg timed out after {timeout} seconds") from exc
    except OSError as exc:
        raise RuntimeError(f"Could not run ffmpeg: {exc}") from exc
    if result.returncode:
        message = result.stderr.decode(errors='replace').strip()
        raise RuntimeError(f"ffmpeg video extraction failed: {message[-1000:]}")
    return result.stdout


def extract_frames(video_path, output_dir, ffmpeg='ffmpeg',
                   start_time=None, duration=None, deinterlace=False,
                   width=FRAME_WIDTH, height=FRAME_HEIGHT,
                   scale_mode=SCALE_STRETCH, aspect_ratio=None,
                   progress_callback=None):
    """Write PNGs at 24000/1001 fps and return their count. Times are in seconds."""
    cmd = _video_command(video_path, ffmpeg, start_time, deinterlace, width,
                         height, scale_mode, aspect_ratio)
    if duration is not None:
        if not math.isfinite(duration) or duration <= 0:
            raise ValueError("Duration must be finite and positive")
        cmd.extend(['-frames:v', str(max(1, round(duration * TARGET_FPS_FLOAT)))])

    os.makedirs(output_dir, exist_ok=True)
    if get_extracted_frames(output_dir):
        raise ValueError("Output directory already contains extracted frames")
    # The image2 muxer interprets percent signs in the entire output path.
    folder = os.fspath(output_dir).replace('%', '%%')
    cmd.extend(['-f', 'image2', os.path.join(folder, "frame_%06d.png")])
    _run_video(cmd, timeout=3600)
    frame_count = len(get_extracted_frames(output_dir))
    if progress_callback and frame_count > 0:
        progress_callback(frame_count, frame_count)
    return frame_count


def extract_single_frame(video_path, output_path, ffmpeg='ffmpeg',
                         seek_time=0, width=FRAME_WIDTH, height=FRAME_HEIGHT,
                         scale_mode=SCALE_STRETCH, aspect_ratio=None,
                         deinterlace=False):
    """Write the first PNG of a conversion starting at seek_time, or return False at EOF."""
    cmd = _video_command(video_path, ffmpeg, seek_time, deinterlace, width,
                         height, scale_mode, aspect_ratio)
    cmd.extend(['-frames:v', '1', '-f', 'image2pipe', 'pipe:1'])
    png = _run_video(cmd, timeout=30)
    if not png:
        return False
    with open(output_path, 'wb') as output:
        output.write(png)
    return True


def get_extracted_frames(output_dir):
    """Return sorted list of extracted PNG frame paths."""
    return sorted(glob.glob(os.path.join(glob.escape(os.fspath(output_dir)), "frame_*.png")))
