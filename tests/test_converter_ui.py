"""Exercise CLI, GUI settings and previews without a display server."""

import contextlib
import io
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'converter'))

import videoplayer_converter as cli
from segments import SegmentList
from frame_extract import TARGET_FPS_FLOAT

try:
    import tkinter as tk
except ImportError:
    tk = None
else:
    import gui


class ConverterSettings(unittest.TestCase):
    def run_cli(self, *args, status=0):
        with patch.object(sys, 'argv', ['converter', '--cli', '-i', __file__,
                                        '-o', 'out.msu', *args]), \
                patch('pipeline.run_pipeline', return_value=True) as run, \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()), \
                self.assertRaises(SystemExit) as exit_code:
            cli.main()
        self.assertEqual(exit_code.exception.code, status)
        if status:
            run.assert_not_called()
        else:
            return run.call_args.kwargs

    def test_cli_and_segment_defaults_match(self):
        options = self.run_cli()
        seg = SegmentList.create_default(3).segments[0]
        for key, value in dict(num_palettes=8, max_tiles=512, dither_method='none',
                               palette_method='tileaware', grayscale=False,
                               shared_palette=False).items():
            self.assertEqual(options[key], value)
            self.assertEqual(getattr(seg, key), value)
        self.assertEqual(options['fps'], 24)
        self.assertEqual(options['title'], 'SNES VIDEO PLAYER    ')

    def test_cli_passes_flags_without_probing(self):
        with patch('frame_extract.get_video_info') as probe:
            options = self.run_cli('--palette-method', 'kmeans', '--num-palettes', '4',
                                   '--max-tiles', '448', '--dither', 'ordered',
                                   '--grayscale', '--shared-palette', '--deinterlace',
                                   '--scale-mode', 'fit', '--aspect-ratio', '4:3')
        probe.assert_not_called()
        self.assertEqual(options['max_tiles'], 448)
        self.assertEqual(options['num_palettes'], 4)
        self.assertEqual(options['palette_method'], 'kmeans')
        self.assertEqual(options['dither_method'], 'ordered')
        self.assertTrue(options['shared_palette'] and options['grayscale'])
        self.assertTrue(options['deinterlace'])
        self.assertEqual(options['scale_mode'], 'fit')
        self.assertEqual(options['aspect_ratio'], '4:3')

    def test_cli_rejects_unplayable_settings(self):
        for key, value in [('--fps', '30'), ('--title', 'custom'), ('--num-palettes', '9'),
                           ('--max-tiles', '513'), ('--max-tiles', '0'), ('--workers', '0'),
                           ('--start', 'NaN'), ('--duration', '-1')]:
            with self.subTest(key=key):
                self.run_cli(key, value, status=2)

    def test_segment_json_and_split(self):
        segments = SegmentList.create_default(3, shared_palette=True, grayscale=True)
        self.assertEqual(segments.split_at(1.5), 1)
        segments.segments[0].palette_method = 'kmeans'
        self.assertEqual(segments.segments[1].palette_method, 'tileaware')
        with tempfile.TemporaryDirectory() as tmp:
            filename = Path(tmp) / 'segments.json'
            filename.write_text(segments.to_json(), encoding='utf-8')
            loaded = self.run_cli('--segments-file', str(filename))['segments']
        self.assertEqual(segments.segments, loaded.segments)
        self.assertTrue(loaded.segments[1].grayscale and loaded.segments[1].shared_palette)

    def test_old_segment_defaults_and_invalid_files(self):
        legacy = dict(start_time=0, end_time=10, num_palettes=2, max_tiles=384,
                      dither_method='floyd-steinberg', engine='builtin')
        seg = SegmentList.from_json(json.dumps([legacy])).segments[0]
        self.assertEqual(seg.palette_method, 'kmeans')
        self.assertFalse(seg.grayscale or seg.shared_palette)
        for invalid in [[], [dict(legacy, max_tiles=513)], [dict(legacy, num_palettes=9)],
                        [dict(legacy, shared_palette='false')], [legacy, legacy]]:
            with self.assertRaises(ValueError):
                SegmentList.from_json(json.dumps(invalid))


