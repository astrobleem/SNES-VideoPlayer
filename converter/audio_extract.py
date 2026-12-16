#!/usr/bin/env python3
"""
audio_extract.py - ffmpeg audio extraction to MSU-1 PCM format for SNES-VideoPlayer

Extracts audio from video files and converts to MSU-1 PCM format:
  - 44100 Hz sample rate
  - Stereo (2 channels)
  - 16-bit signed little-endian samples
  - "MSU1" magic header + 4-byte loop point (LE)
"""

import math
import os
import shutil
import struct
import subprocess
import tempfile

# MSU-1 audio constants
AUDIO_SAMPLE_RATE = 44100
AUDIO_CHANNELS = 2
MSU1_MAGIC = b"MSU1"
MSU1_AUDIO_HEADER = MSU1_MAGIC + struct.pack('<I', 0)  # "MSU1" + loop_point=0 (no loop)


def find_ffmpeg():
    """Find ffmpeg executable."""
    ffmpeg = shutil.which('ffmpeg')
    if ffmpeg:
        return ffmpeg
    return 'ffmpeg'


class NoAudioStreamError(RuntimeError):
    """The input contains no audio stream to convert."""


def extract_audio(input_path, output_pcm_path, ffmpeg='ffmpeg',
                  start_time=None, duration=None, loop_point=0,
                  sample_rate=AUDIO_SAMPLE_RATE, channels=AUDIO_CHANNELS,
                  target_samples=None):
    """Extract MSU-1 PCM starting at the requested point on the video timeline.

    When supplied, target_samples is the exact number of stereo sample frames
    to write. Pad short audio (including cuts after its end) with silence.
    """
    start = 0.0 if start_time is None else start_time
    if not math.isfinite(start) or start < 0:
        raise ValueError("Start time must be finite and nonnegative")
    if duration is not None and (not math.isfinite(duration) or duration <= 0):
        raise ValueError("Duration must be finite and positive")
    if target_samples is not None and (not isinstance(target_samples, int) or target_samples <= 0):
        raise ValueError("Target sample count must be a positive integer")

    # Decode from the beginning. An input seek can lose samples to coarse
    # packet timestamps or change the resampler phase. Keep any initial delay
    # as silence, then cut at the exact requested output sample.
    first = round(start * sample_rate)
    length = target_samples
    if duration is not None:
        limit = round(duration * sample_rate)
        length = min(limit, length) if length is not None else limit
    trim = f'atrim=start_sample={first}'
    if length is not None:
        trim += f':end_sample={first + length}'
    cmd = [
        ffmpeg, '-nostdin', '-v', 'error', '-xerror', '-i', input_path, '-map', '0:a:0',
        '-af', f'aresample={sample_rate}:async=1:first_pts=0,{trim},asetpts=PTS-STARTPTS',
        '-ar', str(sample_rate), '-ac', str(channels),
        '-f', 's16le', '-c:a', 'pcm_s16le', 'pipe:1'
    ]

    # FFmpeg writes straight after the header. Never buffer the track in RAM
    # or expose a partial replacement of a previously converted PCM.
    header = MSU1_MAGIC + struct.pack('<I', loop_point)
    folder = os.path.dirname(os.path.abspath(output_pcm_path))
    tmp = tempfile.NamedTemporaryFile(dir=folder, suffix='.pcm', delete=False)
    try:
        with tmp:
            tmp.write(header)
            tmp.flush()
            result = subprocess.run(cmd, stdout=tmp, stderr=subprocess.PIPE, timeout=3600)
            if result.returncode:
                message = result.stderr.decode(errors='replace').strip()
                if 'matches no streams' in message:
                    raise NoAudioStreamError("Input has no audio stream")
                raise RuntimeError(f"ffmpeg audio extraction failed: {message[-1000:]}")
            if target_samples is not None:
                tmp.truncate(len(header) + target_samples * channels * 2)
            elif os.fstat(tmp.fileno()).st_size == len(header):
                raise RuntimeError("No audio samples in selected time range")
        os.replace(tmp.name, output_pcm_path)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("ffmpeg audio extraction timed out (>1 hour)") from exc
    except OSError as exc:
        raise RuntimeError(f"Could not extract PCM: {exc}") from exc
    finally:
        if os.path.exists(tmp.name):
            os.remove(tmp.name)
    return True


def extract_audio_from_video(video_path, output_pcm_path, ffmpeg='ffmpeg',
                             duration=None, loop_point=0, start_time=None,
                             target_samples=None):
    """Extract 44.1 kHz stereo PCM, or raise NoAudioStreamError for silent video."""
    return extract_audio(
        video_path, output_pcm_path, ffmpeg=ffmpeg, duration=duration,
        loop_point=loop_point, start_time=start_time, target_samples=target_samples
    )


def get_audio_duration_samples(pcm_path):
    """Read an MSU-1 PCM file and return duration in samples.

    MSU-1 PCM format: 8-byte header + raw 16-bit stereo samples.
    Each sample frame = 4 bytes (2 channels x 2 bytes).
    """
    if not os.path.isfile(pcm_path):
        return 0
    file_size = os.path.getsize(pcm_path)
    if file_size <= 8:
        return 0
    # Subtract 8-byte header, divide by 4 (stereo 16-bit = 4 bytes per sample frame)
    return (file_size - 8) // 4


def get_audio_duration_seconds(pcm_path, sample_rate=AUDIO_SAMPLE_RATE):
    """Read an MSU-1 PCM file and return duration in seconds."""
    samples = get_audio_duration_samples(pcm_path)
    if samples == 0:
        return 0.0
    return samples / sample_rate
