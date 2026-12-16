#!/usr/bin/env python3
"""
segments.py - Per-segment quality settings for SNES-VideoPlayer converter

Allows different video segments to use different dithering, engine,
palette count, and max tile settings. Provides lookup by time or frame index,
split/delete operations for the GUI, and JSON serialization for the CLI.
"""

import json
import math
from dataclasses import dataclass, replace, asdict
from typing import List, Optional

if __package__:
    from .tile_convert import (DEFAULT_DITHER, DEFAULT_ENGINE, DEFAULT_PALETTE_METHOD,
                               MAX_PALETTES, MAX_TILES)
else:
    from tile_convert import (DEFAULT_DITHER, DEFAULT_ENGINE, DEFAULT_PALETTE_METHOD,
                              MAX_PALETTES, MAX_TILES)


@dataclass
class Segment:
    """Quality settings for one time range of the video."""
    start_time: float       # seconds, inclusive
    end_time: float         # seconds, exclusive
    dither_method: str      # 'none', 'floyd-steinberg', 'ordered'
    engine: str             # 'builtin', 'superfamiconv'
    num_palettes: int
    max_tiles: int
    grayscale: bool = False
    shared_palette: bool = False
    palette_method: str = DEFAULT_PALETTE_METHOD


class SegmentList:
    """Manages an ordered list of non-overlapping, contiguous segments."""

    MIN_SEGMENT_DURATION = 0.1  # seconds

    def __init__(self, segments: Optional[List[Segment]] = None):
        if segments:
            self.segments = list(segments)
        else:
            self.segments = []

    @classmethod
    def create_default(cls, duration: float, dither_method: str = DEFAULT_DITHER,
                       engine: str = DEFAULT_ENGINE, num_palettes: int = MAX_PALETTES,
                       max_tiles: int = MAX_TILES, grayscale: bool = False,
                       shared_palette: bool = False,
                       palette_method: str = DEFAULT_PALETTE_METHOD) -> 'SegmentList':
        """Create a SegmentList with one segment covering the full duration."""
        seg = Segment(
            start_time=0.0,
            end_time=max(duration, 0.1),
            dither_method=dither_method,
            engine=engine,
            num_palettes=num_palettes,
            max_tiles=max_tiles,
            grayscale=grayscale,
            shared_palette=shared_palette,
            palette_method=palette_method,
        )
        return cls([seg])

    def settings_for_time(self, t: float) -> Optional[Segment]:
        """Return the segment containing time t, or None if out of range."""
        for seg in self.segments:
            if seg.start_time <= t < seg.end_time:
                return seg
        # Edge case: t exactly equals the last segment's end_time
        if self.segments and t >= self.segments[-1].end_time:
            return self.segments[-1]
        return None

    def settings_for_frame(self, frame_index: int, fps: float,
                           start_offset: float = 0.0) -> Optional[Segment]:
        """Return the segment for a given frame index.

        Args:
            frame_index: 0-based frame number
            fps: frames per second
            start_offset: video start time offset (for trimmed videos)
        """
        t = start_offset + frame_index / fps
        return self.settings_for_time(t)

    def segment_index_for_time(self, t: float) -> int:
        """Return the index of the segment containing time t."""
        for i, seg in enumerate(self.segments):
            if seg.start_time <= t < seg.end_time:
                return i
        # Edge case: at or past end
        if self.segments:
            return len(self.segments) - 1
        return 0

    def split_at(self, t: float) -> Optional[int]:
        """Split the segment containing time t into two halves with identical settings.

        Returns the index of the new (right) segment, or None if the split
        would create a segment shorter than MIN_SEGMENT_DURATION.
        """
        if not self.segments:
            return None
        idx = self.segment_index_for_time(t)
        seg = self.segments[idx]

        # Check minimum duration on both halves
        left_dur = t - seg.start_time
        right_dur = seg.end_time - t
        if left_dur < self.MIN_SEGMENT_DURATION or right_dur < self.MIN_SEGMENT_DURATION:
            return None

        self.segments[idx:idx + 1] = [replace(seg, end_time=t), replace(seg, start_time=t)]
        return idx + 1

    def delete_segment(self, idx: int) -> bool:
        """Delete segment at idx by merging it into a neighbor.

        Merges into left neighbor if possible, otherwise right neighbor.
        Returns False if only one segment remains (cannot delete).
        """
        if len(self.segments) <= 1:
            return False
        if idx < 0 or idx >= len(self.segments):
            return False

        removed = self.segments.pop(idx)

        if idx > 0:
            # Merge into left neighbor
            self.segments[idx - 1].end_time = removed.end_time
        else:
            # No left neighbor — merge into new first segment (expand its start)
            self.segments[0].start_time = removed.start_time

        return True

    def update_duration(self, new_duration: float):
        """Clamp or extend segments when video duration changes."""
        if not self.segments:
            return

        new_duration = max(new_duration, 0.1)

        # Remove segments that start beyond the new duration
        self.segments = [s for s in self.segments if s.start_time < new_duration]

        if not self.segments:
            self.segments = self.create_default(new_duration).segments
            return

        # Clamp the last segment's end_time
        self.segments[-1].end_time = new_duration

    def to_json(self) -> str:
        """Serialize to JSON string."""
        return json.dumps([asdict(s) for s in self.segments], indent=2)

    @classmethod
    def from_json(cls, json_str: str) -> 'SegmentList':
        """Deserialize from JSON string."""
        data = json.loads(json_str)
        if not isinstance(data, list) or not data:
            raise ValueError("Expected a nonempty list of segments")
        segments = []
        for i, entry in enumerate(data, 1):
            if not isinstance(entry, dict):
                raise ValueError(f"Segment {i} must be a JSON object")
            # Older files used K-means exclusively. Keep the original choice.
            entry.setdefault('palette_method', 'kmeans')
            try:
                seg = Segment(**entry)
            except TypeError as exc:
                raise ValueError(f"Invalid segment {i}. {exc}") from exc
            if (not all(type(t) in (int, float) and math.isfinite(t)
                        for t in (seg.start_time, seg.end_time))
                    or seg.start_time < 0 or seg.end_time <= seg.start_time
                    or (segments and segments[-1].end_time != seg.start_time)):
                raise ValueError(f"Segment {i} must have contiguous, increasing timestamps")
            if type(seg.num_palettes) is not int or not 1 <= seg.num_palettes <= MAX_PALETTES:
                raise ValueError(f"Segment {i} needs 1 to {MAX_PALETTES} palettes")
            if type(seg.max_tiles) is not int or not 1 <= seg.max_tiles <= MAX_TILES:
                raise ValueError(f"Segment {i} needs 1 to {MAX_TILES} tiles")
            if (seg.palette_method not in ('tileaware', 'kmeans')
                    or seg.dither_method not in ('none', 'ordered', 'floyd-steinberg')
                    or seg.engine not in ('builtin', 'superfamiconv')
                    or not isinstance(seg.grayscale, bool)
                    or not isinstance(seg.shared_palette, bool)):
                raise ValueError(f"Segment {i} has invalid quality settings")
            segments.append(seg)
        return cls(segments)

    @classmethod
    def from_json_file(cls, path: str) -> 'SegmentList':
        """Load from a JSON file."""
        with open(path, 'r', encoding='utf-8-sig') as f:
            return cls.from_json(f.read())

    def __len__(self):
        return len(self.segments)
