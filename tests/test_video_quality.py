"""Video quality regressions using synthetic pixels."""

import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from converter import tile_convert as video
import numpy as np
from PIL import Image
from converter.preview import reconstruct_image


class VideoQualityTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.frame = Path(temp.name) / 'frame.png'

    def encode(self, source, **options):
        Image.fromarray(source).save(self.frame)
        success, message = video.convert_frame(self.frame, **options)
        self.assertTrue(success, message)
        tiles, tilemap, palette = [self.frame.with_suffix(ext).read_bytes()
                                   for ext in ('.tiles', '.tilemap', '.palette')]
        self.assertLessEqual(len(tiles), 32 * options.get('max_tiles', 512))
        self.assertEqual(len(tilemap), 1280)
        h, w = source.shape[:2]
        return reconstruct_image(tiles, tilemap, palette, w, h)

    def test_shared_palette_order_and_opaque_black(self):
        # Two solid tiles share the same pattern and reference different palettes.
        rgb = np.zeros((8, 16, 3), dtype=np.uint8)
        rgb[:, :8, 0] = 255
        rgb[:, 8:, 2] = 255
        rgb[0, ::8] = 0
        red, blue = [0, 31] + [0] * 14, [0, 31 << 10] + [0] * 14
        for palettes in ([red, blue], [blue, red]):
            for method in ('none', 'ordered', 'floyd-steinberg'):
                with self.subTest(first=palettes[0][1], dither=method):
                    decoded = self.encode(rgb, shared_palette=palettes, num_palettes=2,
                                          dither_method=method, max_tiles=1)
                    np.testing.assert_array_equal(decoded, rgb)
                    # Black is index 2, not the transparent index 0.
                    self.assertEqual(self.frame.with_suffix('.tiles').read_bytes()[:2],
                                     bytes([0x7f, 0x80]))

    def test_dithering_uses_fractional_source_shades(self):
        # 4/255 is almost halfway between black and SNES red level 1.
        # Rounding to 5 bits before dithering turns the entire tile black.
        rgb = np.zeros((8, 8, 3), dtype=np.uint8)
        rgb[:, :, 0] = 4
        palette = [[0, 0, 1] + [0] * 13]
        for method in ('ordered', 'floyd-steinberg'):
            with self.subTest(method=method):
                decoded = self.encode(rgb, shared_palette=palette, num_palettes=1,
                                      dither_method=method)
                self.assertAlmostEqual(float(decoded[:, :, 0].mean()), 4.0, delta=0.5)
                self.assertEqual(decoded[:, :, 1:].max(), 0)

    def test_shared_palette_preserves_static_background(self):
        # A moving solid patch changes the order in which the colors appear.
        files = []
        for column in (0, 8, 16):
            rgb = np.zeros((16, 32, 3), dtype=np.uint8)
            rgb[:, :, 2] = 255
            rgb[:8, column:column+8] = [255, 0, 0]
            path = self.frame.parent / f'{column:03d}.gfx_video.png'
            Image.fromarray(rgb).save(path)
            files.append(path)
        for method in ('tileaware', 'kmeans'):
            palette = video.compute_shared_palette(files, 2, False, method)
            for path in files:
                with Image.open(path) as image:
                    source = np.asarray(image)
                decoded = self.encode(source, shared_palette=palette, num_palettes=2)
                np.testing.assert_array_equal(decoded, source)

    def test_mirror_flags_and_palette_ids(self):
        tile = np.ones((8, 8), dtype=np.uint8)
        tile[1, 2] = 2
        pixels = np.hstack([tile, tile[:, ::-1], tile[::-1], tile[::-1, ::-1]])
        tiles, tilemap = video.encode_tiles_4bpp(pixels, np.arange(4), 32, 8)
        self.assertEqual(len(tiles), 32)
        np.testing.assert_array_equal(np.frombuffer(tilemap, '<u2'), [0, 0x4400, 0x8800, 0xcc00])
        palettes = np.zeros((4, 16), dtype='<u2')
        palettes[:, 2] = [31, 31 << 5, 31 << 10, 0x7fff]
        decoded = reconstruct_image(tiles, tilemap, palettes.tobytes(), 32, 8)
        expected = np.zeros_like(decoded)
        expected[1, 2, 0] = expected[1, 13, 1] = expected[6, 18, 2] = 255
        expected[6, 29] = 255
        np.testing.assert_array_equal(decoded, expected)

    def test_reduction_accounts_for_every_palette_using_a_pattern(self):
        # Indices 1 and 2 look alike under palette 0, but are opposites under 1.
        # Keeping the pattern shared by both palettes avoids a white flash.
        indices = np.repeat([[1, 2, 2]], 8, axis=1).repeat(8, axis=0).astype(np.uint8)
        tiles, tilemap = video.encode_tiles_4bpp(indices, [0, 0, 1], 24, 8)
        palettes = np.zeros((2, 16), dtype='<u2')
        palettes[0, 2] = 1
        palettes[1, 1] = 0x7fff
        tile_path, map_path, pal_path = [self.frame.with_suffix(ext)
                                         for ext in ('.tiles', '.tilemap', '.palette')]
        tile_path.write_bytes(tiles)
        map_path.write_bytes(tilemap)
        pal_path.write_bytes(palettes.tobytes())
        video.reduce_tiles(tile_path, map_path, pal_path, max_tiles=1)
        decoded = reconstruct_image(tile_path.read_bytes(), map_path.read_bytes(),
                                    pal_path.read_bytes(), 24, 8)
        self.assertEqual(len(tile_path.read_bytes()), 32)
        self.assertEqual(decoded[:, 16:].max(), 0)
        self.assertLess(decoded[:, :8].max(), 9)

    def test_reduction_scores_original_pixels_before_quantization(self):
        # Two near-gray tiles round to white, one tile is pure black.
        # A majority vote would keep white, but black is closer to the source.
        rgb = np.zeros((8, 24, 3), dtype=np.uint8)
        rgb[:, 8:] = 130
        decoded = self.encode(rgb, shared_palette=[[0, 0, 0x7fff] + [0] * 13],
                              num_palettes=1, max_tiles=1)
        self.assertEqual(decoded.max(), 0)

    def test_reduction_finds_flipped_alternate_and_preserves_priority(self):
        tile = np.ones((8, 8), dtype=np.uint8)
        tile[1, 2] = 2
        pixels = np.hstack([tile, tile[::-1], tile[:, ::-1]])
        pixels[0, -1] = 2
        tiles, tilemap = video.encode_tiles_4bpp(pixels, [0, 0, 7], 24, 8)
        entries = np.frombuffer(tilemap, '<u2').copy()
        entries[-1] |= 0x2000
        palette = np.zeros((8, 16), dtype='<u2')
        palette[:, 2] = 0x7fff
        tiles, tilemap = video.reduce_tiles_bytes(
            tiles, entries.tobytes(), palette.tobytes(), max_tiles=1)
        self.assertEqual(len(tiles), 32)
        np.testing.assert_array_equal(np.frombuffer(tilemap, '<u2'), [0, 0x8000, 0x7c00])

    def test_full_frame_fits_hardware_budget(self):
        noise = np.random.RandomState(4).randint(0, 256, (160, 256), dtype=np.uint8)
        Image.fromarray(noise).save(self.frame)
        tiles, tilemap, palette = video.convert_frame_to_bytes(self.frame)
        self.assertEqual(len(tiles), 512 * 32)
        self.assertEqual(len(palette), 8 * 16 * 2)
        entries = np.frombuffer(tilemap, '<u2')
        self.assertEqual(len(entries), 32 * 20)
        np.testing.assert_array_equal(np.unique(entries & 0x3ff), np.arange(512))
        np.testing.assert_array_equal(np.frombuffer(palette, '<u2')[::16], 0)
        decoded = reconstruct_image(tiles, tilemap, palette)
        np.testing.assert_array_equal(decoded[:, :, 0], decoded[:, :, 1])
        np.testing.assert_array_equal(decoded[:, :, 0], decoded[:, :, 2])

    def test_byte_conversion_is_concurrent_and_leaves_sidecars_alone(self):
        rgb = np.random.RandomState(1).randint(0, 256, (24, 32, 3), dtype=np.uint8)
        options = dict(num_palettes=2, max_tiles=6, palette_method='kmeans', grayscale=True)
        self.encode(rgb, **options)
        sidecars = [self.frame.with_suffix(ext) for ext in ('.tiles', '.tilemap', '.palette')]
        expected = tuple(path.read_bytes() for path in sidecars)
        for path in sidecars:
            path.write_bytes(b'untouched')
        with ThreadPoolExecutor(max_workers=2) as pool:
            workers = [pool.submit(video.convert_frame_to_bytes, self.frame, **options)
                       for _ in range(3)]
            for worker in workers:
                self.assertEqual(worker.result(), expected)
        for path in sidecars:
            self.assertEqual(path.read_bytes(), b'untouched')

    def test_external_engine_uses_private_work_directory(self):
        Image.new('RGB', (8, 8), 'red').save(self.frame)

        def external(png, pal, tiles, tilemap, num_palettes, max_tiles):
            self.assertEqual((num_palettes, max_tiles), (8, 512))
            self.assertNotEqual(Path(tiles).parent, self.frame.parent)
            with Image.open(png) as image:
                self.assertEqual(len(set(image.getpixel((0, 0)))), 1)
            Path(tiles).write_bytes(bytes(32))
            Path(tilemap).write_bytes(bytes(1280))
            Path(pal).write_bytes(bytes(256))

        with patch('converter.superfamiconv.convert_frame_sfc', side_effect=external):
            data = video.convert_frame_to_bytes(
                self.frame, engine='superfamiconv', grayscale=True)
        self.assertEqual(tuple(map(len, data)), (32, 1280, 256))
        self.assertEqual(list(self.frame.parent.iterdir()), [self.frame])

    def test_invalid_options_fail_before_writing_sidecars(self):
        Image.new('RGB', (8, 8), 'red').save(self.frame)
        for options in (dict(num_palettes=9), dict(max_tiles=513), dict(max_tiles=0),
                        dict(palette_method='bad'), dict(dither_method='bad'),
                        dict(shared_palette=[[0] * 16])):
            with self.subTest(options=options):
                success, message = video.convert_frame(self.frame, **options)
                self.assertFalse(success)
                self.assertTrue(message)
                self.assertEqual(list(self.frame.parent.iterdir()), [self.frame])

    def test_gradient_quality(self):
        # Smooth shading crossing tile boundaries plus high-contrast outlines.
        y, x = np.indices((160, 256))
        source = np.stack([x, y * 255 // 159, (x + y * 2) // 3], axis=-1).astype(np.uint8)
        source[abs((x - 128) ** 2 + (y - 80) ** 2 - 52 ** 2) < 150] = 0
        decoded = self.encode(source)
        error = np.sqrt(np.mean((source - decoded) ** 2))
        # The previous 2-palette, 384-pattern defaults measured 20.22.
        self.assertLess(error, 7.5)


if __name__ == '__main__':
    unittest.main()
