"""
Tile-aware palette optimizer for SNES graphics.

Jointly assigns tiles to sub-palettes and optimizes palette colors using
iterative k-means, minimizing per-tile quantization error with perceptual
color weighting. Based on tiledpalettequant by Rilden
(https://github.com/rilden/tiledpalettequant).
"""

import numpy as np


def _bgr555_to_components(colors):
    """Decompose BGR555 array into float R, G, B component arrays (0-31)."""
    return tuple(((colors >> shift) & 31).astype(np.float32) for shift in (0, 5, 10))


def _components_to_bgr555(r, g, b):
    """Convert float R, G, B (0-31) back to BGR555 uint16."""
    ri = np.clip(np.round(r), 0, 31).astype(np.int32)
    gi = np.clip(np.round(g), 0, 31).astype(np.int32)
    bi = np.clip(np.round(b), 0, 31).astype(np.int32)
    return (ri | (gi << 5) | (bi << 10)).astype(np.uint16)


# All fitting, tile assignment and pixel mapping use the same RGB metric.
# Give luminance detail more weight without discarding blue/purple shading.
RGB_WEIGHTS = np.array([2.0, 3.0, 1.5], dtype=np.float32)


def _pixel_norms(pixels):
    """The squared RGB term is constant across palettes and Lloyd iterations."""
    return (pixels * pixels * RGB_WEIGHTS).sum(axis=1)[:, None]


def color_distances(pixels, centers, norms=None):
    """Weighted squared distances, without an N x K x 3 temporary."""
    weighted = centers * RGB_WEIGHTS
    distances = pixels @ (-2 * weighted).T
    distances += (centers * weighted).sum(axis=1)
    distances += _pixel_norms(pixels) if norms is None else norms
    return np.maximum(distances, 0, out=distances)


def _fit_colors(colors, counts, size):
    """Weighted Lloyd fitting with deterministic seeds and a discrete final pass."""
    if len(colors) <= size:
        return colors[np.arange(size) % len(colors)].round()

    centers = np.empty((size, 3), dtype=np.float32)
    centers[0] = np.average(colors, weights=counts, axis=0)
    # Seed poorly represented shades, balancing area against rare highlights.
    norms = _pixel_norms(colors)
    importance = counts ** 0.65
    nearest = np.full(len(colors), np.inf)
    for i in range(1, size):
        distance = color_distances(colors, centers[i-1:i], norms)[:, 0]
        nearest = np.minimum(nearest, distance)
        centers[i] = colors[np.argmax(importance * nearest)]

    weighted_channels = colors.T * counts
    for iteration in range(10):
        distances = color_distances(colors, centers, norms)
        labels = distances.argmin(axis=1)
        mass = np.bincount(labels, weights=counts, minlength=size)
        sums = np.stack([np.bincount(labels, weights=channel, minlength=size)
                         for channel in weighted_channels], axis=1)
        updated = (sums / np.maximum(mass, 1)[:, None]).astype(np.float32)
        # After initialization, optimize on the actual 5-bit hardware grid.
        if iteration >= 5:
            updated = updated.round()
        if not mass.all():
            error = distances.min(axis=1)
            for i in np.flatnonzero(mass == 0):
                updated[i] = colors[np.argmax(error * counts)].round()
                error = np.minimum(error, color_distances(colors, updated[i:i+1], norms)[:, 0])
        if np.array_equal(centers, updated):
            break
        centers = updated
    return centers.round()


def _color_bins(tiles):
    """Group pixels by 15-bit word, keeping each bin's true RGB mean and area."""
    pixels = tiles.reshape(-1, 3)
    words = _components_to_bgr555(*pixels.T)
    counts = np.bincount(words)
    used = counts > 0
    keys = (np.cumsum(used) - 1)[words].reshape(tiles.shape[:2])
    sums = np.stack([np.bincount(words, weights=channel) for channel in pixels.T], axis=1)
    colors = (sums[used] / counts[used, None]).astype(np.float32)
    return colors, keys


