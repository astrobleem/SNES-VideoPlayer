#!/usr/bin/env python3
"""Exercise the player ROM, MSU reader and PCM controls in a headless Snes9x core.

Run: python tools/check_snes_player.py /path/to/snes9x_libretro.so [--rom ROM]
Requires NumPy. Clips are generated in a temporary directory. The PAL check
uses a copy of the ROM in memory, leaving the original NTSC file untouched.
"""

import argparse
import ctypes as c
import os
from pathlib import Path
import struct
import sys
import tempfile

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'converter'))
from msu_package import package_single_chapter

GAME = 'SNESVideoPlayer'


def make_clip(folder, count, tiles, palettes, legacy=False, sound=True):
    """Return a pixel-exact lookup from visible 256x160 image to source index."""
    frames = []
    images = {}
    cells = np.arange(20 * 32).reshape(20, 32)
    palette = np.arange(palettes * 16)
    # Three base-15 digits distinguish all 512 tiles. Every scanline is opaque.
    rows = np.arange(tiles)[:, None] // [1, 15, 225, 1, 15, 225, 1, 15] + np.arange(8)
    for k in range(count):
        ids = (cells + k) % tiles
        banks = (cells // 5 + k) % palettes
        flip = (cells + k) % 3 == 0
        tilemap = (ids | (banks << 10) | (flip.astype(int) << 15)).astype('<u2').tobytes()
        indices = (rows + k) % 15 + 1
        planes = ((indices[:, None, :] >> np.arange(4)[None, :, None]) & 1).astype('u1') * 255
        data = planes.reshape(tiles, 2, 2, 8).transpose(0, 1, 3, 2).tobytes()
        r, g, b = palette * 9 % 31 + 1, palette % 7 + 1, k % 31 + 1
        colors = r | (g << 5) | (b << 10)
        frames.append((data, tilemap, colors.astype('<u2').tobytes()))

        # Render directly from the source indices, independent of SNES packing.
        rgb = (r << 11) | (g << 6) | b
        pixels = indices[ids]
        blocks = rgb[16 * banks[..., None] + np.where(flip[..., None], pixels[..., ::-1], pixels)]
        lines = blocks.transpose(0, 2, 1).reshape(160, 32)
        images[lines.repeat(8, axis=1).astype(np.uint16).tobytes()] = k
    if legacy:
        frames.extend([frames[-1]] * 2)
    pcm = b''
    if sound:
        # A loud lead-in makes an erroneous restart on resume distinguishable.
        t = np.arange(round(count * 44100 * 1001 / 24000))
        samples = np.sin(t / 8) * np.where(t < 44100 // 3, 16000, 8000)
        pcm = b'MSU1' + bytes(4) + samples.repeat(2).astype('<i2').tobytes()
    package_single_chapter(str(folder / f'{GAME}.msu'), frames, pcm)
    return images


def add_gaps(path):
    """Force the sequential reader to recover via the frame pointer table."""
    data = bytearray(path.read_bytes())
    chapter = struct.unpack_from('<I', data, 32)[0]
    count = struct.unpack_from('<I', data, chapter)[0] >> 8
    # Alternate wrong IDs and correct IDs with invalid lengths. Every pointer
    # still points to the real frame immediately following its six-byte gap.
    for n in range(1, count):
        slot = chapter + 4 + 4 * n
        offset = struct.unpack_from('<I', data, slot)[0] + 6 * (n - 1)
        data[offset:offset] = struct.pack('<HI', n if n % 2 else 0xffff, 0)
        struct.pack_into('<I', data, slot, offset + 6)
    path.write_bytes(data)


class GameInfo(c.Structure):
    _fields_ = [('path', c.c_char_p), ('data', c.c_void_p), ('size', c.c_size_t), ('meta', c.c_char_p)]


class Player:
    """Minimal libretro frontend with a Start button and captured RGB565 and PCM."""

    def __init__(self, core_path, folder, rom):
        self.frame = None
        self.start = False
        core = self.core = c.CDLL(str(core_path))
        self.callbacks = []
        ptr, ui, size = c.c_void_p, c.c_uint, c.c_size_t

        def register(name, fn, *types):
            callback = c.CFUNCTYPE(*types)(fn)
            self.callbacks.append(callback)  # Keep native callbacks alive.
            getattr(core, 'retro_set_' + name)(callback)

        # Pixel format, input descriptors, no-game support and controller metadata.
        register('environment', lambda cmd, data: cmd in (10, 11, 18, 35, 36), c.c_bool, ui, ptr)
        register('video_refresh', self.video, None, ptr, ui, ui, size)
        register('audio_sample', lambda l, r: None, None, c.c_int16, c.c_int16)
        register('audio_sample_batch', self.audio, size, ptr, size)
        register('input_poll', lambda: None, None)
        register('input_state', lambda p, d, i, b: int(self.start and p == 0 and b == 3),
                 c.c_int16, ui, ui, ui, ui)
        core.retro_init()
        self.buf = c.create_string_buffer(rom)
        info = GameInfo(os.fsencode(folder / f'{GAME}.sfc'), c.addressof(self.buf), len(rom), None)
        core.retro_load_game.restype = c.c_bool
        if not core.retro_load_game(c.byref(info)):
            core.retro_deinit()
            raise RuntimeError('Snes9x failed to load the player ROM')

    def audio(self, data, n):
        if n:
            samples = (c.c_int16 * (n * 2)).from_address(data)
            self.peak = max(self.peak, np.abs(np.ctypeslib.as_array(samples)).max())
        return n

    def video(self, data, width, height, pitch):
        if data:
            pixels = (c.c_uint16 * (height * pitch // 2)).from_address(data)
            self.frame = np.ctypeslib.as_array(pixels).reshape(height, -1)[:, :width].copy()

    def tick(self, start=False):
        self.start, self.peak = start, 0
        self.core.retro_run()

    def close(self):
        self.core.retro_unload_game()
        self.core.retro_deinit()


def play(player, images, *, legacy, sound, pal):
    if player.core.retro_get_region() != int(pal):
        raise AssertionError('Snes9x selected the wrong region')
    ticks_per_frame = (50.00698 if pal else 60.09881) * 1001 / 24000
    top = 31 if pal else 26
    bottom = top + 160
    for _ in range(150):
        player.tick()
    if player.frame is None or not player.frame.any() or player.peak:
        raise AssertionError('Expected a visible, idle title before Start')
    for tick in range(90):
        player.tick(start=(tick == 0))
        if np.count_nonzero(player.frame.any(axis=1)) > 80:
            break
        if player.peak:
            raise AssertionError('PCM started before the first video frame')
    else:
        raise AssertionError('No video after Start')

    count = len(images)
    current = -1
    changed = 0
    paused = None
    loop_tick = None
    for tick in range(int(count * ticks_per_frame) + 100):
        if tick:
            player.tick(start=legacy and tick in (45, 85))
        frame = player.frame
        if frame.shape != (224, 256) or frame[:top].any() or frame[bottom:].any():
            raise AssertionError(f'Tick {tick}: expected a 256x160 viewport at y={top}')
        # Snes9x can replicate a green bit in RGB565. Compare all 15 native bits.
        index = images.get((frame[top:bottom] & 0xffdf).tobytes())
        if index is None:
            active = np.flatnonzero(frame.any(axis=1))
            raise AssertionError(f'Tick {tick} after frame {current}: invalid colors, tiles or crop '
                                 f'({len(active)} lit rows from {active[:1]} to {active[-1:]})')
        if index != current:
            if index != (current + 1) % count:
                raise AssertionError(f'Tick {tick}: skipped from frame {current} to {index}')
            if not legacy and loop_tick is None:
                if current >= 0 and tick - changed not in (2, 3):
                    raise AssertionError(f'Tick {tick}: frame {current} held for {tick - changed} ticks')
                if abs(tick - (current + 1) * ticks_per_frame) > 1:
                    raise AssertionError(f'Tick {tick}: frame {index} drifted from 24000/1001 fps')
            if index == 0 and current >= 0:
                loop_tick = tick
            changed = tick
            current = index

        if legacy and tick == 50:
            paused = index
        if legacy and 50 <= tick < 85 and (index != paused or player.peak > 10):
            raise AssertionError(f'Tick {tick}: pause failed to freeze both video and PCM')
        if legacy and 90 <= tick < 100 and not 7900 <= player.peak <= 8100:
            raise AssertionError(f'Tick {tick}: PCM failed to resume at the previous position')
        if not sound and player.peak:
            raise AssertionError(f'Tick {tick}: unexpected audio in silent clip')
        if sound and tick <= 6 and player.peak < 15000:
            raise AssertionError(f'Tick {tick}: expected PCM lead-in')
        if count == 1 and tick >= 30:
            if player.peak < 15000:
                raise AssertionError('Single-frame loop stopped the PCM track')
            return
        if loop_tick is not None and tick == loop_tick + 4:
            if sound and player.peak < 15000:
                raise AssertionError('PCM did not restart with the video')
            return
    raise AssertionError(f'Video did not loop after {count} frames, stuck on {current}')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('core', type=Path, help='Snes9x libretro shared library')
    parser.add_argument('--rom', type=Path, default=ROOT / 'prebuilt' / f'{GAME}.sfc')
    args = parser.parse_args()
    rom = args.rom.read_bytes()
    checksum = sum(rom) & 0xffff
    if struct.unpack_from('<HH', rom, 0xffdc) != (checksum ^ 0xffff, checksum):
        raise AssertionError('Invalid HiROM checksum')
    pal_rom = bytearray(rom)
    pal_rom[0xffd9] = 2  # Select PAL timing in Snes9x for this copy only.
    checksum = sum(pal_rom) & 0xffff
    struct.pack_into('<HH', pal_rom, 0xffdc, checksum ^ 0xffff, checksum)
    for case, count, tiles, palettes in (
        ('cadence', 400, 512, 8),
        ('legacy', 48, 384, 2),
        ('recovery', 17, 257, 3),
        ('silent', 2, 512, 8),
        ('single', 1, 512, 8),
    ):
        legacy, sound = case == 'legacy', case != 'silent'
        with tempfile.TemporaryDirectory() as path:
            folder = Path(path)
            images = make_clip(folder, count, tiles, palettes, legacy, sound)
            if case == 'recovery':
                add_gaps(folder / f'{GAME}.msu')
            for region, binary in [('NTSC', rom), ('PAL', bytes(pal_rom))]:
                player = Player(args.core.resolve(), folder, binary)
                try:
                    play(player, images, legacy=legacy, sound=sound, pal=(region == 'PAL'))
                finally:
                    player.close()
                print(f'PASS {region} {case}  frames={count}  tiles={tiles}  palettes={palettes}',
                      file=sys.stderr)


if __name__ == '__main__':
    main()
