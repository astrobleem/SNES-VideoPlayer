#!/usr/bin/env python3
"""
gui.py - tkinter GUI for SNES-VideoPlayer converter

Provides a graphical interface for video-to-MSU-1 conversion with:
  - File picker for input video and output .msu file
  - Preview panels (source frame + SNES reconstruction)
  - Progress bar with phase status
  - Scrollable log output
  - Settings for workers, deinterlace, start/duration
"""

import logging
import math
import os
import sys
import tempfile
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from dataclasses import replace
from tkinter import ttk, filedialog, messagebox, scrolledtext

from PIL import Image

# Ensure proper imports from the converter package
CONVERTER_DIR = os.path.dirname(os.path.abspath(__file__))
if CONVERTER_DIR not in sys.path:
    sys.path.insert(0, CONVERTER_DIR)

from pipeline import ConversionPipeline, shared_palette_sample_indices
from msu_package import MSU_TITLE, FPS
from preview import reconstruct_to_pil
from frame_extract import (find_ffmpeg, get_video_info, extract_single_frame,
                           extract_frames, get_extracted_frames, TARGET_FPS_FLOAT,
                           SCALE_STRETCH, SCALE_FIT, SCALE_CROP)
from tile_convert import (DITHER_NONE, DITHER_FLOYD_STEINBERG, DITHER_ORDERED,
                          DEFAULT_DITHER, DEFAULT_PALETTE_METHOD, MAX_TILES, MAX_PALETTES,
                          convert_frame_to_bytes, compute_shared_palette,
                          ENGINE_BUILTIN, ENGINE_SUPERFAMICONV, DEFAULT_ENGINE)
from segments import SegmentList


DITHER_LABELS = {DITHER_NONE: "None", DITHER_FLOYD_STEINBERG: "Floyd-Steinberg",
                 DITHER_ORDERED: "Ordered (Bayer)"}
PALETTE_LABELS = {'tileaware': 'Tile-aware', 'kmeans': 'K-means'}
ENGINE_LABELS = {ENGINE_BUILTIN: 'Built-in', ENGINE_SUPERFAMICONV: 'SuperFamiconv'}


def _preview_palette(video, tmp, options, seg, trim_start, trim_end, cancel):
    """Sample the same positions as a full conversion, estimated from source duration."""
    # The user can also scrub outside the trimmed range.
    begin = max(seg.start_time, trim_start)
    end = min(seg.end_time, trim_end)
    if begin >= end:
        begin, end, trim_start = seg.start_time, seg.end_time, 0.0
    def frame_at_or_after(timestamp):
        # Compare on the same clock as SegmentList.settings_for_frame.
        index = int((timestamp - trim_start) * TARGET_FPS_FLOAT)
        return index + int(trim_start + index / TARGET_FPS_FLOAT < timestamp)

    first = frame_at_or_after(begin)
    stop = (round((end - trim_start) * TARGET_FPS_FLOAT) if end == trim_end
            else frame_at_or_after(end))
    samples = []
    for index in shared_palette_sample_indices(max(1, stop - first)):
        if cancel.is_set():
            return None
        seek = trim_start + (first + index) / TARGET_FPS_FLOAT
        path = os.path.join(tmp, f'sample_{index}.png')
        if extract_single_frame(video, path, seek_time=seek, **options):
            samples.append(path)
    if not samples:
        raise RuntimeError("Could not sample the shared palette")
    return compute_shared_palette(samples, seg.num_palettes, seg.grayscale, seg.palette_method)


def _render_preview(video, seek, segments, options, trim_start, trim_end,
                    clip, workers, cancel, progress):
    """Render stills and clips with matching per-segment settings in private storage."""
    with tempfile.TemporaryDirectory(prefix='snes_vp_preview_') as tmp:
        if clip:
            duration = min(2.0, trim_end - seek) if trim_start <= seek < trim_end else 2.0
            extract_frames(video, tmp, start_time=seek, duration=duration, **options)
            paths = get_extracted_frames(tmp)
        else:
            path = os.path.join(tmp, 'preview.png')
            paths = [path] if extract_single_frame(video, path, seek_time=seek, **options) else []
        if not paths:
            raise RuntimeError("No preview frames at this position")

        indexes = [segments.segment_index_for_time(seek + i / TARGET_FPS_FLOAT)
                   for i in range(len(paths))]
        palettes = {}
        for idx in sorted(set(indexes)):
            seg = segments.segments[idx]
            if seg.shared_palette and seg.engine == ENGINE_BUILTIN:
                palettes[idx] = _preview_palette(video, tmp, options, seg,
                                                 trim_start, trim_end, cancel)
            if cancel.is_set():
                return []

        def convert(i):
            if cancel.is_set():
                return
            seg = segments.segments[indexes[i]]
            data = convert_frame_to_bytes(
                paths[i], num_palettes=seg.num_palettes, max_tiles=seg.max_tiles,
                dither_method=seg.dither_method, engine=seg.engine,
                grayscale=seg.grayscale, shared_palette=palettes.get(indexes[i]),
                palette_method=seg.palette_method)
            with Image.open(paths[i]) as image:
                return image.copy(), reconstruct_to_pil(*data)

        if not clip:
            return [convert(0)]
        frames = [None] * len(paths)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = {pool.submit(convert, i): i for i in range(len(paths))}
            for done, task in enumerate(as_completed(pending), 1):
                if cancel.is_set():
                    return []
                frames[pending[task]] = task.result()
                progress(done, len(paths))
        return frames


class Tooltip:
    """Simple hover tooltip for tkinter widgets."""

    def __init__(self, widget, text):
        self.widget = widget
        self.text = text
        self.tip_window = None
        widget.bind('<Enter>', self._show)
        widget.bind('<Leave>', self._hide)

    def _show(self, event=None):
        if self.tip_window:
            return
        x = self.widget.winfo_rootx() + 20
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tip_window = tw = tk.Toplevel(self.widget)
        tw.wm_overrideredirect(True)
        tw.wm_geometry(f"+{x}+{y}")
        label = tk.Label(tw, text=self.text, justify=tk.LEFT,
                         background="#ffffe0", relief=tk.SOLID, borderwidth=1,
                         font=("Segoe UI", 9))
        label.pack(ipadx=4, ipady=2)

    def _hide(self, event=None):
        if self.tip_window:
            self.tip_window.destroy()
            self.tip_window = None


