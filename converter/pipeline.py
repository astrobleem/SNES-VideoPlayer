#!/usr/bin/env python3
"""Convert a clip and publish its matched ROM, video, audio and ZIP together."""

import hashlib
import logging
import os
import shutil
import tempfile
import time
import zipfile
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor, CancelledError
from contextlib import closing
from pathlib import Path

if __package__:
    from . import audio_extract, frame_extract, msu_package, tile_convert
else:
    import audio_extract, frame_extract, msu_package, tile_convert

logger = logging.getLogger(__name__)
ROM = Path(__file__).resolve().parent.parent / 'prebuilt' / 'SNESVideoPlayer.sfc'
MSU_TITLE = msu_package.MSU_TITLE
MAX_PALETTES = tile_convert.MAX_PALETTES
MAX_TILES = tile_convert.MAX_TILES
DEFAULT_ENGINE = tile_convert.DEFAULT_ENGINE
DEFAULT_DITHER = tile_convert.DEFAULT_DITHER
DEFAULT_PALETTE_METHOD = tile_convert.DEFAULT_PALETTE_METHOD
SCALE_STRETCH = frame_extract.SCALE_STRETCH


def shared_palette_sample_indices(frame_count):
    """Select at most 20 frames spanning both ends of the selected interval."""
    count = min(frame_count, 20)
    return [round(i * (frame_count - 1) / max(1, count - 1)) for i in range(count)]


def shared_palette_for_frames(frames, num_palettes, grayscale, palette_method=DEFAULT_PALETTE_METHOD):
    sample = [frames[i] for i in shared_palette_sample_indices(len(frames))]
    return tile_convert.compute_shared_palette(sample, num_palettes, grayscale, palette_method)


class PipelineProgress:
    """Progress tracker with callbacks for each pipeline phase."""

    def __init__(self):
        self.phase = ""
        self.phase_progress = 0.0  # 0.0 to 1.0
        self.overall_progress = 0.0
        self.message = ""
        self.error = None
        self.cancelled = False

        # Callbacks
        self.on_phase_change = None      # callable(phase_name, message)
        self.on_progress = None          # callable(phase_progress, overall_progress, message)
        self.on_frame_converted = None   # callable(frame_index, total_frames, tile_bytes, map_bytes, pal_bytes, source_path)
        self.on_complete = None          # callable(output_path)
        self.on_error = None             # callable(error_message)

    def set_phase(self, phase, message=""):
        self.phase = phase
        self.message = message
        if self.on_phase_change:
            self.on_phase_change(phase, message)

    def update(self, phase_progress, overall_progress, message=""):
        self.phase_progress = phase_progress
        self.overall_progress = overall_progress
        self.message = message
        if self.on_progress:
            self.on_progress(phase_progress, overall_progress, message)

    def report_error(self, message):
        self.error = message
        if self.on_error:
            self.on_error(message)

    def cancel(self):
        self.cancelled = True


