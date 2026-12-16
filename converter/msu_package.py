#!/usr/bin/env python3
"""
msu_package.py - MSU-1 file writer for SNES-VideoPlayer

Packages tile/tilemap/palette frame data and audio into a single .msu file
using the S-MSU1 binary format. Designed for single-chapter video playback.

Binary format:
  Header (0x20 bytes):
    +0x00: "S-MSU1" (6 bytes magic)
    +0x06: Title (21 bytes, uppercase ASCII, space-padded)
    +0x1B: Color depth code (5 = 4BPP)
    +0x1C: FPS (1 byte)
    +0x1D: Chapter count (2 bytes LE)
    +0x1F: Padding to 0x20

  Chapter pointer table:
    N x 4-byte LE pointers to chapter data

  Per chapter:
    +0x00: Chapter ID (1 byte)
    +0x01: Frame count (3 bytes LE)
    Then: N x 4-byte LE pointers to frame data

  Per frame:
    +0x00: Frame ID (2 bytes LE)
    +0x02: Length header (4 bytes LE, packed tilemap/tile/palette sizes)
    +0x06: Tilemap data
    +0x06+tm_len: Tile data
    +0x06+tm_len+tl_len: Palette data
"""

import os
import struct
import logging


# Constants matching msu1blockwriter.py
HEADER_SIZE = 0x20
CHAPTER_SIZE = 0x4
POINTER_SIZE = 0x4
FRAME_SIZE = 0x6

MSU_TITLE = "SNES VIDEO PLAYER    "  # 21 chars, space-padded
MSU_MAGIC = b"S-MSU1"
BPP = 4
FPS = 24
COLOR_DEPTH_CODE = 5  # 4BPP


class MsuFrame:
    """A single video frame with tile/tilemap/palette data."""

    def __init__(self, tiles, tilemap, palette):
        self.tiles = tiles
        self.tilemap = tilemap
        self.palette = palette
        self.length = len(tiles) + len(tilemap) + len(palette)


class MsuChapter:
    """A chapter containing a sequence of video frames and optional audio."""

    def __init__(self, chapter_id=0, name="chapter"):
        self.id = chapter_id
        self.name = name
        self.frames = []
        self.audio = b''

    def add_frame(self, tiles, tilemap, palette):
        """Add a frame to this chapter."""
        self.frames.append(MsuFrame(tiles, tilemap, palette))

    def set_audio(self, audio_data):
        """Set the MSU-1 PCM audio data (with MSU1 header) for this chapter."""
        self.audio = audio_data


def write_pointer(f, pointer):
    """Write a 4-byte LE pointer."""
    f.write(struct.pack('<I', pointer))


MAX_FILE_SIZE = 0xffffffff  # 32-bit MSU-1 addressing, also fits FAT32
MAX_FRAME_COUNT = 0xffffff