class TextHandler(logging.Handler):
    """Logging handler that writes to a tkinter Text widget."""

    def __init__(self, text_widget):
        super().__init__()
        self.text_widget = text_widget

    def emit(self, record):
        msg = self.format(record) + '\n'
        self.text_widget.after(0, self._append, msg)

    def _append(self, msg):
        self.text_widget.configure(state='normal')
        self.text_widget.insert(tk.END, msg)
        self.text_widget.see(tk.END)
        self.text_widget.configure(state='disabled')


class ConverterGUI:
    """Main GUI application for SNES Video Player converter."""

    def __init__(self, root):
        self.root = root
        self.root.title("SNES Video Player Converter")
        self.root.geometry("940x720")
        self.root.minsize(820, 550)

        self.pipeline = None
        self.conversion_thread = None
        self.is_converting = False
        self._preview_timer = None      # debounce timer for quality setting changes
        self._video_path = None         # loaded video file for scrubber seeking
        self._video_duration = 0.0      # video duration in seconds
        self._clip_frames = []          # list of (src_pil, snes_pil) for animation
        self._clip_playing = False      # rendering or playing a clip
        self._clip_start = 0.0          # monotonic playback start
        self._clip_timer = None         # after() id for animation tick
        self._preview_cancel = None     # signal cancellation to preview worker

        # Per-segment quality settings
        self._segment_list = None           # SegmentList, created when video loads
        self._selected_segment_idx = 0      # which segment is selected
        self._updating_controls = False     # suppresses feedback loop

        self._build_ui()
        self._setup_logging()

    def _build_ui(self):
        """Build the GUI layout."""
        # Main container with padding
        main_frame = ttk.Frame(self.root, padding=10)
        main_frame.pack(fill=tk.BOTH, expand=True)
        # Let the preview and log shrink before the controls on shorter displays.
        main_frame.columnconfigure(0, weight=1)
        main_frame.rowconfigure(2, weight=4)
        main_frame.rowconfigure(7, weight=1)

        # --- File Selection ---
        file_frame = ttk.LabelFrame(main_frame, text="Files", padding=5)
        file_frame.grid(row=0, column=0, sticky="nsew", pady=(0, 5))

        # Input video
        ttk.Label(file_frame, text="Input Video:").grid(row=0, column=0, sticky=tk.W, padx=5)
        self.input_var = tk.StringVar()
        input_entry = ttk.Entry(file_frame, textvariable=self.input_var, width=60)
        input_entry.grid(row=0, column=1, sticky=tk.EW, padx=5)
        input_entry.bind('<Return>', lambda e: self._select_input(self.input_var.get().strip()))
        input_entry.bind('<FocusOut>', lambda e: self._select_input(self.input_var.get().strip()))
        ttk.Button(file_frame, text="Browse...", command=self._browse_input).grid(
            row=0, column=2, padx=5)

        # Video URL
        url_label = ttk.Label(file_frame, text="Video URL:")
        url_label.grid(row=1, column=0, sticky=tk.W, padx=5)
        Tooltip(url_label, "Paste a YouTube or video URL to download.\n"
                           "Requires yt-dlp: pip install yt-dlp")
        self.url_var = tk.StringVar()
        url_entry = ttk.Entry(file_frame, textvariable=self.url_var, width=60)
        url_entry.grid(row=1, column=1, sticky=tk.EW, padx=5)
        self.download_btn = ttk.Button(file_frame, text="Download",
                                       command=self._download_url)
        self.download_btn.grid(row=1, column=2, padx=5)

        # Output MSU
        ttk.Label(file_frame, text="Output MSU:").grid(row=2, column=0, sticky=tk.W, padx=5)
        self.output_var = tk.StringVar()
        self._suggested_output = ""
        output_entry = ttk.Entry(file_frame, textvariable=self.output_var, width=60)
        output_entry.grid(row=2, column=1, sticky=tk.EW, padx=5)
        ttk.Button(file_frame, text="Browse...", command=self._browse_output).grid(
            row=2, column=2, padx=5)

        file_frame.columnconfigure(1, weight=1)

        # --- Settings ---
        settings_frame = ttk.LabelFrame(main_frame, text="Settings", padding=5)
        settings_frame.grid(row=1, column=0, sticky="nsew", pady=(0, 5))

        # Row 1
        ttk.Label(settings_frame, text="Workers:").grid(row=0, column=0, sticky=tk.W, padx=5)
        self.workers_var = tk.IntVar(value=4)
        workers_spin = ttk.Spinbox(settings_frame, from_=1, to=16,
                                   textvariable=self.workers_var, width=5)
        workers_spin.grid(row=0, column=1, sticky=tk.W, padx=5)

        self.deinterlace_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(settings_frame, text="Deinterlace",
                        variable=self.deinterlace_var, command=self._queue_preview).grid(
                            row=0, column=2, padx=5)

        # Scale mode: controls how source video is fitted to 256x160.
        # This is a global pipeline setting (not per-segment) because aspect
        # ratio is a property of the source video, not a quality preference.
        # Changing it triggers a full frame re-extract (not just re-conversion)
        # since the pixel data itself changes.
        scale_label = ttk.Label(settings_frame, text="Scale Mode:")
        scale_label.grid(row=0, column=3, sticky=tk.W, padx=5)
        Tooltip(scale_label,
                "How the video is fitted to 256x160.\n"
                "Stretch: fill exactly, may distort (default).\n"
                "Fit: preserve aspect ratio, pad with black.\n"
                "Crop: preserve aspect ratio, crop overflow.")
        self.scale_mode_var = tk.StringVar(value="Stretch")
        scale_combo = ttk.Combobox(settings_frame, textvariable=self.scale_mode_var,
                                   values=["Stretch", "Fit", "Crop"],
                                   state='readonly', width=8)
        scale_combo.grid(row=0, column=4, sticky=tk.W, padx=5)
        scale_combo.bind('<<ComboboxSelected>>', lambda e: self._queue_preview())

        # Aspect ratio override: tells ffmpeg to treat the source as this AR
        # before applying fit/crop. Useful when source metadata is wrong or
        # when you want to force a specific framing (e.g. treating a 4:3
        # capture as 16:9). Empty = auto-detect from source dimensions.
        # Uses text entry (not combo) since AR values are freeform (16:9, 4:3, etc.)
        # Bound to Return and FocusOut since there's no ComboboxSelected event.
        ar_label = ttk.Label(settings_frame, text="Aspect Ratio:")
        ar_label.grid(row=0, column=5, sticky=tk.W, padx=5)
        Tooltip(ar_label,
                "Override source aspect ratio (e.g. 16:9, 4:3).\n"
                "Leave empty to auto-detect from source.")
        self.aspect_ratio_var = tk.StringVar(value="")
        ar_entry = ttk.Entry(settings_frame, textvariable=self.aspect_ratio_var, width=7)
        ar_entry.grid(row=0, column=6, sticky=tk.W, padx=5)
        ar_entry.bind('<Return>', lambda e: self._on_scale_changed())
        ar_entry.bind('<FocusOut>', lambda e: self._on_scale_changed())

        # Row 2: Time range
        ttk.Label(settings_frame, text="Start (sec):").grid(row=1, column=0, sticky=tk.W, padx=5)
        self.start_var = tk.StringVar(value="")
        start_entry = ttk.Entry(settings_frame, textvariable=self.start_var, width=8)
        start_entry.grid(row=1, column=1, sticky=tk.W, padx=5)

        ttk.Label(settings_frame, text="Duration (sec):").grid(row=1, column=2, sticky=tk.W, padx=5)
        self.duration_var = tk.StringVar(value="")
        duration_entry = ttk.Entry(settings_frame, textvariable=self.duration_var, width=8)
        duration_entry.grid(row=1, column=3, sticky=tk.W, padx=5)
        for entry in (start_entry, duration_entry):
            entry.bind('<Return>', lambda e: self._queue_preview())
            entry.bind('<FocusOut>', lambda e: self._queue_preview())

        ttk.Label(settings_frame, text=f"{TARGET_FPS_FLOAT:.3f} fps (ROM)").grid(
            row=1, column=4, columnspan=3, sticky=tk.W, padx=5)

        # Row 3: Quality controls
        dither_label = ttk.Label(settings_frame, text="Dithering:")
        dither_label.grid(row=2, column=0, sticky=tk.W, padx=5)
        Tooltip(dither_label,
                "None preserves clean edges and flat colors.\n"
                "Floyd-Steinberg diffuses errors across gradients.\n"
                "Ordered uses a fixed Bayer pattern.")
        self.dither_var = tk.StringVar(value=DITHER_LABELS[DEFAULT_DITHER])
        dither_combo = ttk.Combobox(settings_frame, textvariable=self.dither_var,
                                    values=list(DITHER_LABELS.values()),
                                    state='readonly', width=16)
        dither_combo.grid(row=2, column=1, sticky=tk.W, padx=5)
        dither_combo.bind('<<ComboboxSelected>>', lambda e: self._on_quality_changed())

        tiles_label = ttk.Label(settings_frame, text="Max Tiles:")
        tiles_label.grid(row=2, column=2, sticky=tk.W, padx=5)
        Tooltip(tiles_label,
                f"Allow up to {MAX_TILES} unique 8×8 tiles per frame.\n"
                "Lower limits merge more tiles and can add visible blocks.")
        self.max_tiles_var = tk.StringVar(value=str(MAX_TILES))
        max_tiles_spin = ttk.Spinbox(settings_frame, from_=1, to=MAX_TILES,
                                     textvariable=self.max_tiles_var, width=5)
        max_tiles_spin.grid(row=2, column=3, sticky=tk.W, padx=5)
        self.max_tiles_var.trace_add('write', lambda *_: self._on_quality_changed())

        palettes_label = ttk.Label(settings_frame, text="Palettes:")
        palettes_label.grid(row=2, column=4, sticky=tk.W, padx=5)
        Tooltip(palettes_label,
                f"Each tile uses one of up to {MAX_PALETTES} palettes.\n"
                "Each palette has 15 visible colors and a transparent entry.")
        self.palettes_var = tk.StringVar(value=str(MAX_PALETTES))
        palettes_combo = ttk.Combobox(settings_frame, textvariable=self.palettes_var,
                                      values=list(range(1, MAX_PALETTES + 1)),
                                      state='readonly', width=5)
        palettes_combo.grid(row=2, column=5, sticky=tk.W, padx=5)
        palettes_combo.bind('<<ComboboxSelected>>', lambda e: self._on_quality_changed())

        engine_label = ttk.Label(settings_frame, text="Engine:")
        engine_label.grid(row=3, column=0, sticky=tk.W, padx=5)
        Tooltip(engine_label,
                "Tile conversion backend.\n"
                "Built-in: pure Python/NumPy (default).\n"
                "SuperFamiconv: external tool by Optiroc.\n"
                "  Requires superfamiconv in PATH.")
        self.engine_var = tk.StringVar(value=ENGINE_LABELS[DEFAULT_ENGINE])
        engine_combo = ttk.Combobox(settings_frame, textvariable=self.engine_var,
                                    values=list(ENGINE_LABELS.values()),
                                    state='readonly', width=16)
        engine_combo.grid(row=3, column=1, sticky=tk.W, padx=5)
        engine_combo.bind('<<ComboboxSelected>>', lambda e: self._on_quality_changed())

        self.grayscale_var = tk.BooleanVar(value=False)
        grayscale_cb = ttk.Checkbutton(settings_frame, text="Grayscale",
                                        variable=self.grayscale_var,
                                        command=self._on_quality_changed)
        grayscale_cb.grid(row=3, column=2, sticky=tk.W, padx=5)
        Tooltip(grayscale_cb,
                "Convert frames to grayscale before processing.\n"
                "Useful for B&W source material to avoid\n"
                "wasting palette entries on color noise.")

        self.shared_palette_var = tk.BooleanVar(value=False)
        shared_pal_cb = ttk.Checkbutton(settings_frame, text="Shared Palette",
                                         variable=self.shared_palette_var,
                                         command=self._on_quality_changed)
        shared_pal_cb.grid(row=3, column=3, sticky=tk.W, padx=5)
        Tooltip(shared_pal_cb,
                "Reuse one palette per segment to keep colors stable.\n"
                "Preview samples the segment using the built-in encoder.")

        ttk.Label(settings_frame, text="Method:").grid(row=3, column=4, sticky=tk.W, padx=5)
        self.palette_method_var = tk.StringVar(value=PALETTE_LABELS[DEFAULT_PALETTE_METHOD])
        method_combo = ttk.Combobox(settings_frame, textvariable=self.palette_method_var,
                                    values=list(PALETTE_LABELS.values()),
                                    state='readonly', width=11)
        method_combo.grid(row=3, column=5, columnspan=2, sticky=tk.W, padx=5)
        method_combo.bind('<<ComboboxSelected>>', lambda e: self._on_quality_changed())
        Tooltip(method_combo,
                "Built-in palette selection. Tile-aware fits colors to 8×8 tiles.\n"
                "K-means uses the older clustering method.")

        # --- Preview panels ---
        preview_frame = ttk.LabelFrame(main_frame, text="Preview", padding=5)
        preview_frame.grid(row=2, column=0, sticky="nsew", pady=(0, 5))

        # Source preview
        src_frame = ttk.Frame(preview_frame)
        src_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 5))
        ttk.Label(src_frame, text="Source Frame").pack()
        self.src_canvas = tk.Canvas(src_frame, width=256, height=160, bg='black')
        self.src_canvas.pack(fill=tk.BOTH, expand=True)
        self.src_photo = None

        # SNES preview
        snes_frame = ttk.Frame(preview_frame)
        snes_frame.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True, padx=(5, 0))
        ttk.Label(snes_frame, text="SNES Reconstruction").pack()
        self.snes_canvas = tk.Canvas(snes_frame, width=256, height=160, bg='black')
        self.snes_canvas.pack(fill=tk.BOTH, expand=True)
        self.snes_photo = None

        # --- Preview scrubber ---
        scrubber_frame = ttk.Frame(main_frame)
        scrubber_frame.grid(row=3, column=0, sticky="nsew", pady=(0, 5))

        self.scrub_var = tk.DoubleVar(value=0.0)
        self.scrub_scale = ttk.Scale(scrubber_frame, from_=0.0, to=1.0,
                                     orient=tk.HORIZONTAL,
                                     variable=self.scrub_var,
                                     command=self._on_scrub)
        self.scrub_scale.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
        self.scrub_scale.configure(state=tk.DISABLED)

        self.clip_btn = ttk.Button(scrubber_frame, text="Preview Clip",
                                   command=self._toggle_clip, state=tk.DISABLED)
        self.clip_btn.pack(side=tk.RIGHT, padx=(0, 8))
        Tooltip(self.clip_btn,
                "Render ~2 seconds of video from the scrubber\n"
                "position and play it back as animation.")

        self.scrub_label = ttk.Label(scrubber_frame, text="0:00 / 0:00", width=16,
                                     anchor=tk.E)
        self.scrub_label.pack(side=tk.RIGHT)

        # --- Segments ---
        seg_frame = ttk.LabelFrame(main_frame, text="Segments", padding=5)
        seg_frame.grid(row=4, column=0, sticky="nsew", pady=(0, 5))

        self.seg_canvas = tk.Canvas(seg_frame, height=24, bg='#2b2b2b',
                                    highlightthickness=0)
        self.seg_canvas.pack(fill=tk.X, pady=(0, 4))
        self.seg_canvas.bind('<Button-1>', self._on_seg_canvas_click)
        self.seg_canvas.bind('<Configure>', lambda e: self._redraw_seg_canvas())

        seg_btn_frame = ttk.Frame(seg_frame)
        seg_btn_frame.pack(fill=tk.X)

        self.split_btn = ttk.Button(seg_btn_frame, text="Split Here",
                                    command=self._split_segment, state=tk.DISABLED)
        self.split_btn.pack(side=tk.LEFT, padx=(0, 5))
        Tooltip(self.split_btn,
                "Split the current segment at the scrubber position.\n"
                "Each segment can have its own quality settings.")

        self.delete_seg_btn = ttk.Button(seg_btn_frame, text="Delete Segment",
                                         command=self._delete_segment, state=tk.DISABLED)
        self.delete_seg_btn.pack(side=tk.LEFT, padx=(0, 5))
        Tooltip(self.delete_seg_btn,
                "Delete the selected segment, merging it\n"
                "into its left neighbor.")

        self.save_seg_btn = ttk.Button(seg_btn_frame, text="Save JSON",
                                       command=self._save_segments, state=tk.DISABLED)
        self.save_seg_btn.pack(side=tk.RIGHT)
        self.load_seg_btn = ttk.Button(seg_btn_frame, text="Load JSON",
                                       command=self._load_segments, state=tk.DISABLED)
        self.load_seg_btn.pack(side=tk.RIGHT, padx=5)
        self.seg_info_label = ttk.Label(seg_btn_frame, text="No segments")
        self.seg_info_label.pack(side=tk.LEFT, padx=(10, 0))

        # --- Progress ---
        progress_frame = ttk.Frame(main_frame)
        progress_frame.grid(row=5, column=0, sticky="nsew", pady=(0, 5))

        self.phase_label = ttk.Label(progress_frame, text="Ready")
        self.phase_label.pack(fill=tk.X)

        self.progress_var = tk.DoubleVar(value=0.0)
        self.progress_bar = ttk.Progressbar(progress_frame, variable=self.progress_var,
                                            maximum=1.0, mode='determinate')
        self.progress_bar.pack(fill=tk.X, pady=2)

        self.status_label = ttk.Label(progress_frame, text="")
        self.status_label.pack(fill=tk.X)

        # --- Buttons ---
        button_frame = ttk.Frame(main_frame)
        button_frame.grid(row=6, column=0, sticky="nsew", pady=(0, 5))

        self.convert_btn = ttk.Button(button_frame, text="Convert",
                                      command=self._start_conversion)
        self.convert_btn.pack(side=tk.LEFT, padx=5)

        self.cancel_btn = ttk.Button(button_frame, text="Cancel",
                                     command=self._cancel_conversion, state=tk.DISABLED)
        self.cancel_btn.pack(side=tk.LEFT, padx=5)

        # --- Log ---
        log_frame = ttk.LabelFrame(main_frame, text="Log", padding=5)
        log_frame.grid(row=7, column=0, sticky="nsew", pady=(0, 5))

        self.log_text = scrolledtext.ScrolledText(log_frame, height=3, state='disabled',
                                                  font=('Consolas', 9))
        self.log_text.pack(fill=tk.BOTH, expand=True)

    def _setup_logging(self):
        """Set up logging to the log text widget."""
        handler = TextHandler(self.log_text)
        handler.setFormatter(logging.Formatter('%(asctime)s %(message)s', datefmt='%H:%M:%S'))
        logging.getLogger().addHandler(handler)
        logging.getLogger().setLevel(logging.INFO)

    def _browse_input(self):
        """Open file dialog for input video."""
        filetypes = [
            ("Video files", "*.mp4 *.avi *.mkv *.m2v *.mpg *.mpeg *.mov *.webm *.flv *.wmv"),
            ("All files", "*.*"),
        ]
        path = filedialog.askopenfilename(title="Select Input Video", filetypes=filetypes)
        if path:
            self._select_input(path)

    def _select_input(self, path):
        """Use the source name by default, while keeping an explicit output path."""
        if not path or path == self._video_path or not os.path.isfile(path):
            return
        self.input_var.set(path)
        if self.output_var.get() in ('', self._suggested_output):
            self._suggested_output = os.path.splitext(path)[0] + '.msu'
            self.output_var.set(self._suggested_output)
        self._stop_clip()
        self._video_path = None
        self._segment_list = None
        self.start_var.set("0")
        self.duration_var.set("")
        info = get_video_info(path, find_ffmpeg())
        if not info:
            self._log("Preview unavailable. Check ffprobe and the input file.")
            for widget in (self.scrub_scale, self.clip_btn, self.split_btn, self.delete_seg_btn,
                           self.load_seg_btn, self.save_seg_btn):
                widget.configure(state=tk.DISABLED)
            self._redraw_seg_canvas()
            self._update_seg_info()
            return
        self._log(f"Video: {info['width']}x{info['height']} "
                  f"@ {info['fps']:.2f}fps, {info['duration_s']:.1f}s "
                  f"(~{info['num_frames']} output frames)")
        self._setup_scrubber(path, info['duration_s'])

    def _browse_output(self):
        """Open file dialog for output MSU file."""
        filetypes = [
            ("MSU-1 files", "*.msu"),
            ("All files", "*.*"),
        ]
        path = filedialog.asksaveasfilename(title="Save MSU File", filetypes=filetypes,
                                            defaultextension='.msu')
        if path:
            self.output_var.set(path)

    def _download_url(self):
        """Download video from URL and set it as input."""
        url = self.url_var.get().strip()
        if not url:
            messagebox.showerror("Error", "Please enter a video URL.")
            return

        self.download_btn.configure(state=tk.DISABLED)
        self.phase_label.configure(text="Downloading video...")
        self.progress_bar.configure(mode='indeterminate')
        self.progress_bar.start(15)
        self._log(f"Downloading: {url}")

        def _do_download():
            try:
                from video_download import download_video

                def _on_progress(downloaded, total, pct):
                    self.root.after(0, self._on_download_progress, downloaded, total, pct)

                path = download_video(url, on_progress=_on_progress)
                self.root.after(0, self._on_download_complete, path)
            except ImportError as e:
                self.root.after(0, self._on_download_error, str(e))
            except Exception as e:
                self.root.after(0, self._on_download_error, str(e))

        threading.Thread(target=_do_download, daemon=True).start()

    def _on_download_progress(self, downloaded, total, pct):
        """Update progress bar during download."""
        if self.progress_bar.cget('mode') == 'indeterminate':
            self.progress_bar.stop()
            self.progress_bar.configure(mode='determinate')
        self.progress_var.set(pct / 100.0)
        from video_download import _fmt_size
        self.status_label.configure(
            text=f"Downloading: {_fmt_size(downloaded)} / {_fmt_size(total)} ({pct:.0f}%)")

    def _on_download_complete(self, path):
        """Handle successful download — set as input and show preview."""
        self.progress_bar.stop()
        self.progress_bar.configure(mode='determinate')
        self.progress_var.set(0.0)
        self.download_btn.configure(state=tk.NORMAL)
        self.phase_label.configure(text="Ready")
        self.status_label.configure(text="")

        self._log(f"Downloaded: {path}")
        self._select_input(path)

    def _on_download_error(self, message):
        """Handle download failure."""
        self.progress_bar.stop()
        self.progress_bar.configure(mode='determinate')
        self.progress_var.set(0.0)
        self.download_btn.configure(state=tk.NORMAL)
        self.phase_label.configure(text="Ready")
        self.status_label.configure(text="")
        self._log(f"Download failed: {message}")
        messagebox.showerror("Download Error", message)

    def _display_on_canvas(self, canvas, pil_img, photo_attr):
        """Scale a PIL image to fit the canvas and display it centered."""
        from PIL import ImageTk

        cw = canvas.winfo_width()
        ch = canvas.winfo_height()
        if cw <= 1 or ch <= 1:
            cw = int(canvas.cget('width'))
            ch = int(canvas.cget('height'))

        iw, ih = pil_img.size
        scale = min(cw / iw, ch / ih)
        new_w = max(1, int(iw * scale))
        new_h = max(1, int(ih * scale))

        if new_w != iw or new_h != ih:
            scaled = pil_img.resize((new_w, new_h), Image.NEAREST)
        else:
            scaled = pil_img

        photo = ImageTk.PhotoImage(scaled)
        setattr(self, photo_attr, photo)
        canvas.delete("all")
        canvas.create_image(cw // 2, ch // 2, image=photo)

    def _quality_options(self):
        """Read widget values once on the Tk thread."""
        try:
            max_tiles = int(self.max_tiles_var.get())
        except ValueError:
            max_tiles = 0
        if not 1 <= max_tiles <= MAX_TILES:
            raise ValueError(f"Max tiles must be between 1 and {MAX_TILES}")
        return dict(
            dither_method=next(k for k, v in DITHER_LABELS.items() if v == self.dither_var.get()),
            engine=next(k for k, v in ENGINE_LABELS.items() if v == self.engine_var.get()),
            palette_method=next(k for k, v in PALETTE_LABELS.items()
                                if v == self.palette_method_var.get()),
            grayscale=self.grayscale_var.get(),
            shared_palette=self.shared_palette_var.get(),
            num_palettes=int(self.palettes_var.get()),
            max_tiles=max_tiles,
        )

    def _extraction_options(self):
        return dict(scale_mode=self._get_scale_mode(), aspect_ratio=self._get_aspect_ratio(),
                    deinterlace=self.deinterlace_var.get())

    def _time_range(self):
        start = float(self.start_var.get().strip() or 0)
        value = self.duration_var.get().strip()
        duration = float(value) if value else None
        if not math.isfinite(start) or start < 0:
            raise ValueError("Start time must be zero or greater")
        if duration is not None and (not math.isfinite(duration) or duration <= 0):
            raise ValueError("Duration must be positive")
        return start, duration

    def _workers(self):
        workers = self.workers_var.get()
        if workers < 1:
            raise ValueError("Workers must be positive")
        return workers

    def _get_scale_mode(self):
        """Map GUI scale mode display string to frame_extract constant.

        Returns one of SCALE_STRETCH, SCALE_FIT, SCALE_CROP for use in
        extract_frames() and extract_single_frame().
        """
        mapping = {
            "Stretch": SCALE_STRETCH,
            "Fit": SCALE_FIT,
            "Crop": SCALE_CROP,
        }
        return mapping.get(self.scale_mode_var.get(), SCALE_STRETCH)

    def _get_aspect_ratio(self):
        """Return aspect ratio override string (e.g. '16:9') or None if empty.

        None means auto-detect from source — ffmpeg uses the video's native
        dimensions to determine aspect ratio.
        """
        val = self.aspect_ratio_var.get().strip()
        return val if val else None

    def _on_scale_changed(self):
        """Apply an aspect ratio override with a mode that can use it."""
        if self._get_aspect_ratio() and self.scale_mode_var.get() == "Stretch":
            self.scale_mode_var.set("Fit")
        self._queue_preview()

    def _on_quality_changed(self):
        """Keep the selected segment in sync with the editing controls."""
        if self._updating_controls or not self._segment_list:
            return
        try:
            options = self._quality_options()
        except ValueError:
            return  # The user can clear the spinbox temporarily while typing.
        entries = self._segment_list.segments
        idx = self._selected_segment_idx
        entries[idx] = replace(entries[idx], **options)
        self._queue_preview()

    def _setup_scrubber(self, video_path, duration):
        """Configure the scrubber for a loaded video and seek to the middle."""
        self._video_path = video_path
        self._video_duration = duration
        self.scrub_scale.configure(from_=0.0, to=max(duration, 0.1),
                                   state=tk.NORMAL)
        self.clip_btn.configure(state=tk.NORMAL)
        mid = duration * 0.5 if duration > 0 else 0.0
        self.scrub_var.set(mid)
        self.scrub_label.configure(
            text=f"{self._fmt_time(mid)} / {self._fmt_time(duration)}")

        try:
            quality = self._quality_options()
        except ValueError:
            self.max_tiles_var.set(str(MAX_TILES))
            quality = self._quality_options()
        self._segment_list = SegmentList.create_default(duration, **quality)
        self._selected_segment_idx = 0
        self.split_btn.configure(state=tk.NORMAL)
        self.load_seg_btn.configure(state=tk.NORMAL)
        self.save_seg_btn.configure(state=tk.NORMAL)
        self._redraw_seg_canvas()
        self._update_seg_info()
        self._queue_preview()

    def _on_scrub(self, value):
        """Handle scrubber slider movement with debounce."""
        seek = float(value)
        self.scrub_label.configure(
            text=f"{self._fmt_time(seek)} / {self._fmt_time(self._video_duration)}")

        # Auto-select the segment at the scrubber position
        if self._segment_list:
            new_idx = self._segment_list.segment_index_for_time(seek)
            if new_idx != self._selected_segment_idx:
                self._selected_segment_idx = new_idx
                self._load_segment_to_controls()
                self._redraw_seg_canvas()
                self._update_seg_info()

        self._queue_preview()

    def _queue_preview(self):
        """Debounce edits and invalidate results from earlier preview requests."""
        self._stop_clip()
        if self._video_path and not self.is_converting:
            self._preview_timer = self.root.after(250, self._start_preview)

    @staticmethod
    def _fmt_time(seconds):
        """Format seconds as M:SS or H:MM:SS."""
        s = max(0.0, seconds)
        m, sec = divmod(int(s), 60)
        h, m = divmod(m, 60)
        if h:
            return f"{h}:{m:02d}:{sec:02d}"
        return f"{m}:{sec:02d}"

    def _toggle_clip(self):
        if self._clip_playing:
            self._stop_clip()
        else:
            self._start_preview(clip=True)

    def _start_preview(self, clip=False):
        """Take a snapshot so background workers never read Tk variables."""
        self._stop_clip()
        if not self._video_path or not self._segment_list or self.is_converting:
            return
        try:
            trim_start, duration = self._time_range()
            workers = self._workers()
        except (ValueError, tk.TclError) as exc:
            self._log(f"Invalid preview settings. {exc}")
            return
        trim_end = self._video_duration
        if duration is not None:
            trim_end = min(trim_end, trim_start + duration)
        video = self._video_path
        seek = min(self.scrub_var.get(), max(0.0, self._video_duration - 1 / TARGET_FPS_FLOAT))
        segments = deepcopy(self._segment_list)
        options = dict(self._extraction_options(), ffmpeg=find_ffmpeg())
        cancel = self._preview_cancel = threading.Event()
        if clip:
            self._clip_playing = True
            self.clip_btn.configure(text="Stop")
            self.phase_label.configure(text="Rendering preview clip...")
            self.progress_var.set(0.0)

        def report(done, total):
            def update():
                if not cancel.is_set():
                    self.progress_var.set(done / total)
                    self.status_label.configure(text=f"Rendering clip {done}/{total}")
            self.root.after(0, update)

        def finish(frames, error):
            if cancel.is_set():
                return
            self._preview_cancel = None
            if error:
                self._stop_clip()
                self._log(f"Preview failed. {error}")
            elif clip:
                self._clip_frames = frames
                self._clip_start = time.monotonic()
                self.phase_label.configure(text="Playing preview clip")
                self.progress_var.set(0.0)
                self.status_label.configure(text="")
                self._clip_tick()
            elif frames:
                self._display_pair(*frames[0])

        def render():
            try:
                frames = _render_preview(video, seek, segments, options, trim_start,
                                         trim_end, clip, workers, cancel, report)
            except Exception as exc:
                self.root.after(0, finish, [], str(exc))
            else:
                self.root.after(0, finish, frames, None)

        threading.Thread(target=render, daemon=True).start()

    def _display_pair(self, source, snes):
        self._display_on_canvas(self.src_canvas, source, 'src_photo')
        self._display_on_canvas(self.snes_canvas, snes, 'snes_photo')

    def _clip_tick(self):
        """Schedule against elapsed time to avoid drift from drawing and rounding."""
        if not self._clip_playing or not self._clip_frames:
            return
        frame = int((time.monotonic() - self._clip_start) * TARGET_FPS_FLOAT)
        self._display_pair(*self._clip_frames[frame % len(self._clip_frames)])
        next_tick = self._clip_start + (frame + 1) / TARGET_FPS_FLOAT
        delay = max(1, math.ceil(1000 * (next_tick - time.monotonic())))
        self._clip_timer = self.root.after(delay, self._clip_tick)

    def _stop_clip(self):
        """Discard pending stills or clips without resetting conversion progress."""
        if self._preview_timer is not None:
            self.root.after_cancel(self._preview_timer)
            self._preview_timer = None
        if self._preview_cancel is not None:
            self._preview_cancel.set()
            self._preview_cancel = None
        if self._clip_timer is not None:
            self.root.after_cancel(self._clip_timer)
            self._clip_timer = None
        if self._clip_playing:
            self._clip_playing = False
            self._clip_frames = []
            self.clip_btn.configure(text="Preview Clip")
            self.phase_label.configure(text="Ready")
            self.progress_var.set(0.0)
            self.status_label.configure(text="")

    # --- Segment canvas and controls ---

    _SEG_COLORS = ['#4a90d9', '#e07040', '#50b060', '#c050c0',
                   '#d0c040', '#40c0c0', '#d06080', '#8080c0']

    def _redraw_seg_canvas(self):
        """Redraw the colored segment strip on the canvas."""
        c = self.seg_canvas
        c.delete('all')
        if not self._segment_list or len(self._segment_list) == 0:
            return

        cw = c.winfo_width()
        ch = c.winfo_height()
        if cw <= 1:
            cw = 400
        if ch <= 1:
            ch = 24

        total_dur = self._video_duration or 1.0
        segs = self._segment_list.segments

        for i, seg in enumerate(segs):
            x0 = int(seg.start_time / total_dur * cw)
            x1 = int(seg.end_time / total_dur * cw)
            color = self._SEG_COLORS[i % len(self._SEG_COLORS)]
            c.create_rectangle(x0, 0, x1, ch, fill=color, outline='')

            # Selected segment highlight
            if i == self._selected_segment_idx:
                c.create_rectangle(x0, 0, x1, ch, fill='', outline='white', width=2)

            # Segment number label
            mid_x = (x0 + x1) // 2
            if x1 - x0 > 16:
                c.create_text(mid_x, ch // 2, text=str(i + 1),
                              fill='white', font=('Segoe UI', 8, 'bold'))

    def _update_seg_info(self):
        """Update the segment info label."""
        if not self._segment_list or len(self._segment_list) == 0:
            self.seg_info_label.configure(text="No segments")
            return

        idx = self._selected_segment_idx
        total = len(self._segment_list)
        seg = self._segment_list.segments[idx]
        self.seg_info_label.configure(
            text=f"Segment {idx + 1}/{total}: "
                 f"{self._fmt_time(seg.start_time)} - {self._fmt_time(seg.end_time)}")

        # Enable/disable delete button
        self.delete_seg_btn.configure(
            state=tk.NORMAL if total > 1 else tk.DISABLED)

    def _on_seg_canvas_click(self, event):
        """Select the segment under the mouse click."""
        if not self._segment_list or len(self._segment_list) == 0:
            return

        cw = self.seg_canvas.winfo_width()
        if cw <= 1:
            return

        total_dur = self._video_duration or 1.0
        click_time = event.x / cw * total_dur

        self.scrub_var.set(click_time)
        self._on_scrub(click_time)

    def _save_segments(self):
        if not self._segment_list:
            return
        path = filedialog.asksaveasfilename(title="Save Segment Settings",
                                            defaultextension='.json',
                                            filetypes=[("JSON files", "*.json")])
        if path:
            try:
                self._quality_options()  # Reject an invalid tile limit before writing.
                with open(path, 'w', encoding='utf-8') as stream:
                    stream.write(self._segment_list.to_json())
            except (OSError, ValueError) as exc:
                messagebox.showerror("Cannot save segments", str(exc))

    def _load_segments(self):
        path = filedialog.askopenfilename(title="Load Segment Settings",
                                           filetypes=[("JSON files", "*.json")])
        if not path:
            return
        try:
            segments = SegmentList.from_json_file(path)
            if segments.segments[0].start_time != 0:
                raise ValueError("The first segment must start at 0 seconds")
        except (OSError, ValueError) as exc:
            messagebox.showerror("Cannot load segments", str(exc))
            return
        segments.update_duration(self._video_duration)
        self._segment_list = segments
        self._selected_segment_idx = segments.segment_index_for_time(self.scrub_var.get())
        self._load_segment_to_controls()
        self._redraw_seg_canvas()
        self._update_seg_info()
        self._queue_preview()

    def _load_segment_to_controls(self):
        """Load the selected segment's settings into the quality widgets."""
        if not self._segment_list or self._selected_segment_idx >= len(self._segment_list):
            return

        seg = self._segment_list.segments[self._selected_segment_idx]

        self._updating_controls = True
        try:
            self.dither_var.set(DITHER_LABELS[seg.dither_method])
            self.palette_method_var.set(PALETTE_LABELS[seg.palette_method])
            self.max_tiles_var.set(str(seg.max_tiles))
            self.palettes_var.set(str(seg.num_palettes))
            self.engine_var.set(ENGINE_LABELS[seg.engine])
            self.grayscale_var.set(seg.grayscale)
            self.shared_palette_var.set(seg.shared_palette)
        finally:
            self._updating_controls = False

    def _split_segment(self):
        """Split the segment at the current scrubber position."""
        if not self._segment_list:
            return

        split_time = self.scrub_var.get()
        new_idx = self._segment_list.split_at(split_time)

        if new_idx is None:
            self._log("Cannot split: segment would be too short (< 0.1s)")
            return

        self._selected_segment_idx = new_idx
        self._load_segment_to_controls()
        self._redraw_seg_canvas()
        self._update_seg_info()
        self._queue_preview()
        self._log(f"Split at {self._fmt_time(split_time)} "
                  f"({len(self._segment_list)} segments)")

    def _delete_segment(self):
        """Delete the selected segment by merging into its neighbor."""
        if not self._segment_list:
            return

        idx = self._selected_segment_idx
        if not self._segment_list.delete_segment(idx):
            self._log("Cannot delete the last remaining segment")
            return

        # Select the left neighbor (or stay at 0)
        self._selected_segment_idx = max(0, idx - 1)
        self._load_segment_to_controls()
        self._redraw_seg_canvas()
        self._update_seg_info()
        self._on_quality_changed()  # trigger preview re-conversion
        self._log(f"Deleted segment ({len(self._segment_list)} segments remaining)")

    def _log(self, message):
        """Add a message to the log widget."""
        self.log_text.configure(state='normal')
        self.log_text.insert(tk.END, message + '\n')
        self.log_text.see(tk.END)
        self.log_text.configure(state='disabled')

    def _start_conversion(self):
        """Start the conversion in a background thread."""
        input_path = self.input_var.get().strip()
        output_path = self.output_var.get().strip()

        if not input_path:
            messagebox.showerror("Error", "Please select an input video file.")
            return
        if not output_path:
            messagebox.showerror("Error", "Please specify an output MSU file.")
            return
        if not os.path.isfile(input_path):
            messagebox.showerror("Error", f"Input file not found:\n{input_path}")
            return

        try:
            start_time, duration = self._time_range()
            # A manually edited input may point to a different video.
            segments = deepcopy(self._segment_list) if input_path == self._video_path else None
            self.pipeline = ConversionPipeline(
                input_path, output_path,
                workers=self._workers(), title=MSU_TITLE, fps=FPS,
                start_time=start_time, duration=duration, segments=segments,
                **self._quality_options(), **self._extraction_options())
        except (ValueError, tk.TclError) as exc:
            messagebox.showerror("Invalid conversion settings", str(exc))
            return

        self._stop_clip()
        self.is_converting = True
        self.convert_btn.configure(state=tk.DISABLED)
        self.cancel_btn.configure(state=tk.NORMAL)

        # Set up progress callbacks (thread-safe via root.after)
        self.pipeline.progress.on_progress = self._on_progress_threadsafe
        self.pipeline.progress.on_phase_change = self._on_phase_threadsafe
        self.pipeline.progress.on_frame_converted = self._on_frame_converted_threadsafe
        self.pipeline.progress.on_complete = self._on_complete_threadsafe
        self.pipeline.progress.on_error = self._on_error_threadsafe

        self.conversion_thread = threading.Thread(target=self._run_conversion, daemon=True)
        self.conversion_thread.start()

    def _run_conversion(self):
        """Run the pipeline (called from background thread)."""
        try:
            self.pipeline.run()
        except Exception as e:
            self.root.after(0, self._on_error, str(e))
        finally:
            self.root.after(0, self._conversion_finished)

    def _cancel_conversion(self):
        """Cancel the running conversion."""
        if self.pipeline:
            self.pipeline.progress.cancel()
            self._log("Cancellation requested...")

    def _conversion_finished(self):
        """Called when conversion thread finishes."""
        self.is_converting = False
        if self.pipeline.progress.cancelled:
            self.phase_label.configure(text="Cancelled")
            self.status_label.configure(text="")
        self.convert_btn.configure(state=tk.NORMAL)
        self.cancel_btn.configure(state=tk.DISABLED)

    # --- Thread-safe callback wrappers ---
    def _on_progress_threadsafe(self, phase_progress, overall_progress, message):
        self.root.after(0, self._on_progress, phase_progress, overall_progress, message)

    def _on_phase_threadsafe(self, phase, message):
        self.root.after(0, self._on_phase, phase, message)

    def _on_frame_converted_threadsafe(self, idx, total, tiles, tilemap, palette, source_path):
        # Only update preview every 10th frame to avoid UI lag
        if idx == 1 or idx % 10 == 0 or idx == total:
            self.root.after(0, self._on_frame_converted, idx, total, tiles, tilemap, palette, source_path)

    def _on_complete_threadsafe(self, output_path):
        self.root.after(0, self._on_complete, output_path)

    def _on_error_threadsafe(self, message):
        self.root.after(0, self._on_error, message)

    # --- UI update callbacks (main thread) ---
    def _on_progress(self, phase_progress, overall_progress, message):
        self.progress_var.set(overall_progress)
        self.status_label.configure(text=message)

    def _on_phase(self, phase, message):
        self.phase_label.configure(text=f"Phase: {phase}")
        if message:
            self._log(message)

    def _on_frame_converted(self, idx, total, tiles, tilemap, palette, source_path):
        """Update both preview panels with the latest converted frame."""
        try:
            pil_img = reconstruct_to_pil(tiles, tilemap, palette)
            self._display_on_canvas(self.snes_canvas, pil_img, 'snes_photo')
            if source_path and os.path.isfile(source_path):
                with Image.open(source_path) as source:
                    self._display_on_canvas(self.src_canvas, source, 'src_photo')
        except Exception as exc:
            self._log(f"Could not display frame {idx}. {exc}")

    def _on_complete(self, output_path):
        size_mb = os.path.getsize(output_path) / 1024 / 1024 if os.path.exists(output_path) else 0
        msg = f"Conversion complete!\nOutput: {output_path}\nSize: {size_mb:.1f} MB"
        self._log(msg)
        messagebox.showinfo("Complete", msg)

    def _on_error(self, message):
        self._log(f"ERROR: {message}")
        messagebox.showerror("Error", message)


def run_gui():
    """Launch the converter GUI."""
    root = tk.Tk()
    app = ConverterGUI(root)
    root.mainloop()


if __name__ == '__main__':
    run_gui()