class ConversionPipeline:
    """Frames stay on disk until conversion. Encoded data streams into the MSU."""

    def __init__(self, video_path, output_path, workers=4,
                 ffmpeg=None, title=MSU_TITLE, fps=24,
                 num_palettes=MAX_PALETTES, max_tiles=MAX_TILES,
                 dither_method=DEFAULT_DITHER, engine=DEFAULT_ENGINE,
                 deinterlace=False, start_time=None, duration=None,
                 segments=None, scale_mode=SCALE_STRETCH, aspect_ratio=None,
                 palette_method=DEFAULT_PALETTE_METHOD, grayscale=False, shared_palette=False):
        self.video_path = os.fspath(video_path)
        output = Path(output_path)
        if output.suffix.lower() != '.msu':
            output = Path(str(output) + '.msu')
        self.output_path = str(output)
        self.workers = workers
        self.ffmpeg = ffmpeg or frame_extract.find_ffmpeg()
        self.title = title
        self.fps = fps
        self.num_palettes = num_palettes
        self.max_tiles = max_tiles
        self.dither_method = dither_method
        self.engine = engine
        self.palette_method = palette_method
        self.grayscale = grayscale
        self.shared_palette = shared_palette
        self.deinterlace = deinterlace
        self.start_time = start_time
        self.duration = duration
        self.segments = segments
        self.scale_mode = scale_mode
        self.aspect_ratio = aspect_ratio
        self.progress = PipelineProgress()

    def _check_cancel(self):
        if self.progress.cancelled:
            raise CancelledError()

    def _validate(self, paths):
        if not ROM.is_file():
            raise FileNotFoundError(f"Missing player ROM at {ROM}")
        if self.title.strip().upper() != MSU_TITLE.strip() or self.fps != msu_package.FPS:
            raise ValueError("The supplied ROM requires SNES VIDEO PLAYER and header rate 24")
        if not isinstance(self.workers, int) or self.workers < 1:
            raise ValueError("At least one worker is required")
        for cfg in [self] + (self.segments.segments if self.segments else []):
            if not 1 <= cfg.num_palettes <= MAX_PALETTES or not 1 <= cfg.max_tiles <= MAX_TILES:
                raise ValueError("Expected 1–8 palettes and 1–512 tiles")
            if cfg.palette_method not in ('tileaware', 'kmeans'):
                raise ValueError("Unknown palette method")
            if cfg.dither_method not in ('none', 'ordered', 'floyd-steinberg'):
                raise ValueError("Unknown dithering method")
            if cfg.engine not in ('builtin', 'superfamiconv'):
                raise ValueError("Unknown conversion engine")
        for path in paths:
            if path.resolve() == Path(self.video_path).resolve():
                raise ValueError("An output would overwrite the input video")
            if path.is_dir():
                raise IsADirectoryError(str(path))
            if path.suffix == '.sfc' and path.exists():
                with path.open('rb') as old:
                    old.seek(0xffc0)
                    if old.read(21) != MSU_TITLE.encode('ascii'):
                        raise ValueError(f"Choose another name to avoid overwriting {path.name}")

    @staticmethod
    def _publish(work, targets):
        # A ROM or ZIP may be locked on Windows. Roll back the other files
        # if replacing any member of the set fails.
        replaced = []
        try:
            for target in targets:
                backup = Path(work) / (target.name + '.previous')
                if target.exists():
                    os.replace(target, backup)
                replaced.append((target, backup))
                os.replace(Path(work) / target.name, target)
        except OSError:
            for target, backup in reversed(replaced):
                if backup.exists():
                    os.replace(backup, target)
                elif target.exists():
                    target.unlink()
            raise

    def run(self):
        """Return False on failure or cancellation. Publish only fully built files."""
        started = time.monotonic()
        try:
            self._check_cancel()
            output = Path(self.output_path).absolute()
            targets = [output, output.with_name(output.stem + '-0.pcm'),
                       output.with_suffix('.sfc'), output.with_suffix('.zip')]
            self._validate(targets)
            output.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix='.snes-', dir=output.parent) as work:
                msu, pcm, rom, archive = [Path(work) / p.name for p in targets]
                self.progress.set_phase('extract_frames', 'Extracting video frames...')
                frame_dir = os.path.join(work, 'frames')
                count = frame_extract.extract_frames(
                    self.video_path, frame_dir, ffmpeg=self.ffmpeg,
                    start_time=self.start_time, duration=self.duration, deinterlace=self.deinterlace,
                    scale_mode=self.scale_mode, aspect_ratio=self.aspect_ratio)
                if not count:
                    raise ValueError("No frames extracted from video")
                self.progress.update(1, 0.10, f"Extracted {count} frames")
                self._check_cancel()
                self._extract_audio(pcm, count)
                self._check_cancel()
                frames = frame_extract.get_extracted_frames(frame_dir)
                with closing(self._convert_tiles(frames)) as data:
                    msu_package.package_single_chapter(msu, data, frame_count=count)
                self._check_cancel()
                self.progress.set_phase('package_msu', 'Packaging video, audio and ROM...')
                shutil.copyfile(ROM, rom)
                self._create_zip(archive, (rom, msu, pcm), count)
                self._check_cancel()
                self._publish(work, targets)
            elapsed = time.monotonic() - started
            self.progress.update(1, 1, f"Conversion complete in {elapsed:.1f}s ({count} frames)")
            if self.progress.on_complete:
                self.progress.on_complete(str(targets[-1]))
            return True
        except CancelledError:
            return False
        except Exception as exc:
            self.progress.report_error(str(exc))
            logger.error("Pipeline error: %s", exc)
            return False

    def _extract_audio(self, pcm, count):
        self.progress.set_phase('extract_audio', 'Extracting audio...')
        samples = round(count * audio_extract.AUDIO_SAMPLE_RATE * 1001 / 24000)
        length = len(audio_extract.MSU1_AUDIO_HEADER) + samples * 4
        if length > msu_package.MAX_FILE_SIZE:
            raise ValueError("PCM exceeds 4 GiB. Split the video into shorter clips.")
        try:
            audio_extract.extract_audio_from_video(
                self.video_path, str(pcm), ffmpeg=self.ffmpeg, start_time=self.start_time,
                duration=self.duration, target_samples=samples)
        except audio_extract.NoAudioStreamError:
            # Keep track 0 available and never reuse a previous video's soundtrack.
            with pcm.open('wb') as f:
                f.write(audio_extract.MSU1_AUDIO_HEADER)
                f.truncate(length)
        if pcm.stat().st_size != length:
            raise ValueError("Audio length does not match the extracted frames")
        self.progress.update(1, 0.15, "Audio extraction complete")

    def _settings(self, index):
        if self.segments:
            segment = self.segments.settings_for_frame(
                index, frame_extract.TARGET_FPS_FLOAT, start_offset=self.start_time or 0.0)
            if segment is not None:
                return segment
        return self

    def _shared_palettes(self, frames):
        groups = {}
        for idx, path in enumerate(frames):
            cfg = self._settings(idx)
            if cfg.shared_palette and cfg.engine == 'builtin':
                groups.setdefault(id(cfg), (cfg, []))[1].append(path)
        palettes = {}
        for key, (cfg, paths) in groups.items():
            self._check_cancel()
            palettes[key] = shared_palette_for_frames(
                paths, cfg.num_palettes, cfg.grayscale, cfg.palette_method)
        return palettes

    def _convert_tiles(self, frames):
        self.progress.set_phase('convert_tiles', 'Converting frames to SNES tiles...')
        total = len(frames)
        palettes = self._shared_palettes(frames)
        window = 2 * self.workers
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            # Reuse repeated PNGs (animation holds) only within the same settings.
            # The key includes the segment identity, so learned palettes never leak.
            cache = OrderedDict()
            pending = deque()
            next_idx = 0
            try:
                for idx, path in enumerate(frames):
                    self._check_cancel()
                    while next_idx < total and len(pending) < window:
                        cfg = self._settings(next_idx)
                        png = frames[next_idx]
                        key = id(cfg), hashlib.sha256(Path(png).read_bytes()).digest()
                        if key in cache:
                            cache.move_to_end(key)
                        else:
                            cache[key] = pool.submit(
                                tile_convert.convert_frame_to_bytes, png,
                                num_palettes=cfg.num_palettes, max_tiles=cfg.max_tiles,
                                engine=cfg.engine, dither_method=cfg.dither_method,
                                grayscale=cfg.grayscale, shared_palette=palettes.get(id(cfg)),
                                palette_method=cfg.palette_method)
                            if len(cache) > max(16, window):
                                cache.popitem(last=False)
                        pending.append(cache[key])
                        next_idx += 1
                    try:
                        data = pending.popleft().result()
                    except Exception as exc:
                        raise RuntimeError(f"Frame {idx + 1} failed: {exc}") from exc
                    self._check_cancel()
                    if self.progress.on_frame_converted:
                        self.progress.on_frame_converted(idx + 1, total, *data, path)
                    fraction = (idx + 1) / total
                    self.progress.update(fraction, 0.15 + 0.75 * fraction,
                                         f"Converted {idx + 1}/{total} frames")
                    yield data
            finally:
                for future in pending:
                    future.cancel()

    def _create_zip(self, archive, files, count):
        self.progress.set_phase('create_zip', 'Creating zip archive...')
        diz = ("Made with SNES Video Player Converter tool\n"
               f"Source: {Path(self.video_path).name}\n"
               f"{count} frames @ {frame_extract.TARGET_FPS} fps\n")
        with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as zf:
            for path in files:
                self._check_cancel()
                zf.write(path, path.name)
            zf.writestr('FILE_ID.DIZ', diz)