def _frame_header(frame, depth):
    """Check lengths before packing. Truncating them corrupts the next frame."""
    tm, tl, pal = len(frame.tilemap), len(frame.tiles), len(frame.palette)
    if not (0 < tm < 4096 and tm % 2 == 0 and 0 < tl < (2048 << depth)
            and tl % (1 << depth) == 0 and 0 < pal < 512 and pal % 2 == 0):
        raise ValueError("Invalid MSU frame lengths")
    if depth == COLOR_DEPTH_CODE:
        if tm != 1280 or tl > 512 * 32 or pal > 8 * 32 or pal % 32:
            raise ValueError("Frame exceeds the player's tilemap, pattern or palette limits")
        # Bits 13..15 are priority and flips, not part of either index.
        for entry, in struct.iter_unpack('<H', frame.tilemap):
            if (entry & 0x3ff) >= tl // 32 or ((entry >> 10) & 7) >= pal // 32:
                raise ValueError("Tilemap references an absent tile or palette")
    return (tm // 2) | ((tl >> depth) << 11) | ((pal // 2) << 22)


def _write_msu(outfile, chapters, title, fps, bpp):
    """Write (id, count, frame iterator, PCM bytes) records in chapter ID order."""
    if bpp not in (2, 4, 8):
        raise ValueError(f"Invalid BPP: {bpp}")
    depth = {2: 4, 4: 5, 8: 6}[bpp]
    by_id = {}
    for chapter in chapters:
        cid, count, _, _ = chapter
        if not 0 <= cid <= 255 or cid in by_id:
            raise ValueError(f"Invalid or duplicate chapter ID: {cid}")
        if not 0 <= count <= MAX_FRAME_COUNT:
            raise ValueError("Frame count does not fit in the chapter header")
        by_id[cid] = chapter
    if not any(count for _, count, _, _ in by_id.values()):
        raise ValueError("No chapters with frames to package")

    slots = max(by_id) + 1
    dummy = HEADER_SIZE + slots * POINTER_SIZE
    # Reserve pointer tables, then stream the frames. Only offsets are retained.
    with open(outfile, 'wb') as f:
        f.write(struct.pack('<6s21sBBHx', MSU_MAGIC, title.upper().encode('ascii').ljust(21),
                            depth, fps, slots))
        position = dummy + CHAPTER_SIZE
        for cid in range(slots):
            count = by_id[cid][1] if cid in by_id else 0
            write_pointer(f, position if count else dummy)
            if count:
                position += CHAPTER_SIZE + count * POINTER_SIZE
        write_pointer(f, 0xff)
        table = f.tell()
        f.seek(position)
        for cid in sorted(by_id):
            _, count, frames, _ = by_id[cid]
            if not count:
                continue
            pointers = bytearray()
            for idx, frame in enumerate(frames):
                if idx >= count:
                    raise ValueError(f"Chapter {cid} contains too many frames")
                if f.tell() + FRAME_SIZE + frame.length > MAX_FILE_SIZE:
                    raise ValueError("MSU exceeds 4 GiB. Split the video into shorter clips.")
                pointers.extend(struct.pack('<I', f.tell()))
                # The chapter count is 24-bit. Only the low word of the ID is on disk.
                f.write(struct.pack('<HI', idx & 0xffff, _frame_header(frame, depth)))
                f.write(frame.tilemap)
                f.write(frame.tiles)
                f.write(frame.palette)
            if len(pointers) != count * POINTER_SIZE:
                raise ValueError(f"Chapter {cid} contains too few frames")
            end = f.tell()
            f.seek(table)
            write_pointer(f, (count << 8) | cid)
            f.write(pointers)
            table = f.tell()
            f.seek(end)

    for cid, count, _, audio in by_id.values():
        if count and audio:
            with open(f"{os.path.splitext(outfile)[0]}-{cid}.pcm", 'wb') as track:
                track.write(audio)
    logging.getLogger(__name__).info("Wrote %s (%.1f MiB)", outfile, os.path.getsize(outfile) / 2**20)
    return True


def package_msu(outfile, chapters, title=MSU_TITLE, fps=FPS, bpp=BPP):
    """Package MsuChapter objects, allowing sparse or unordered chapter IDs."""
    records = ((c.id, len(c.frames), c.frames, c.audio) for c in chapters)
    return _write_msu(outfile, records, title, fps, bpp)


def package_single_chapter(outfile, frame_data_list, audio_data=b'',
                           title=MSU_TITLE, fps=FPS, chapter_id=0, frame_count=None):
    """Package (tiles, tilemap, palette) tuples. Supply frame_count to stream an iterator."""
    if frame_count is None:
        if not hasattr(frame_data_list, '__len__'):
            frame_data_list = list(frame_data_list)
        frame_count = len(frame_data_list)
    frames = (MsuFrame(*data) for data in frame_data_list)
    return _write_msu(outfile, [(chapter_id, frame_count, frames, audio_data)], title, fps, BPP)
