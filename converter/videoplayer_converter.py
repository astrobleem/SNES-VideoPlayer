#!/usr/bin/env python3
"""
videoplayer_converter.py - CLI + GUI entry point for SNES-VideoPlayer converter

Converts standard video files to MSU-1 format for playback on SNES hardware
via the SNES-VideoPlayer ROM.

Usage:
  # Launch GUI
  python videoplayer_converter.py

  # CLI mode
  python videoplayer_converter.py --cli -i video.mp4 -o output.msu

  # CLI with options
  python videoplayer_converter.py --cli -i video.mp4 -o output.msu \\
      --workers 8 --deinterlace --start 10.5 --duration 30 \\
      --palette-method tileaware --num-palettes 8
"""

import argparse
import math
import os
import sys

# Ensure converter package is importable
CONVERTER_DIR = os.path.dirname(os.path.abspath(__file__))
if CONVERTER_DIR not in sys.path:
    sys.path.insert(0, CONVERTER_DIR)


from msu_package import MSU_TITLE, FPS
from tile_convert import (DEFAULT_DITHER, DEFAULT_ENGINE, DEFAULT_PALETTE_METHOD,
                          MAX_TILES, MAX_PALETTES)


def _tile_count(value):
    count = int(value)
    if not 1 <= count <= MAX_TILES:
        raise argparse.ArgumentTypeError(f"expected 1 to {MAX_TILES} tiles")
    return count


