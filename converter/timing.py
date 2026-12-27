"""Shared timing contract for the converter and the paired SNES player."""

DEFAULT_FPS = 24
MIN_FPS = 1
MAX_FPS = 24  # Each frame requires two consecutive video fields, even on PAL.
AUDIO_SAMPLE_RATE = 44100
TIMING_VERSION = 1  # S-MSU1 header byte 31; zero denotes the legacy fixed-rate ROM.
FRAME_TAIL = 2
MAX_CHAPTER_FRAMES = 65535  # The ROM uses a 16-bit frame count and frame IDs.


def validate_fps(fps):
    try:
        value = int(fps)
    except (TypeError, ValueError, OverflowError):
        value = 0
    if value != fps or not MIN_FPS <= value <= MAX_FPS:
        raise ValueError(f"FPS must be a whole number from {MIN_FPS} to {MAX_FPS}.")
    return value


def samples_for_frames(frames, fps, sample_rate=AUDIO_SAMPLE_RATE):
    """Nearest integer sample boundary, computed directly, never accumulated."""
    fps = validate_fps(fps)
    return (2 * frames * sample_rate + fps) // (2 * fps)
