# SNES Video Player

Convert a video into a playable SNES ROM, MSU-1 video stream and stereo soundtrack. Run it on an SD2SNES / FXPAK Pro or in an emulator with MSU-1 support. The compiled player ships in [prebuilt](prebuilt/).

**Press START to play.** Press it again to pause or resume both video and sound. The clip repeats automatically.

This build renders all 256×160 pixels, with up to **512 unique 8×8 tiles and eight palettes per frame**. The player also accepts clips from the older 384-tile, two-palette converter. Re-encode from the original video to get the improved picture. Use the new ROM with new encodes.

## Quick start

1. Install Python 3 with Tkinter and put FFmpeg and FFprobe on your PATH. Keep the `converter` and `prebuilt` folders together.
2. On Windows, double-click `converter/SNESVideoPlayer.bat`. It uses [uv](https://docs.astral.sh/uv/) and can install it with Python and pip. The first run needs internet access to install dependencies. For a manual setup, use the commands below.
3. Browse for a video or use the URL downloader. Inspect a frame with the scrubber, or click **Preview Clip** for up to two seconds of motion. Choose the output filename and click **Convert**.
4. Extract the resulting ZIP into a folder on your SD card, then open the `.sfc` file. The converter also writes the same playable files next to the ZIP.

For example, choosing `Movie.msu` produces these files.

| File | Contents |
| --- | --- |
| `Movie.sfc` | The included SNES player, renamed automatically |
| `Movie.msu` | Encoded video |
| `Movie-0.pcm` | 44.1 kHz stereo track, silent for sources without audio |
| `Movie.zip` | All three files and a short `FILE_ID.DIZ` |

Keep the matching names together. Give each video a different name. Reusing a name replaces that set after conversion completes. The converter checks for unrelated ROMs before overwriting a matching `.sfc`.

### Manual setup

From the project directory, run the following commands.

```bash
cd converter
python -m pip install -r requirements.txt
python videoplayer_converter.py
```

With uv installed, you can use `uv run videoplayer_converter.py` from the same folder. The command line works without a graphical display.

### Command line

```bash
cd converter
python videoplayer_converter.py --cli -i video.mp4 -o Movie.msu

# Try ten seconds of video and audio from 1:30, preserving the source aspect ratio.
python videoplayer_converter.py --cli -i video.mp4 -o Sample.msu --start 90 --duration 10 --scale-mode fit

# Apply the settings saved from the GUI.
python videoplayer_converter.py --cli -i video.mp4 -o Movie.msu --segments-file segments.json

# Use one palette set across the clip to keep static backgrounds stable.
python videoplayer_converter.py --cli -i video.mp4 -o Stable.msu --shared-palette
```

| Option | Default | Effect |
| --- | --- | --- |
| `-i`, `--input` or `--url` | Required | Read a local file or download with yt-dlp |
| `-o`, `--output` | Required | Name the output MSU and matching files |
| `--start`, `--duration` | Whole clip | Trim audio and video in seconds |
| `--deinterlace` | Off | Run yadif before scaling |
| `--scale-mode` | `stretch` | Fill 256×160, `fit` with black bars or `crop` the center to fill |
| `--aspect-ratio` | Auto | Override display aspect ratio for fit or crop, e.g. `16:9` |
| `--num-palettes` | 8 | Allow 1–8 sub-palettes of 15 visible colors each |
| `--max-tiles` | 512 | Allow 1–512 distinct patterns. Lower limits reduce data at the cost of detail |
| `--palette-method` | `tileaware` | Fit colors to the pixels in each tile or use `kmeans` to cluster by average color |
| `--dither` | `none` | Keep solid areas clean. Try `ordered` or `floyd-steinberg` on gradients |
| `--grayscale` | Off | Convert to monochrome before quantization |
| `--shared-palette` | Off | Fit a common set of colors to up to 20 evenly spaced samples per segment |
| `--segments-file` | None | Load the per-scene quality settings below |
| `--engine` | `builtin` | Use the internal encoder or an installed `superfamiconv` executable |
| `-w`, `--workers` | 4 | Set the number of parallel encoding workers |
| `--ffmpeg` | Auto | Supply a path to FFmpeg |
| `--fps`, `--title` | 24, `SNES VIDEO PLAYER` | Fixed header fields for this ROM. The actual rate is 24000/1001 fps |

The palette method, shared palettes and dithering settings apply to the built-in encoder. The external encoder handles its own color selection.

### Adjusting individual scenes

Scrub to the first frame of a scene and choose **Split Here**. Select a segment to edit its settings. **Delete Segment** merges it into a neighbor. **Save JSON** and **Load JSON** let you reuse the same settings from either interface.

Segment times are seconds on the original video timeline, including when you trim a clip. Start at zero and keep the ranges contiguous. The last segment extends to the end of the video. Older JSON files without `palette_method` retain K-means clustering.

```json
[
  {"start_time": 0, "end_time": 15, "dither_method": "none",
   "engine": "builtin", "num_palettes": 8, "max_tiles": 512,
   "palette_method": "tileaware", "shared_palette": true},
  {"start_time": 15, "end_time": 45, "dither_method": "ordered",
   "engine": "builtin", "num_palettes": 8, "max_tiles": 512,
   "palette_method": "tileaware"}
]
```

Use a shared palette on a static shot if the background changes color between frames. Split at scene cuts so unrelated shots don't compete for the same colors. For variable frame rates the preview estimates sample positions from the reported duration. Export uses the actual extracted frame count.

## Playback and file limits

- The converter scales to full-range RGB in one pass, then fits colors on the SNES BGR555 grid. Each Mode 1 tile uses one 4bpp sub-palette. Index zero is reserved for transparency, leaving up to 120 opaque entries across the frame.
- The 32×20 tilemap has 640 positions. Identical and mirrored patterns can share VRAM. If the frame still exceeds its tile limit, the encoder scores replacements against the original source pixels using each position's palette and orientation. Detailed frames can still lose texture.
- The player uploads the next frame in two parts. It switches visible layers only after the palette transfer completes. Normal playback reads sequentially. A bad frame header or interrupted transfer triggers a bounded retry from the frame pointer table.
- Both the audio length and playback cadence follow 24000/1001 fps. The ROM defaults to NTSC and selects the transfer timing for NTSC or PAL at runtime. Playback reuses the framebuffers across loops.
- The MSU header contains the title, depth, nominal frame rate and chapter count. Chapter lengths use 24 bits. The frame ID repeats its low 16 bits after frame 65,535. A 32-bit file offset limits each MSU and PCM to less than 4 GiB. Split longer movies with `--start` and `--duration`.
- Convert on a drive with room for temporary PNG frames, the finished files and a ZIP. The converter streams encoded frames in order and stops on failed frames to preserve sync.

### FXPAK Pro

Copy the matching files to the SD card first. With QUsb2Snes running and the Python `websockets` package installed, the optional repository tool can replace just the ROM. Match the destination to the existing MSU filename.

```bash
python tools/fxpak_push.py --file prebuilt/SNESVideoPlayer.sfc --dest /MoviePlayer/Movie.sfc
```

Add `--no-boot` to skip launching it. The tool does not transfer the video or soundtrack.

## Building and testing

The prebuilt ROM is ready to use. To rebuild from the source checkout, use x86-64 Linux or WSL with GNU Make, g++, Python 3, NumPy and Pillow. The makefile stages the bundled WLA-DX tools and compiles snesbrr locally.

```bash
make -C rom clean
make -C rom -j4
# Copy the result to the converter's prebuilt folder.
make -C rom prebuilt

# Converter tests, including generated FFmpeg clips
python -m unittest discover -s tests -v
# Linked CPU checks with py65 and tmr4/py65816 on PYTHONPATH
python tools/check_msu_runtime.py
# Pixel, timing and sound checks with a Snes9x libretro core
python tools/check_snes_player.py /path/to/snes9x_libretro.so
```

The CPU checks use the build's matching symbol file and simulate slow seeks, DMA failures and the 65,536-frame boundary. The Snes9x checks run the prebuilt NTSC ROM and an in-memory PAL variant. These checks cannot reproduce a specific SD card's latency or fragmentation.

The palette optimizer is based on [tiledpalettequant by Rilden](https://github.com/rilden/tiledpalettequant).

## License

MIT License. See [LICENSE](LICENSE) for details.