@unittest.skipIf(tk is None, "Tkinter is required to import the GUI")
class PreviewSettings(unittest.TestCase):
    def test_suggested_names_follow_source_and_respect_user_choice(self):
        app = gui.ConverterGUI.__new__(gui.ConverterGUI)
        root = tk.Tcl()
        for name in ('input', 'output', 'start', 'duration'):
            setattr(app, name + '_var', tk.StringVar(master=root))
        app._suggested_output = ''
        app._video_path = None
        app._stop_clip = app._log = app._setup_scrubber = Mock()
        info = dict(width=256, height=160, fps=24, duration_s=1, num_frames=24)
        with tempfile.TemporaryDirectory() as folder, patch.object(gui, 'get_video_info', return_value=info):
            for name in ('Film 1', 'Film 2', 'Film 3'):
                path = Path(folder) / (name + '.mp4')
                path.touch()
                if name == 'Film 3':
                    app.output_var.set('custom.msu')
                app._select_input(str(path))
                expected = 'custom.msu' if name == 'Film 3' else str(path.with_suffix('.msu'))
                self.assertEqual(app.output_var.get(), expected)

    def test_json_controls_and_conversion_snapshot(self):
        app = gui.ConverterGUI.__new__(gui.ConverterGUI)
        root = tk.Tcl()
        app._video_duration = 10
        app._video_path = __file__
        app._segment_list = SegmentList.create_default(10)
        app._selected_segment_idx = 0
        app._updating_controls = False
        app._queue_preview = app._redraw_seg_canvas = app._update_seg_info = Mock()
        app.convert_btn = app.cancel_btn = app._stop_clip = Mock()
        for name, value in dict(input=__file__, output='out.msu', dither='None',
                                engine='Built-in', palette_method='K-means',
                                max_tiles='500', palettes='6', scale_mode='Fit',
                                aspect_ratio='4:3', start='0', duration='').items():
            setattr(app, name + '_var', tk.StringVar(root, value))
        app.scrub_var = tk.DoubleVar(root, 2.5)
        app.workers_var = tk.IntVar(root, 1)
        for name in ('grayscale', 'shared_palette', 'deinterlace'):
            setattr(app, name + '_var', tk.BooleanVar(root, True))
        app._on_quality_changed()
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'settings.json')
            with patch.object(gui.filedialog, 'asksaveasfilename', return_value=path):
                app._save_segments()
            app._segment_list = SegmentList.create_default(10)
            app._load_segment_to_controls()
            with patch.object(gui.filedialog, 'askopenfilename', return_value=path):
                app._load_segments()
        with patch.object(gui, 'ConversionPipeline') as pipeline, patch('threading.Thread'):
            app._start_conversion()
        options = pipeline.call_args.kwargs
        self.assertTrue(options['shared_palette'] and options['grayscale'])
        self.assertTrue(options['deinterlace'])
        self.assertEqual(options['num_palettes'], 6)
        self.assertEqual(options['max_tiles'], 500)
        self.assertEqual(options['palette_method'], 'kmeans')
        self.assertEqual(options['scale_mode'], 'fit')
        self.assertEqual(options['aspect_ratio'], '4:3')
        app._segment_list.segments[0].max_tiles = 10
        self.assertEqual(options['segments'].segments[0].max_tiles, 500)

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg required")
    def test_preview_frames_match_trimmed_conversion(self):
        import pipeline

        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'source.mkv'
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                            'testsrc2=size=192x144:duration=0.32:rate=30000/1001',
                            '-c:v', 'ffv1', str(src)], check=True)
            segments = SegmentList.create_default(.32, shared_palette=True, grayscale=True,
                                                  num_palettes=4)
            segments.split_at(.165)
            segments.segments[1].grayscale = False
            segments.segments[1].palette_method = 'kmeans'
            options = dict(scale_mode='fit', aspect_ratio='16:9', deinterlace=True)
            full = []

            def collect(idx, total, tiles, tilemap, palette, path):
                with Image.open(path) as image:
                    snes = gui.reconstruct_to_pil(tiles, tilemap, palette)
                    full.append((image.tobytes(), snes.tobytes()))

            self.assertTrue(pipeline.run_pipeline(
                str(src), str(src.with_suffix('.msu')), workers=2, segments=segments,
                start_time=.04, duration=.21, frame_callback=collect, **options))
            self.assertEqual(len(full), 5)
            for clip in (False, True):
                frames = gui._render_preview(str(src), .04, segments, options, .04, .25,
                                             clip, 2, threading.Event(), Mock())
                pixels = [(image.tobytes(), snes.tobytes()) for image, snes in frames]
                self.assertEqual(pixels, full if clip else full[:1])

    def test_still_and_clip_include_segment_palettes_and_extraction_options(self):
        segments = SegmentList.create_default(2, shared_palette=True, grayscale=True,
                                              palette_method='kmeans', num_palettes=3)
        # Frame 1 is before this split at 24 Hz but after it at 24000/1001.
        segments.split_at(1.04169)
        segments.segments[1].shared_palette = False
        segments.segments[1].grayscale = False
        segments.segments[1].palette_method = 'tileaware'
        options = dict(scale_mode='fit', aspect_ratio='4:3', deinterlace=True)

        def extract_one(video, path, seek_time, **kwargs):
            self.assertEqual(kwargs, options)
            Image.new('RGB', (256, 160), 'red').save(path)
            return True

        def extract_clip(video, tmp, start_time, duration, **kwargs):
            self.assertEqual(kwargs, options)
            for i in range(2):
                extract_one(video, Path(tmp) / f'frame_{i:06d}.png', start_time, **kwargs)

        palette = object()
        with patch.object(gui, 'extract_single_frame', side_effect=extract_one) as single, \
                patch.object(gui, 'extract_frames', side_effect=extract_clip), \
                patch.object(gui, 'compute_shared_palette', return_value=palette) as fit, \
                patch.object(gui, 'convert_frame_to_bytes', return_value=()) as encode, \
                patch.object(gui, 'reconstruct_to_pil'):
            for clip in (False, True):
                gui._render_preview('movie', 1.0, segments, options, 1.0 - 1 / TARGET_FPS_FLOAT,
                                    2.0, clip, 1, threading.Event(), Mock())
        self.assertEqual(fit.call_count, 2)
        self.assertEqual(fit.call_args.args[1:], (3, True, 'kmeans'))
        self.assertAlmostEqual(single.call_args_list[-2].kwargs['seek_time'],
                               1.0 - 1 / TARGET_FPS_FLOAT)
        self.assertAlmostEqual(single.call_args.kwargs['seek_time'], 1.0)
        still, first, second = [call.kwargs for call in encode.call_args_list]
        self.assertEqual(still, first)
        self.assertIs(first['shared_palette'], palette)
        self.assertTrue(first['grayscale'])
        self.assertEqual(first['palette_method'], 'kmeans')
        self.assertIsNone(second['shared_palette'])
        self.assertFalse(second['grayscale'])
        self.assertEqual(second['palette_method'], 'tileaware')


if __name__ == '__main__':
    unittest.main()
