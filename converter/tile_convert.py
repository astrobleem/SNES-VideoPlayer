#!/usr/bin/env python3
"""Encode RGB frames as SNES 4bpp patterns, tilemaps and BGR555 palettes."""

import os
import tempfile
from pathlib import Path

# The pipeline already parallelizes frames. Avoid a second pool per worker.
os.environ['OPENBLAS_NUM_THREADS'] = '1'
os.environ['MKL_NUM_THREADS'] = '1'
os.environ['OMP_NUM_THREADS'] = '1'

import numpy as np
from PIL import Image

if __package__:
    from .tiledpalettequant import (RGB_WEIGHTS, color_distances, fit_tile_palettes,
                                    map_tiles, palette_colors)
else:
    from tiledpalettequant import (RGB_WEIGHTS, color_distances, fit_tile_palettes,
                                   map_tiles, palette_colors)


# ---------- Constants ----------
BPP = 4
MAX_PALETTES = 8          # Three palette bits in each BG tilemap entry
MAX_COLORS = MAX_PALETTES * (2 ** BPP)
MAX_TILES = 512           # $4000 bytes of patterns per VRAM buffer
DEFAULT_PALETTE_METHOD = 'tileaware'
FRAME_WIDTH = 256
FRAME_HEIGHT = 160
TILEMAP_WIDTH = 32        # tiles per row (256 / 8)
TILEMAP_HEIGHT = 20       # tiles per column (160 / 8)
TILEMAP_TARGET_SIZE = TILEMAP_WIDTH * TILEMAP_HEIGHT * 2  # 1280 bytes
BYTES_PER_TILE = 8 * BPP  # 32 bytes per 4BPP tile

# Dithering method constants
DITHER_NONE = 'none'
DITHER_FLOYD_STEINBERG = 'floyd-steinberg'
DITHER_ORDERED = 'ordered'
DEFAULT_DITHER = DITHER_NONE

# Conversion engine constants
ENGINE_BUILTIN = 'builtin'
ENGINE_SUPERFAMICONV = 'superfamiconv'
DEFAULT_ENGINE = ENGINE_BUILTIN

# 4x4 Bayer threshold matrix normalized to BGR555 quantization step (~+-4.1 in RGB-255 space)
_BAYER_4x4 = np.array([
    [ 0,  8,  2, 10],
    [12,  4, 14,  6],
    [ 3, 11,  1,  9],
    [15,  7, 13,  5],
], dtype=np.float32)
_BAYER_4x4_SCALED = ((_BAYER_4x4 + 0.5) / 16.0 - 0.5) * (255.0 / 31.0)


# ---------- K-means clustering ----------
def simple_kmeans(data, k, max_iter=20):
    """K-means++ clustering on (N, D) float32 array. Returns (labels, centers)."""
    N = data.shape[0]
    if N <= k:
        labels = np.arange(N, dtype=np.int32)
        centers = data.copy()
        if N < k:
            centers = np.vstack([centers, np.tile(centers[0], (k - N, 1))])
            labels = np.arange(N, dtype=np.int32)
        return labels, centers

    rng = np.random.RandomState(42)

    # K-means++ initialization
    centers = np.empty((k, data.shape[1]), dtype=data.dtype)
    idx = rng.randint(N)
    centers[0] = data[idx]

    for c in range(1, k):
        dists = np.min(np.sum((data[:, None, :] - centers[None, :c, :]) ** 2, axis=2), axis=1)
        total = dists.sum()
        if total == 0:
            idx = rng.randint(N)
        else:
            probs = dists / total
            probs /= probs.sum()
            idx = rng.choice(N, p=probs)
        centers[c] = data[idx]

    for _ in range(max_iter):
        dists = np.sum((data[:, None, :] - centers[None, :, :]) ** 2, axis=2)
        labels = np.argmin(dists, axis=1).astype(np.int32)

        new_centers = np.empty_like(centers)
        for c in range(k):
            mask = labels == c
            if mask.any():
                new_centers[c] = data[mask].mean(axis=0)
            else:
                new_centers[c] = centers[c]

        if np.allclose(new_centers, centers):
            break
        centers = new_centers

    return labels, centers


def rgb_to_bgr555(r, g, b):
    """Convert 8-bit RGB to SNES BGR555 (16-bit value)."""
    r5 = int(round(r * 31.0 / 255.0)) & 0x1F
    g5 = int(round(g * 31.0 / 255.0)) & 0x1F
    b5 = int(round(b * 31.0 / 255.0)) & 0x1F
    return r5 | (g5 << 5) | (b5 << 10)