def fit_tile_palettes(tiles, num_palettes=8, colors_per_palette=16, trans_color=0,
                      initial_labels=None):
    """Fit opaque colors to (tiles, pixels, RGB) floats in 0..31 units.

    Split the group with the largest total error, then reconsider the whole
    frame against the rounded palettes. K-means callers supply a fixed initial
    partition instead. Index zero stays reserved, even for opaque black pixels.
    """
    colors, keys = _color_bins(tiles)
    norms = _pixel_norms(colors)
    n = len(tiles)
    size = colors_per_palette - 1
    palettes = np.zeros((num_palettes, size, 3), dtype=np.float32)
    errors = np.full((num_palettes, n), np.inf, dtype=np.float32)
    previous = [None] * num_palettes
    if initial_labels is None:
        labels = np.zeros(n, dtype=int)
        # Contrasting line art and flat fills can have identical mean colors.
        features = np.hstack([tiles.mean(axis=1), tiles.std(axis=1)])
        features *= np.tile(np.sqrt(RGB_WEIGHTS), 2)
        group_counts = range(1, num_palettes + 1)
    else:
        labels = initial_labels
        group_counts = [num_palettes]

    for groups in group_counts:
        if groups > 1 and initial_labels is None:
            costs = np.bincount(labels, weights=errors[:groups-1].min(axis=0),
                                minlength=groups-1)
            # Ignore singleton and constant groups that cannot be split.
            for worst in np.argsort(-costs):
                selected = labels == worst
                points = features[selected]
                if len(points) < 2:
                    continue
                axis = points.var(axis=0).argmax()
                threshold = points[:, axis].mean()
                split = selected & (features[:, axis] > threshold)
                if split.any() and split.sum() < len(points):
                    labels[split] = groups - 1
                    previous[worst] = None
                    break
            else:
                break

        for _ in range(10 if groups == num_palettes else 3):
            for p in range(groups):
                counts = np.bincount(keys[labels == p].ravel(), minlength=len(colors))
                if not counts.any() or np.array_equal(counts, previous[p]):
                    continue
                used = counts > 0
                candidate = _fit_colors(colors[used], counts[used], size)
                cost = color_distances(colors, candidate, norms).min(axis=1)[keys].sum(axis=1)
                # Re-seeding must never make the current assignment worse.
                mask = labels == p
                if previous[p] is None or cost[mask].sum() < errors[p, mask].sum():
                    palettes[p] = candidate
                    errors[p] = cost
                previous[p] = counts

            updated = errors[:groups].argmin(axis=0)
            if initial_labels is not None or np.array_equal(labels, updated):
                break
            labels = updated

    words = _components_to_bgr555(*palettes.transpose(2, 0, 1))
    return [[trans_color] + row.tolist() for row in words]


def palette_colors(palettes):
    """Unpack only opaque colors into floating-point 0..31 RGB."""
    words = np.asarray(palettes, dtype=np.uint16)[:, 1:]
    return np.stack(_bgr555_to_components(words), axis=-1)


def map_tiles(tiles, palettes):
    """Choose a real palette for every tile and retain its nearest pixel indices."""
    flat = tiles.reshape(-1, 3)
    norms = _pixel_norms(flat)
    best = np.full(len(tiles), np.inf)
    labels = np.zeros(len(tiles), dtype=np.uint8)
    indices = np.zeros(tiles.shape[:2], dtype=np.uint8)
    for p, centers in enumerate(palette_colors(palettes)):
        distances = color_distances(flat, centers, norms)
        nearest = distances.argmin(axis=1)
        error = distances[np.arange(len(flat)), nearest].reshape(tiles.shape[:2]).sum(axis=1)
        better = error < best
        best[better] = error[better]
        labels[better] = p
        indices[better] = nearest.reshape(tiles.shape[:2])[better] + 1
    return indices, labels