def run_cli(args):
    """Run conversion in CLI mode."""
    from pipeline import run_pipeline

    # Download from URL if provided
    if args.url:
        from video_download import download_video

        def _on_dl_progress(downloaded, total, pct):
            mb_done = downloaded / 1024 / 1024
            mb_total = total / 1024 / 1024
            bar = '#' * int(pct // 2) + '-' * (50 - int(pct // 2))
            print(f"\r[{bar}] {pct:5.1f}% {mb_done:.1f}/{mb_total:.1f} MB",
                  end='', flush=True)

        print(f"Downloading: {args.url}")
        try:
            dl_path = download_video(args.url, on_progress=_on_dl_progress)
            print()  # newline after progress bar
            print(f"Downloaded: {dl_path}")
            args.input = dl_path
        except Exception as e:
            print(f"\nDownload failed: {e}")
            sys.exit(1)

    if not os.path.isfile(args.input):
        print(f"Error: Input file not found: {args.input}")
        sys.exit(1)

    # Load per-segment quality settings if provided
    segments = None
    if args.segments_file:
        from segments import SegmentList
        try:
            segments = SegmentList.from_json_file(args.segments_file)
            print(f"  Segments: {len(segments)} loaded from {args.segments_file}")
        except Exception as e:
            print(f"Error loading segments file: {e}")
            sys.exit(1)

    def on_progress(phase_progress, overall_progress, message):
        pct = int(overall_progress * 100)
        bar = '#' * (pct // 2) + '-' * (50 - pct // 2)
        print(f"\r[{bar}] {pct:3d}% {message[:60]:<60}", end='', flush=True)

    def on_complete(output_path):
        print()
        size_mb = os.path.getsize(output_path) / 1024 / 1024
        print(f"Done! Output: {output_path} ({size_mb:.1f} MB)")

    def on_error(message):
        print()
        print(f"Error: {message}")

    print("SNES Video Player Converter")
    print(f"  Input:  {args.input}")
    print(f"  Output: {args.output}")
    print(f"  Workers: {args.workers}")
    print("  Frame rate: 24000/1001 fps")
    if not segments:
        print(f"  Dither: {args.dither}")
        print(f"  Max tiles: {args.max_tiles}")
        print(f"  Palettes: {args.num_palettes} ({args.palette_method})")
        print(f"  Engine: {args.engine}")
    if args.scale_mode != 'stretch':
        print(f"  Scale mode: {args.scale_mode}")
    if args.aspect_ratio:
        print(f"  Aspect ratio: {args.aspect_ratio}")
    if not segments and args.grayscale:
        print("  Grayscale: enabled")
    if not segments and args.shared_palette:
        print("  Shared palette: enabled")
    if args.deinterlace:
        print("  Deinterlace: enabled")
    if args.start is not None:
        print(f"  Start: {args.start}s")
    if args.duration is not None:
        print(f"  Duration: {args.duration}s")
    print()

    success = run_pipeline(
        args.input, args.output,
        workers=args.workers,
        ffmpeg=args.ffmpeg,
        title=MSU_TITLE,
        fps=args.fps,
        deinterlace=args.deinterlace,
        start_time=args.start,
        duration=args.duration,
        num_palettes=args.num_palettes,
        max_tiles=args.max_tiles,
        palette_method=args.palette_method,
        grayscale=args.grayscale,
        shared_palette=args.shared_palette,
        dither_method=args.dither,
        engine=args.engine,
        segments=segments,
        scale_mode=args.scale_mode,
        aspect_ratio=args.aspect_ratio,
        progress_callback=on_progress,
        complete_callback=on_complete,
        error_callback=on_error,
    )

    sys.exit(0 if success else 1)


def run_gui_mode():
    """Launch the GUI."""
    from gui import run_gui
    run_gui()


def main():
    parser = argparse.ArgumentParser(
        description='SNES Video Player Converter - Convert video to MSU-1 format',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s                                          Launch GUI
  %(prog)s --cli -i video.mp4 -o output.msu         CLI conversion
  %(prog)s --cli -i video.mp4 -o output.msu -w 8    CLI with 8 workers
  %(prog)s --cli -i video.mp4 -o out.msu --start 10 --duration 30
  %(prog)s --cli --url https://youtube.com/watch?v=ID -o out.msu
"""
    )

    parser.add_argument('--cli', action='store_true',
                        help='Run in CLI mode (no GUI)')
    parser.add_argument('-i', '--input', type=str,
                        help='Input video file path')
    parser.add_argument('--url', type=str, default=None,
                        help='Download video from URL (requires yt-dlp)')
    parser.add_argument('-o', '--output', type=str,
                        help='Output .msu file path')
    parser.add_argument('-w', '--workers', type=int, default=4,
                        help='Number of parallel conversion workers (default: 4)')
    parser.add_argument('--ffmpeg', type=str, default=None,
                        help='Path to ffmpeg executable (default: auto-detect)')
    parser.add_argument('--title', type=str.strip, choices=[MSU_TITLE.strip()],
                        help='MSU-1 title required by the supplied ROM')
    parser.add_argument('--fps', type=int, default=FPS, choices=[FPS],
                        help='ROM header rate (actual video rate is 24000/1001 fps)')
    parser.add_argument('--deinterlace', action='store_true',
                        help='Apply yadif deinterlace filter')
    parser.add_argument('--start', type=float, default=None,
                        help='Start time in seconds')
    parser.add_argument('--duration', type=float, default=None,
                        help='Duration in seconds')
    parser.add_argument('--dither', default=DEFAULT_DITHER,
                        choices=['none', 'floyd-steinberg', 'ordered'],
                        help='Dithering method (default: %(default)s)')
    parser.add_argument('--max-tiles', type=_tile_count, default=MAX_TILES,
                        help=f'Maximum unique tiles per frame, 1-{MAX_TILES} (default: %(default)s)')
    parser.add_argument('--num-palettes', type=int, default=MAX_PALETTES,
                        choices=range(1, MAX_PALETTES + 1),
                        help='Number of sub-palettes per frame (default: %(default)s)')
    parser.add_argument('--palette-method', default=DEFAULT_PALETTE_METHOD,
                        choices=['tileaware', 'kmeans'],
                        help='Built-in palette selection method (default: %(default)s)')
    parser.add_argument('--engine', default=DEFAULT_ENGINE,
                        choices=['builtin', 'superfamiconv'],
                        help='Tile conversion engine (default: %(default)s)')
    parser.add_argument('--segments-file', type=str, default=None,
                        help='JSON file overriding all per-segment quality options')
    # Scale mode controls how source video is fitted to 256x160.
    # Critical for non-standard aspect ratios (portrait, ultra-wide, 4:3).
    # Default is 'stretch' for backward compatibility.
    parser.add_argument('--scale-mode', type=str, default='stretch',
                        choices=['stretch', 'fit', 'crop'],
                        help='Video scaling mode: stretch (fill, may distort), '
                             'fit (preserve aspect ratio, pad with black), '
                             'crop (preserve aspect ratio, crop overflow) '
                             '(default: stretch)')
    # Aspect ratio override: tells ffmpeg to treat the source as this AR
    # before applying fit/crop. Only meaningful with --scale-mode fit or crop.
    # Ignored silently with stretch mode (which forces exact dimensions).
    parser.add_argument('--aspect-ratio', type=str, default=None,
                        help='Override source aspect ratio (e.g. "16:9", "4:3", "9:16")')
    parser.add_argument('--grayscale', action='store_true',
                        help='Convert frames to grayscale before processing')
    parser.add_argument('--shared-palette', action='store_true',
                        help='Compute one shared palette across the segment '
                             'to reduce frame-to-frame dither swimming')

    args = parser.parse_args()

    if args.cli or args.input or args.url or args.output:
        if not (args.input or args.url) or not args.output:
            parser.error("specify --input or --url together with --output")
        if args.input and args.url:
            parser.error("choose either --input or --url")
        if args.workers < 1:
            parser.error("--workers must be positive")
        if args.start is not None and (not math.isfinite(args.start) or args.start < 0):
            parser.error("--start must be a nonnegative number of seconds")
        if args.duration is not None and (not math.isfinite(args.duration) or args.duration <= 0):
            parser.error("--duration must be a positive number of seconds")
        run_cli(args)
    else:
        run_gui_mode()


if __name__ == '__main__':
    main()