def bgr555_to_rgb_float(bgr555):
    """Convert BGR555 to (R, G, B) as floats in 0-255 range."""
    r = (bgr555 & 0x1F) * (255.0 / 31.0)
    g = ((bgr555 >> 5) & 0x1F) * (255.0 / 31.0)
    b = ((bgr555 >> 10) & 0x1F) * (255.0 / 31.0)
    return (r, g, b)


def read_snes_palette(palette_file):
    """Read a SNES BGR555 palette file as float32 RGB."""
    return read_snes_palette_bytes(Path(palette_file).read_bytes())


def read_snes_palette_bytes(palette_bytes):
    """Read raw BGR555 words as float32 RGB in 0..255 units."""
    words = np.frombuffer(palette_bytes, dtype='<u2')
    palette = np.zeros((max(16, len(words)), 3), dtype=np.float32)
    for channel, shift in enumerate((0, 5, 10)):
        palette[:len(words), channel] = ((words >> shift) & 31) * (255.0 / 31.0)
    return palette


def _load_rgb(png_path, grayscale):
    with Image.open(png_path) as image:
        if grayscale:
            image = image.convert('L')
        return np.array(image.convert('RGB'), dtype=np.float32)


def _rgb_tiles(rgb):
    """Keep fractional precision until palette entries are written to CGRAM."""
    h, w = rgb.shape[:2]
    if h % 8 or w % 8:
        raise ValueError(f'Frame size {w}x{h} is not aligned to 8x8 tiles')
    tiles = rgb.reshape(h // 8, 8, w // 8, 8, 3).transpose(0, 2, 1, 3, 4)
    return tiles.reshape(-1, 64, 3) * (31.0 / 255.0)


def _fit_palettes(tiles, num_palettes, method):
    if not 1 <= num_palettes <= MAX_PALETTES:
        raise ValueError(f'Expected 1..{MAX_PALETTES} palettes')
    labels = None
    if method == 'kmeans':
        labels, _ = simple_kmeans(tiles.mean(axis=1), num_palettes)
    elif method != 'tileaware':
        raise ValueError(f'Unknown palette method {method}')
    return fit_tile_palettes(tiles, num_palettes, initial_labels=labels)


def compute_shared_palette(png_paths, num_palettes=MAX_PALETTES, grayscale=False,
                           palette_method=DEFAULT_PALETTE_METHOD):
    """Learn one set of colors from the sampled frames, retaining pixel counts."""
    samples = [_rgb_tiles(_load_rgb(path, grayscale)) for path in png_paths]
    if not samples:
        raise ValueError('A shared palette requires at least one frame')
    tiles = np.concatenate(samples)
    del samples
    return _fit_palettes(tiles, num_palettes, palette_method)


def _floyd_steinberg(rgb, labels, palettes):
    """Diffuse within palette boundaries. Limit residuals from out-of-gamut colors."""
    height, width = rgb.shape[:2]
    pixels = rgb * (31.0 / 255.0)
    colors = palette_colors(palettes)
    output = np.empty((height, width), dtype=np.uint8)
    pal_map = labels.repeat(8, axis=0).repeat(8, axis=1)
    # Each of the four diffusion destinations has a larger x + 2*y. Pixels on
    # the same diagonal can therefore be processed together without races.
    for diagonal in range(width + 2 * (height - 1)):
        y = np.arange(max(0, (diagonal - width + 2) // 2), min(height, diagonal // 2 + 1))
        x = diagonal - 2 * y
        p = pal_map[y, x]
        candidates = colors[p]
        delta = pixels[y, x, None, :] - candidates
        nearest = np.sum(delta * delta * RGB_WEIGHTS, axis=2).argmin(axis=1)
        output[y, x] = nearest + 1
        # Otherwise one missing hue can cause a long trail of unrelated dots.
        error = delta[np.arange(len(x)), nearest].clip(-1.5, 1.5)
        for dx, dy, weight in ((1, 0, 7), (-1, 1, 3), (0, 1, 5), (1, 1, 1)):
            xx, yy = x + dx, y + dy
            valid = (xx >= 0) & (xx < width) & (yy < height)
            same = pal_map[yy[valid], xx[valid]] == p[valid]
            destinations = np.flatnonzero(valid)[same]
            pixels[yy[destinations], xx[destinations]] += error[destinations] * (weight / 16.0)
    return output


def _map_pixels(rgb, tiles, palettes, dither_method):
    height, width = rgb.shape[:2]
    # Cluster numbers from another frame have no relation to palette IDs.
    # Score every palette using the original pixels and its actual opaque colors.
    indices, labels = map_tiles(tiles, palettes)
    grid = labels.reshape(height // 8, width // 8)
    if dither_method == DITHER_FLOYD_STEINBERG:
        return _floyd_steinberg(rgb, grid, palettes), grid
    if dither_method == DITHER_ORDERED:
        # Center the pattern on the original RGB, before 5-bit rounding.
        pattern = np.tile(_BAYER_4x4_SCALED, (2, 2)).reshape(64, 1)
        shifted = (tiles + pattern * (31.0 / 255.0)).clip(0, 31)
        for p, colors in enumerate(palette_colors(palettes)):
            mask = labels == p
            distances = color_distances(shifted[mask].reshape(-1, 3), colors)
            indices[mask] = distances.argmin(axis=1).reshape(-1, 64) + 1
    elif dither_method != DITHER_NONE:
        raise ValueError(f'Unknown dither method {dither_method}')
    blocks = indices.reshape(height // 8, width // 8, 8, 8)
    return blocks.transpose(0, 2, 1, 3).reshape(height, width), grid


def _orientations(blocks):
    """Yield 8x8 blocks in SNES order (bit 14 horizontal, bit 15 vertical)."""
    yield blocks
    yield blocks[:, :, ::-1]
    yield blocks[:, ::-1]
    yield blocks[:, ::-1, ::-1]


def encode_tiles_4bpp(pixel_indices, tile_palettes, width, height):
    """Encode 4bpp tiles, sharing exact and mirrored patterns across palettes."""
    tiles = pixel_indices.reshape(height // 8, 8, width // 8, 8)
    tiles = tiles.transpose(0, 2, 1, 3).reshape(-1, 8, 8)
    tilemap = np.asarray(tile_palettes, dtype='<u2').ravel() << 10
    lookup = {}
    unique = []
    for i, tile in enumerate(tiles):
        key = tile.tobytes()
        if key not in lookup:
            index = len(unique)
            unique.append(tile)
            for flip, variant in enumerate(_orientations(tile[None])):
                lookup.setdefault(variant.tobytes(), index | (flip << 14))
        tilemap[i] |= lookup[key]

    # Two pairs of planes, interleaved per scanline, most significant bit first.
    planes = np.asarray(unique)[:, :, None, :] >> np.arange(4, dtype=np.uint8)[None, :, None]
    packed = np.packbits(planes & 1, axis=-1).reshape(-1, 8, 2, 2)
    return packed.transpose(0, 2, 1, 3).tobytes(), tilemap.astype('<u2').tobytes()


def _encode_frame(png_path, num_palettes, dither_method, grayscale,
                  shared_palette, palette_method):
    """Keep the original RGB frame for scoring any necessary tile replacements."""
    rgb = _load_rgb(png_path, grayscale)
    tiles = _rgb_tiles(rgb)
    if rgb.shape[0] > FRAME_HEIGHT or rgb.shape[1] > FRAME_WIDTH:
        raise ValueError('Frame exceeds the 32x20 tilemap')
    palettes = shared_palette
    if palettes is None:
        palettes = _fit_palettes(tiles, num_palettes, palette_method)
    elif not 1 <= num_palettes <= MAX_PALETTES or np.shape(palettes) != (num_palettes, 16):
        raise ValueError('Shared palette must contain 16 colors for each of 1..8 palettes')

    indices, labels = _map_pixels(rgb, tiles, palettes, dither_method)
    tile_data, tilemap_data = encode_tiles_4bpp(indices, labels, rgb.shape[1], rgb.shape[0])
    return tile_data, tilemap_data, np.asarray(palettes, dtype='<u2').tobytes(), rgb


def per_tile_palette_optimize(png_path, pal_file, tile_file, map_file,
                              num_palettes=MAX_PALETTES, dither_method=DEFAULT_DITHER,
                              grayscale=False, shared_palette=None,
                              palette_method=DEFAULT_PALETTE_METHOD):
    """Write an unreduced frame and return the original pixels for reduce_tiles."""
    tiles, tilemap, palette, rgb = _encode_frame(
        png_path, num_palettes, dither_method, grayscale, shared_palette, palette_method)
    Path(pal_file).write_bytes(palette)
    Path(tile_file).write_bytes(tiles)
    Path(map_file).write_bytes(tilemap)
    return rgb


def pad_tilemap(tilemap_file):
    """Pad a short tilemap file to the player's 32x20 map size."""
    path = Path(tilemap_file)
    data = path.read_bytes()
    if len(data) < TILEMAP_TARGET_SIZE:
        path.write_bytes(pad_tilemap_bytes(data))


def pad_tilemap_bytes(tilemap_bytes):
    return tilemap_bytes.ljust(TILEMAP_TARGET_SIZE, b'\0')


def decode_tiles_4bpp_rgb(tiles_raw, palette_rgb, tile_pal_offsets=None):
    """Decode SNES 4BPP tiles to RGB values using the frame's actual palette.

    tiles_raw: (N, 32) uint8 array of raw SNES 4BPP tile data
    palette_rgb: (C, 3) float32 array of RGB values (C=16 single, C=128 multi)
    tile_pal_offsets: optional (N,) uint16, per-tile palette base offset
                      (palette_num * 16). If None, all tiles use palette 0.
    Returns: (N, 192) float32 array (64 pixels x 3 RGB channels)

    SNES 4BPP tile format (32 bytes per 8x8 tile):
      Bytes  0-15: bitplanes 0,1 interleaved by row (2 bytes/row x 8 rows)
      Bytes 16-31: bitplanes 2,3 interleaved by row (2 bytes/row x 8 rows)
    Each pixel's 4-bit color index = bp0 | (bp1<<1) | (bp2<<2) | (bp3<<3)
    """
    indices = _decode_indices(tiles_raw).reshape(len(tiles_raw), 64)
    if tile_pal_offsets is not None:
        indices = indices.astype(np.uint16) + tile_pal_offsets[:, None]
    return palette_rgb[indices].reshape(len(tiles_raw), 192)


def _decode_indices(tiles):
    planes = np.unpackbits(tiles.reshape(-1, 2, 8, 2, 1), axis=-1)
    planes = planes.transpose(0, 2, 4, 1, 3).reshape(-1, 8, 8, 4)
    return planes @ np.array([1, 2, 4, 8], dtype=np.uint8)


def _replacement_costs(indices, entries, palette, source):
    """Score every stored pattern in each position's own palette, including flips."""
    costs = np.full((len(entries), len(indices)), np.inf, dtype=np.float32)
    flips = np.zeros(costs.shape, dtype=np.uint16)
    pal_ids = (entries >> 10) & 7
    weights = np.sqrt(RGB_WEIGHTS)
    for p in np.unique(pal_ids):
        rows = np.flatnonzero(pal_ids == p)
        target = (source[rows] * weights).reshape(len(rows), -1)
        candidates = palette[16 * int(p) + indices] * weights
        # A flip changes the dot product but leaves the squared norm unchanged.
        norms = (target * target).sum(axis=1)[:, None] + (candidates ** 2).sum(axis=(1, 2, 3))
        for flip, oriented in enumerate(_orientations(candidates)):
            distance = norms - 2 * (target @ oriented.reshape(len(indices), -1).T)
            better = distance < costs[rows]
            costs[rows] = np.where(better, distance, costs[rows])
            flips[rows] = np.where(better, flip << 14, flips[rows])
    return costs, flips


def _select_patterns(costs, current, max_tiles):
    """Remove the pattern whose loss costs least across all map references.

    Track the next surviving choice at each position. If a replacement itself
    gets removed later, rescore against the original pixels, never a merge chain.
    """
    rows = np.arange(len(current))
    alive = np.ones(costs.shape[1], dtype=bool)
    error = costs[rows, current]
    costs[rows, current] = np.inf
    alternate = costs.argmin(axis=1)
    for _ in range(len(alive) - max_tiles):
        increase = costs[rows, alternate] - error
        penalty = np.bincount(current, weights=increase, minlength=len(alive))
        penalty[~alive] = np.inf
        drop = penalty.argmin()
        alive[drop] = False
        moved = current == drop
        current[moved] = alternate[moved]
        error[moved] = costs[moved, current[moved]]
        costs[:, drop] = np.inf
        costs[moved, current[moved]] = np.inf
        changed = moved | (alternate == drop)
        alternate[changed] = costs[changed].argmin(axis=1)
    return alive


def reduce_tiles_bytes(tile_data, tilemap_data, palette_bytes, max_tiles=MAX_TILES,
                       source_rgb=None):
    """Fit the VRAM budget with source-aware, palette-safe pattern reuse."""
    if not 1 <= max_tiles <= MAX_TILES:
        raise ValueError(f'Expected 1..{MAX_TILES} tiles')
    tiles = np.frombuffer(tile_data, dtype=np.uint8).reshape(-1, 32)
    if len(tiles) <= max_tiles:
        return tile_data, tilemap_data

    palette = read_snes_palette_bytes(palette_bytes)
    entries = np.frombuffer(tilemap_data, dtype='<u2')
    original = entries & 0x3ff
    indices = _decode_indices(tiles)
    if source_rgb is None:
        # Standalone reduction of an existing frame, including mirrored entries.
        displayed = np.stack(list(_orientations(indices)))[entries >> 14, original]
        source = palette[displayed + ((entries >> 10) & 7)[:, None, None] * 16]
    else:
        h, w = source_rgb.shape[:2]
        source = source_rgb.reshape(h // 8, 8, w // 8, 8, 3).transpose(0, 2, 1, 3, 4)
        source = source.reshape(-1, 8, 8, 3)

    costs, flips = _replacement_costs(indices, entries, palette, source)
    current = original.copy()
    alive = _select_patterns(costs, current, max_tiles)
    flags = entries & 0xfc00
    moved = current != original
    flags[moved] = (flags[moved] & 0x3c00) | flips[moved, current[moved]]
    remap = (np.cumsum(alive) - 1).astype(np.uint16)
    return tiles[alive].tobytes(), (flags | remap[current]).astype('<u2').tobytes()


def reduce_tiles(tile_file, tilemap_file, palette_file, max_tiles=MAX_TILES,
                 source_rgb=None):
    """Apply the same tile budget to an existing set of sidecar files."""
    tiles, tilemap = reduce_tiles_bytes(
        Path(tile_file).read_bytes(), Path(tilemap_file).read_bytes(),
        Path(palette_file).read_bytes(), max_tiles, source_rgb)
    Path(tile_file).write_bytes(tiles)
    Path(tilemap_file).write_bytes(tilemap)


# ---------- High-level conversion ----------
def convert_frame(png_path, num_palettes=MAX_PALETTES, max_tiles=MAX_TILES,
                  dither_method=DEFAULT_DITHER, engine=DEFAULT_ENGINE,
                  grayscale=False, shared_palette=None,
                  palette_method=DEFAULT_PALETTE_METHOD):
    """Write frame sidecars. Return (success, error_message)."""
    try:
        tiles, tilemap, palette = convert_frame_to_bytes(
            png_path, num_palettes, max_tiles, dither_method, engine,
            grayscale, shared_palette, palette_method)
        path = Path(png_path)
        path.with_suffix('.tiles').write_bytes(tiles)
        path.with_suffix('.tilemap').write_bytes(tilemap)
        path.with_suffix('.palette').write_bytes(palette)
    except Exception as exc:
        return False, str(exc)
    return True, ""


def convert_frame_to_bytes(png_path, num_palettes=MAX_PALETTES, max_tiles=MAX_TILES,
                           dither_method=DEFAULT_DITHER, engine=DEFAULT_ENGINE,
                           grayscale=False, shared_palette=None,
                           palette_method=DEFAULT_PALETTE_METHOD):
    """Return (tiles, tilemap, palette) without touching files beside the PNG."""
    if engine == ENGINE_SUPERFAMICONV:
        if not 1 <= num_palettes <= MAX_PALETTES or not 1 <= max_tiles <= MAX_TILES:
            raise ValueError(f'Expected 1..{MAX_PALETTES} palettes and 1..{MAX_TILES} tiles')
        if __package__:
            from .superfamiconv import convert_frame_sfc
        else:
            from superfamiconv import convert_frame_sfc
        # External tools require filenames. Give each worker its own directory.
        with tempfile.TemporaryDirectory() as workdir:
            base = Path(workdir) / 'frame'
            pal_file = base.with_suffix('.palette')
            tile_file = base.with_suffix('.tiles')
            map_file = base.with_suffix('.tilemap')
            if grayscale:
                with Image.open(png_path) as image:
                    png_path = base.with_suffix('.png')
                    image.convert('L').convert('RGB').save(png_path)
            convert_frame_sfc(str(png_path), str(pal_file), str(tile_file), str(map_file),
                              num_palettes=num_palettes, max_tiles=max_tiles)
            return tile_file.read_bytes(), map_file.read_bytes(), pal_file.read_bytes()

    if engine != ENGINE_BUILTIN:
        raise ValueError(f'Unknown converter engine {engine}')
    tiles, tilemap, palette, rgb = _encode_frame(
        png_path, num_palettes, dither_method, grayscale, shared_palette, palette_method)
    tiles, tilemap = reduce_tiles_bytes(tiles, tilemap, palette, max_tiles, source_rgb=rgb)
    return tiles, pad_tilemap_bytes(tilemap), palette
