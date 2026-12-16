"""Verify the MSU reader contract, timeline, and matched files delivered to a user."""

import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'converter'))
import msu_package as msu
import pipeline
from segments import SegmentList

BLANK = bytes(32), bytes(1280), bytes(32)


def uint32(data, pos):
    return struct.unpack_from('<I', data, pos)[0]


class PackagingTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.dest = Path(directory.name) / 'Example.msu'

    def test_matching_prebuilt_header_and_checksum(self):
        data = pipeline.ROM.read_bytes()
        self.assertEqual(data, (pipeline.ROM.parents[1] / 'rom' / 'distribution' / pipeline.ROM.name).read_bytes())
        self.assertEqual(data[0xffc0:0xffd5], msu.MSU_TITLE.encode('ascii'))
        self.assertEqual(data[0xffd5], 0x31)
        self.assertEqual(data[0xffd9], 1)
        complement, checksum = struct.unpack_from('<HH', data, 0xffdc)
        self.assertEqual(complement ^ checksum, 0xffff)
        self.assertEqual(checksum, sum(data) & 0xffff)

    def test_count_and_length_fields(self):
        maximum = bytes(512 * 32), struct.pack('<H', 511 | 7 << 10 | 0xc000) * 640, bytes(256)
        msu.package_single_chapter(self.dest, iter((maximum, BLANK)), frame_count=2)
        data = self.dest.read_bytes()
        self.assertEqual(data[:32], b'S-MSU1SNES VIDEO PLAYER    \x05\x18\x01\0\0')
        self.assertEqual(struct.unpack_from('<5I', data, 32),
                         (40, 255, 2 << 8, 52, 52 + 6 + 1280 + 16384 + 256))
        self.assertEqual(struct.unpack_from('<HI', data, 52), (0, 640 | 512 << 11 | 128 << 22))
        self.assertEqual(len(data), uint32(data, 48) + 6 + sum(map(len, BLANK)))

    def test_unsorted_and_missing_chapters(self):
        chapters = [msu.MsuChapter(a) for a in (2, 0)]
        for chapter in chapters:
            chapter.add_frame(*BLANK)
        msu.package_msu(self.dest, chapters)
        data = self.dest.read_bytes()
        for i, id_byte in enumerate((0, 255, 2)):
            self.assertEqual(data[uint32(data, 32 + 4 * i)], id_byte)
        with self.assertRaisesRegex(ValueError, 'duplicate'):
            msu.package_msu(self.dest, chapters * 2)

    def test_reject_bad_lengths_indices_and_counts(self):
        tiles, tilemap, palette = BLANK
        for frame in ((tiles, tilemap[2:], palette), (tiles * 513, tilemap, palette),
                      (tiles, tilemap, palette * 9), (tiles, b'\x01\0' * 640, palette),
                      (tiles, b'\0\x04' * 640, palette)):
            with self.assertRaises(ValueError):
                msu.package_single_chapter(self.dest, [frame])
        for count in (0, 2, 0x1000000):
            with self.assertRaises(ValueError):
                msu.package_single_chapter(self.dest, [BLANK], frame_count=count)
        with patch.object(msu, 'MAX_FILE_SIZE', 100):
            with self.assertRaisesRegex(ValueError, '4 GiB'):
                msu.package_single_chapter(self.dest, [BLANK])

    def test_rollback_on_locked_output(self):
        targets = [self.dest.with_suffix(s) for s in ('.msu', '.zip')]
        stage = self.dest.parent / 'stage'
        stage.mkdir()
        for target in targets:
            target.write_bytes(b'old')
            (stage / target.name).write_bytes(b'new')
        replace = os.replace

        def locked(src, dst):
            if src == targets[1]:
                raise PermissionError()
            replace(src, dst)
        with patch.object(os, 'replace', side_effect=locked), self.assertRaises(PermissionError):
            pipeline.ConversionPipeline._publish(stage, targets)
        self.assertEqual([p.read_bytes() for p in targets], [b'old'] * 2)

    def test_shared_sampling_and_trimmed_time(self):
        selected = pipeline.shared_palette_sample_indices(101)
        self.assertEqual((len(selected), selected[0], selected[-1]), (20, 0, 100))
        self.assertEqual(pipeline.shared_palette_sample_indices(1), [0])
        segments = SegmentList.create_default(30)
        segments.split_at(15.005)
        job = pipeline.ConversionPipeline('test', self.dest, segments=segments, start_time=5)
        self.assertIs(job._settings(239), segments.segments[0])
        self.assertIs(job._settings(240), segments.segments[1])