def run_pipeline(video_path, output_path, workers=4, ffmpeg=None,
                 title=MSU_TITLE, fps=24, deinterlace=False,
                 start_time=None, duration=None,
                 num_palettes=MAX_PALETTES, max_tiles=MAX_TILES,
                 dither_method=DEFAULT_DITHER, engine=DEFAULT_ENGINE,
                 segments=None,
                 scale_mode=SCALE_STRETCH, aspect_ratio=None,
                 progress_callback=None, frame_callback=None,
                 complete_callback=None, error_callback=None,
                 palette_method=DEFAULT_PALETTE_METHOD, grayscale=False, shared_palette=False):
    """Convenience function to run the full pipeline with callbacks.

    Args:
        video_path: Source video file
        output_path: Output .msu file
        workers: Parallel worker count
        ffmpeg: ffmpeg path (None = auto-detect)
        title: MSU-1 title
        fps: Nominal ROM rate (24)
        deinterlace: Enable deinterlace
        start_time: Start time in seconds
        duration: Duration in seconds
        num_palettes: Number of sub-palettes per frame (default 8)
        max_tiles: Maximum tiles per frame (default 512)
        dither_method: Dithering method ('none', 'floyd-steinberg', 'ordered')
        engine: Conversion engine ('builtin' or 'superfamiconv')
        palette_method: Built-in palette selection method
        grayscale: Convert to monochrome
        shared_palette: Learn a common palette across sampled frames
        segments: SegmentList for per-segment quality settings (None = use global settings)
        scale_mode: Video scaling mode ('stretch', 'fit', 'crop')
        aspect_ratio: Optional aspect ratio override (e.g. '16:9')
        progress_callback: callable(phase_progress, overall_progress, message)
        frame_callback: callable(frame_idx, total, tiles, tilemap, palette, source_path)
        complete_callback: callable(output_path)
        error_callback: callable(error_message)

    Returns:
        True on success, False on error
    """
    pipeline = ConversionPipeline(
        video_path, output_path,
        workers=workers, ffmpeg=ffmpeg,
        title=title, fps=fps,
        num_palettes=num_palettes, max_tiles=max_tiles,
        dither_method=dither_method, engine=engine,
        deinterlace=deinterlace,
        start_time=start_time, duration=duration,
        segments=segments, palette_method=palette_method,
        grayscale=grayscale, shared_palette=shared_palette,
        scale_mode=scale_mode, aspect_ratio=aspect_ratio,
    )

    if progress_callback:
        pipeline.progress.on_progress = progress_callback
    if frame_callback:
        pipeline.progress.on_frame_converted = frame_callback
    if complete_callback:
        pipeline.progress.on_complete = complete_callback
    if error_callback:
        pipeline.progress.on_error = error_callback

    return pipeline.run()
