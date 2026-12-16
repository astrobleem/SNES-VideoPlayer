"""Exercise real FFmpeg seeking, sample alignment and RGB conversion."""

import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from converter import audio_extract as audio, frame_extract as video


@unittest.skipUnless(shutil.which('ffmpeg'), 'FFmpeg required for extraction tests')
class AVExtractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures = tempfile.TemporaryDirectory()
        cls.addClassCleanup(fixtures.cleanup)
        cls.clip = Path(fixtures.name) / 'offset.mkv'
        cls.silent = Path(fixtures.name) / 'anamorphic.mkv'
        # No audio until 0.5 s, positive samples until 1 s, negative until 2.5 s.
        subprocess.run([
            'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc2=s=96x64:r=24:d=4',
            '-itsoffset', '0.5', '-f', 'lavfi', '-i',
            r'aevalsrc=0.25-0.5*gte(t\,0.5)+0.1*sin(2*PI*440*t):s=44100:d=2',
            '-c:v', 'ffv1', '-c:a', 'pcm_s16le', cls.clip,
        ], check=True)
        subprocess.run([
            'ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
            'color=white:s=100x100:r=24:d=0.25,setsar=2/1', '-c:v', 'ffv1', cls.silent,
        ], check=True)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.pcm = self.folder / 'audio.pcm'
        self.png = self.folder / 'preview.png'

    def test_trim_preserves_delayed_audio_and_clips_to_video(self):
        count = video.extract_frames(self.clip, self.folder, start_time=0.25, duration=1)
        self.assertEqual(count, 24)
        target = round(count * 44100 * 1001 / 24000)
        audio.extract_audio_from_video(self.clip, self.pcm, start_time=0.25,
                                       duration=1, target_samples=target)
        self.assertEqual(audio.get_audio_duration_samples(self.pcm), target)
        raw = self.pcm.read_bytes()
        self.assertEqual(raw[:8], b'MSU1\x00\x00\x00\x00')
        signal = np.frombuffer(raw[8:], '<i2').reshape(-1, 2)
        self.assertTrue(np.all(signal[:11025] == 0))
        self.assertTrue(np.all(signal[11025:33075] > 0))
        self.assertTrue(np.all(signal[33075:44100] < 0))
        # The next 44 samples belong to the next cut, so pad with silence.
        self.assertTrue(np.all(signal[44100:] == 0))

    def test_audio_cut_after_seek_and_short_track_padding(self):
        audio.extract_audio_from_video(self.clip, self.pcm)
        tail = self.pcm.read_bytes()[8 + round(2.25 * 44100) * 4:]
        audio.extract_audio_from_video(self.clip, self.pcm, start_time=2.25,
                                       target_samples=44100)
        self.assertEqual(self.pcm.read_bytes()[8:], tail.ljust(44100 * 4, b'\x00'))
        audio.extract_audio_from_video(self.clip, self.pcm, start_time=0.75,
                                       target_samples=1234)
        self.assertEqual(audio.get_audio_duration_samples(self.pcm), 1234)

    def test_preview_equals_actual_frame_after_seek(self):
        options = dict(scale_mode='crop', aspect_ratio='4/3', deinterlace=True)
        start = 2.375
        folder = self.folder / '100% [preview]'
        count = video.extract_frames(self.clip, folder, start_time=start,
                                     duration=0.5, **options)
        self.assertEqual(count, 12)
        self.assertTrue(video.extract_single_frame(self.clip, self.png,
                                                   seek_time=start, **options))
        self.assertEqual(self.png.read_bytes(), (folder / 'frame_000001.png').read_bytes())
        self.assertFalse(video.extract_single_frame(self.clip, self.png, seek_time=5))

    def test_anamorphic_fit_and_override_preserve_highlights(self):
        for ratio, bounds in ((None, (0, 16, 256, 144)), ('9:16', (83, 0, 173, 160))):
            with self.subTest(ratio=ratio):
                video.extract_single_frame(self.silent, self.png, scale_mode='fit',
                                           aspect_ratio=ratio)
                with Image.open(self.png) as image:
                    self.assertEqual(image.size, (256, 160))
                    self.assertEqual(image.mode, 'RGB')
                    self.assertEqual(image.getbbox(), bounds)
                    self.assertGreaterEqual(min(image.getpixel((128, 80))), 254)

    @unittest.skipUnless(shutil.which('ffprobe'), 'FFprobe required for metadata tests')
    def test_preview_timeline_ends_with_video_even_if_audio_is_longer(self):
        movie = self.folder / 'audio-tail.mkv'
        subprocess.run([
            'ffmpeg', '-v', 'error', '-i', self.silent, '-i', self.clip,
            '-map', '0:v:0', '-map', '1:a:0', '-c', 'copy', movie,
        ], check=True)
        info = video.get_video_info(movie)
        self.assertAlmostEqual(info['duration_s'], 0.25, places=2)
        self.assertEqual(info['num_frames'], video.extract_frames(movie, self.folder))

    def test_video_only_is_distinct_from_decode_error(self):
        self.pcm.write_bytes(b'previous PCM')
        with self.assertRaises(audio.NoAudioStreamError):
            audio.extract_audio_from_video(self.silent, self.pcm)
        with self.assertRaises(RuntimeError) as caught:
            audio.extract_audio_from_video(self.pcm, self.pcm)
        self.assertNotIsInstance(caught.exception, audio.NoAudioStreamError)
        self.assertEqual(self.pcm.read_bytes(), b'previous PCM')
        self.assertEqual(list(self.folder.iterdir()), [self.pcm])
        with self.assertRaises(RuntimeError):
            video.extract_single_frame(self.pcm, self.png)


if __name__ == '__main__':
    unittest.main()