@unittest.skipUnless(shutil.which('ffmpeg'), 'requires FFmpeg')
class PipelineTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.folder = Path(directory.name) / '50% [test]'
        self.folder.mkdir()
        self.source = self.folder / 'example.mkv'
        self.dest = self.folder / 'Test reel.msu'
        self.pcm = self.folder / 'Test reel-0.pcm'
        subprocess.run([
            'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=blue:s=256x160:r=24:d=1',
            '-f', 'lavfi', '-i', 'aevalsrc=if(lt(t\\,0.5)\\,0.25\\,-0.25):s=44100:d=1',
            '-c:v', 'ffv1', '-c:a', 'pcm_s16le', str(self.source)], check=True)

    def test_named_trim_reuses_holds_without_dropping_frames(self):
        job = pipeline.ConversionPipeline(self.source, self.dest, start_time=0.6, duration=0.25)
        converted = []
        job.progress.on_frame_converted = lambda n, *args: converted.append(n)
        with patch.object(pipeline.tile_convert, 'convert_frame_to_bytes',
                          wraps=pipeline.tile_convert.convert_frame_to_bytes) as convert:
            self.assertTrue(job.run(), job.progress.error)
            self.assertEqual(convert.call_count, 1)
        self.assertEqual(converted, list(range(1, 7)))
        self.assertEqual(uint32(self.dest.read_bytes(), 40) >> 8, 6)
        audio = self.pcm.read_bytes()
        self.assertEqual(len(audio), 8 + round(6 * 44100 * 1001 / 24000) * 4)
        self.assertLess(struct.unpack_from('<h', audio, 8)[0], 0)
        with zipfile.ZipFile(self.dest.with_suffix('.zip')) as zf:
            paths = [self.dest, self.pcm, self.dest.with_suffix('.sfc')]
            self.assertEqual(set(zf.namelist()), {p.name for p in paths} | {'FILE_ID.DIZ'})
            for path in paths:
                self.assertEqual(zf.read(path.name), path.read_bytes())
            self.assertEqual(zf.read(paths[-1].name), pipeline.ROM.read_bytes())

    def test_silent_track_and_segment_boundaries(self):
        silent = self.folder / 'silent.mkv'
        subprocess.run(['ffmpeg', '-v', 'error', '-i', str(self.source), '-an',
                        '-c:v', 'copy', str(silent)], check=True)
        self.pcm.write_bytes(b'stale')
        segments = SegmentList.create_default(1, shared_palette=True)
        segments.split_at(0.5)
        segments.segments[1].num_palettes = 2
        job = pipeline.ConversionPipeline(silent, self.dest, segments=segments)
        palettes = []
        job.progress.on_frame_converted = lambda i, n, t, m, p, path: palettes.append(len(p))
        self.assertTrue(job.run(), job.progress.error)
        self.assertEqual(palettes, [256] * 12 + [64] * 12)
        self.assertEqual(self.pcm.read_bytes(), b'MSU1' + bytes(4 + round(44100 * 1.001) * 4))

    def test_failed_or_cancelled_conversion_preserves_previous_files(self):
        self.dest.write_bytes(b'previous')
        job = pipeline.ConversionPipeline(self.source, self.dest)
        with patch.object(pipeline.tile_convert, 'convert_frame_to_bytes', side_effect=ValueError('bad frame')):
            with self.assertLogs('pipeline', level='ERROR'):
                self.assertFalse(job.run())
        self.assertIn('Frame 1 failed', job.progress.error)
        job = pipeline.ConversionPipeline(self.source, self.dest)
        job.progress.on_frame_converted = lambda *args: job.progress.cancel()
        self.assertFalse(job.run())
        self.assertEqual(self.dest.read_bytes(), b'previous')
        self.assertEqual(set(self.folder.iterdir()), {self.dest, self.source})

    def test_unrelated_rom_is_preserved(self):
        rom = self.dest.with_suffix('.sfc')
        rom.write_bytes(b'other')
        job = pipeline.ConversionPipeline(self.source, self.dest)
        with self.assertLogs('pipeline', level='ERROR'):
            self.assertFalse(job.run())
        self.assertIn('overwriting', job.progress.error)
        self.assertEqual(rom.read_bytes(), b'other')


if __name__ == '__main__':
    unittest.main()
