"""Beat-reactive audio analysis and Cairo visualizer for LoFiGlow."""

from collections import deque
import colorsys
import json
import math
import random
import re
import shutil
import subprocess
import time

import cairo
import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, GLib, Gtk

try:
    gi.require_version("Gst", "1.0")
    from gi.repository import Gst

    GST_AVAILABLE = True
except (ImportError, ValueError):
    Gst = None
    GST_AVAILABLE = False


SAMPLE_RATE = 22050
FFT_BANDS = 512
DB_FLOOR = -62.0
SPECTRUM_INTERVAL_NS = 16_000_000  # ~62.5 Hz updates for locked 60 FPS

_MAGNITUDE_RE = re.compile(r"magnitude=\(float\)\{\s*([^}]+)\s*\}")

# LoFiGlow palette (normalized RGB)
COL_SAGE = (0.608, 0.631, 0.545)      # #9ba18b
COL_AMBER = (0.824, 0.655, 0.424)     # #d2a76c
COL_EMBER = (0.840, 0.560, 0.340)     # warm beat accent
COL_CREAM = (0.953, 0.914, 0.824)     # #f3e9d2
COL_MUTED = (0.285, 0.325, 0.290)     # quiet groove tone
COL_BASE = (0.204, 0.239, 0.212)      # #343d36


def _clamp(value, low=0.0, high=1.0):
    if value < low:
        return low
    if value > high:
        return high
    return value


def _lerp(a, b, t):
    return a + (b - a) * t


def _lerp_rgb(c1, c2, t):
    t = _clamp(t)
    return (
        _lerp(c1[0], c2[0], t),
        _lerp(c1[1], c2[1], t),
        _lerp(c1[2], c2[2], t),
    )


def parse_spectrum_magnitudes(structure):
    """Extract float dB magnitudes from a GStreamer spectrum structure."""
    if structure is None:
        return None
    match = _MAGNITUDE_RE.search(structure.to_string())
    if not match:
        return None
    try:
        return [float(x) for x in match.group(1).split(",")]
    except ValueError:
        return None


def _run_cmd(args, timeout=1.0):
    try:
        result = subprocess.run(
            args,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _discover_pactl_monitor():
    """Return the default PulseAudio/PipeWire-Pulse sink monitor name, if any."""
    if not shutil.which("pactl"):
        return None
    sink = _run_cmd(["pactl", "get-default-sink"])
    if not sink or sink.startswith("@"):
        return None
    return f"{sink}.monitor"


def _discover_gst_monitor():
    """Find a system audio output monitor via Gst.DeviceMonitor (never a mic)."""
    if not GST_AVAILABLE:
        return None
    try:
        monitor = Gst.DeviceMonitor.new()
        monitor.add_filter("Audio/Source", None)
        if not monitor.start():
            return None
        try:
            devices = monitor.get_devices()
        finally:
            monitor.stop()
        for dev in devices:
            props = dev.get_properties()
            name = props.get_string("node.name") if props and props.has_field("node.name") else None
            if not name and props and props.has_field("object.serial"):
                name = None
            device_str = ""
            if props and props.has_field("device.string"):
                device_str = props.get_string("device.string") or ""
            display = dev.get_display_name() or ""
            blob = f"{name or ''} {device_str} {display}".lower()
            if ".monitor" in blob or "monitor of" in blob:
                if name and ".monitor" in name:
                    return name
                if device_str and ".monitor" in device_str:
                    return device_str
                if name:
                    return name
    except Exception:
        return None
    return None


def _discover_pipewire_default_sink():
    """Return the default Audio/Sink node.name from pw-dump, if available."""
    if not shutil.which("pw-dump"):
        return None
    raw = _run_cmd(["pw-dump"], timeout=1.2)
    if not raw:
        return None
    try:
        objects = json.loads(raw)
    except (ValueError, TypeError):
        return None
    default_sink_name = None
    for obj in objects:
        if obj.get("type") != "PipeWire:Interface:Metadata":
            continue
        for item in obj.get("metadata", []):
            if item.get("key") == "default.audio.sink":
                val = item.get("value")
                if isinstance(val, dict) and val.get("name"):
                    default_sink_name = val["name"]
                    break
        if default_sink_name:
            break
    return default_sink_name


class BeatAnalyzer:
    """Maps linear FFT bins to log bars and runs adaptive beat/onset detection."""

    def __init__(
        self,
        num_bars=32,
        sample_rate=SAMPLE_RATE,
        fft_bands=FFT_BANDS,
        db_floor=DB_FLOOR,
        min_freq=36.0,
        max_freq=10000.0,
    ):
        self.num_bars = num_bars
        self.sample_rate = sample_rate
        self.fft_bands = fft_bands
        self.db_floor = db_floor
        self.min_freq = min_freq
        self.max_freq = min(max_freq, sample_rate * 0.48)
        self.bin_hz = (sample_rate / 2.0) / fft_bands

        self._bar_specs = self._build_bar_specs()
        self._bass_bins = self._freq_range_to_bins(38.0, 145.0)
        self._mid_bins = self._freq_range_to_bins(160.0, 1400.0)
        self._high_bins = self._freq_range_to_bins(2200.0, min(9500.0, self.max_freq))
        self._beat_bins = self._freq_range_to_bins(35.0, 220.0)

        self._prev_lin = None
        self._bass_history = deque(maxlen=90)
        self._flux_history = deque(maxlen=90)
        self._beat_times = deque(maxlen=12)
        self._last_beat_time = 0.0
        self.last_frame_time = 0.0

        self.target_bars = [0.0] * num_bars
        self.bars = [0.0] * num_bars
        self.peaks = [0.0] * num_bars
        self._peak_hold = [0.0] * num_bars

        self.beat_pulse = 0.0
        self.beat_count = 0
        self.bass = 0.0
        self.mids = 0.0
        self.highs = 0.0
        self.level = 0.0
        self.bpm = None
        self.phase = 0.0
        self._fallback_time = 0.0

    def _freq_range_to_bins(self, f_low, f_high):
        start = max(1, int(math.floor(f_low / self.bin_hz)))
        end = min(self.fft_bands - 1, int(math.ceil(f_high / self.bin_hz)))
        if end < start:
            end = start
        return range(start, end + 1)

    def _build_bar_specs(self):
        specs = []
        ratio = self.max_freq / self.min_freq
        for i in range(self.num_bars):
            t0 = i / self.num_bars
            t1 = (i + 1) / self.num_bars
            f0 = self.min_freq * (ratio ** t0)
            f1 = self.min_freq * (ratio ** t1)
            b0 = max(1.0, f0 / self.bin_hz)
            b1 = max(b0 + 0.001, f1 / self.bin_hz)
            b0 = min(self.fft_bands - 1.0, b0)
            b1 = min(self.fft_bands - 1.0, b1)
            # Gentle tilt so warm highs/hi-hats stay balanced next to lo-fi kicks
            tilt = _lerp(0.92, 1.48, t0 ** 0.85)
            specs.append((b0, b1, tilt))
        return specs

    def _db_to_norm(self, db_val):
        if db_val <= self.db_floor:
            return 0.0
        norm = (db_val - self.db_floor) / (-self.db_floor)
        return _clamp(norm) ** 1.35

    def _sample_bar(self, lin, b0, b1):
        i0 = int(math.floor(b0))
        i1 = int(math.ceil(b1))
        if i1 <= i0 + 1 and (b1 - b0) < 1.25:
            # Smooth linear interpolation for narrow low-frequency bars
            center = (b0 + b1) * 0.5
            lo = max(0, min(len(lin) - 1, int(math.floor(center))))
            hi = max(0, min(len(lin) - 1, lo + 1))
            frac = center - math.floor(center)
            return _lerp(lin[lo], lin[hi], frac)
        lo = max(0, min(len(lin) - 1, i0))
        hi = max(lo + 1, min(len(lin), i1))
        window = lin[lo:hi]
        if not window:
            return 0.0
        peak = max(window)
        avg = sum(window) / len(window)
        return peak * 0.65 + avg * 0.35

    def _estimate_bpm(self):
        if len(self._beat_times) < 3:
            return None
        intervals = [
            self._beat_times[i] - self._beat_times[i - 1]
            for i in range(1, len(self._beat_times))
        ]
        valid = [dt for dt in intervals if 0.25 <= dt <= 1.8]
        if len(valid) < 2:
            return None
        valid.sort()
        median = valid[len(valid) // 2]
        bpm = 60.0 / median
        while bpm < 60.0:
            bpm *= 2.0
        while bpm > 175.0:
            bpm *= 0.5
        return round(bpm)

    def update_from_db(self, magnitudes_db, now=None):
        """Process one frame of dB spectrum magnitudes from GStreamer."""
        if not magnitudes_db:
            return False
        if now is None:
            now = time.monotonic()

        n = len(magnitudes_db)
        lin = [self._db_to_norm(v) for v in magnitudes_db]

        # Recompute bar values with gentle tilt and soft ceiling
        for idx, (b0, b1, tilt) in enumerate(self._bar_specs):
            scale = n / self.fft_bands
            val = self._sample_bar(lin, b0 * scale, b1 * scale) * tilt
            self.target_bars[idx] = _clamp(val * 1.15)

        def _band_avg(bins):
            vals = [lin[i] for i in bins if i < n]
            return sum(vals) / len(vals) if vals else 0.0

        bass_raw = _band_avg(self._bass_bins)
        mids_raw = _band_avg(self._mid_bins)
        highs_raw = _band_avg(self._high_bins)
        level_raw = _clamp(bass_raw * 0.5 + mids_raw * 0.35 + highs_raw * 0.15)

        self.bass = _lerp(self.bass, bass_raw, 0.55)
        self.mids = _lerp(self.mids, mids_raw, 0.50)
        self.highs = _lerp(self.highs, highs_raw, 0.50)
        self.level = _lerp(self.level, level_raw, 0.45)

        # Positive spectral flux on bass & low-mids for beat/onset detection
        flux = 0.0
        if self._prev_lin is not None and len(self._prev_lin) == n:
            for i in self._beat_bins:
                if i < n:
                    diff = lin[i] - self._prev_lin[i]
                    if diff > 0.0:
                        flux += diff
            flux /= max(1, len(self._beat_bins))
        self._prev_lin = lin

        beat_triggered = False
        if len(self._flux_history) >= 6 and len(self._bass_history) >= 6:
            mean_flux = sum(self._flux_history) / len(self._flux_history)
            var_flux = sum((x - mean_flux) ** 2 for x in self._flux_history) / len(self._flux_history)
            std_flux = math.sqrt(var_flux)
            mean_bass = sum(self._bass_history) / len(self._bass_history)

            threshold = mean_flux + 1.35 * max(std_flux, 0.014)
            cooldown_ok = (now - self._last_beat_time) >= 0.20
            energy_ok = bass_raw >= 0.14 and bass_raw >= mean_bass * 1.10

            if cooldown_ok and energy_ok and flux > threshold:
                strength = (flux - mean_flux) / max(std_flux * 2.4, 0.06)
                strength = _clamp(strength, 0.58, 1.0)
                self.beat_pulse = max(self.beat_pulse, strength)
                self.beat_count += 1
                self._last_beat_time = now
                self._beat_times.append(now)
                self.bpm = self._estimate_bpm()
                beat_triggered = True

        self._bass_history.append(bass_raw)
        self._flux_history.append(flux)
        self.last_frame_time = now
        return beat_triggered

    def step_fallback(self, dt, playing):
        """Gentle ambient lo-fi groove used ONLY when no audio monitor is reachable."""
        if not playing:
            self.target_bars = [0.0] * self.num_bars
            self.bass *= 0.88
            self.mids *= 0.88
            self.highs *= 0.88
            self.level *= 0.88
            self.bpm = None
            return

        # Cozy ~84 BPM groove (0.714s per beat)
        beat_period = 60.0 / 84.0
        prev_time = self._fallback_time
        self._fallback_time += dt
        t = self._fallback_time
        beat_pos = (t % beat_period) / beat_period
        kick = math.exp(-beat_pos * 6.8)
        snare_pos = ((t + beat_period * 0.5) % beat_period) / beat_period
        snare = math.exp(-snare_pos * 9.5) * 0.65

        if int(t / beat_period) > int(prev_time / beat_period):
            self.beat_pulse = max(self.beat_pulse, 0.85)
            self.beat_count += 1

        self.bass = _lerp(self.bass, 0.18 + kick * 0.55, 0.35)
        self.mids = _lerp(self.mids, 0.14 + snare * 0.42, 0.32)
        self.highs = _lerp(self.highs, 0.10 + 0.12 * (0.5 + 0.5 * math.sin(t * 5.2)), 0.30)
        self.level = _clamp(self.bass * 0.5 + self.mids * 0.35 + self.highs * 0.15)
        self.bpm = 84

        for i in range(self.num_bars):
            pos = i / max(1, self.num_bars - 1)
            low_shape = math.exp(-((pos - 0.16) / 0.22) ** 2) * kick * 0.86
            mid_shape = math.exp(-((pos - 0.50) / 0.26) ** 2) * (0.22 + snare * 0.52)
            hi_shape = math.exp(-((pos - 0.82) / 0.20) ** 2) * (0.16 + 0.16 * math.sin(t * 4.1 + i * 0.7))
            shimmer = 0.04 * (0.5 + 0.5 * math.sin(t * 2.6 + i * 0.45))
            self.target_bars[i] = _clamp(low_shape + mid_shape + hi_shape + shimmer)

    def step_animation(self, dt=0.033, now=None):
        """Smoothly animate bars, floating peak dots, and beat pulse each UI frame."""
        if now is None:
            now = time.monotonic()

        self.phase += dt
        if self.last_frame_time > 0.0 and (now - self.last_frame_time) > 0.40:
            # Audio stream went quiet / disconnected; relax smoothly
            decay_t = _clamp(dt * 4.5)
            for i in range(self.num_bars):
                self.target_bars[i] *= (1.0 - decay_t)
            self.bass *= (1.0 - decay_t)
            self.mids *= (1.0 - decay_t)
            self.highs *= (1.0 - decay_t)
            self.level *= (1.0 - decay_t)

        attack = _clamp(dt * 19.0)
        release = _clamp(dt * 6.8)
        for i in range(self.num_bars):
            target = self.target_bars[i]
            curr = self.bars[i]
            if target >= curr:
                curr = _lerp(curr, target, attack)
            else:
                curr = _lerp(curr, target, release)
            self.bars[i] = curr

            if curr >= self.peaks[i]:
                self.peaks[i] = curr
                self._peak_hold[i] = 0.24
            elif self._peak_hold[i] > 0.0:
                self._peak_hold[i] = max(0.0, self._peak_hold[i] - dt)
            else:
                self.peaks[i] = max(curr, self.peaks[i] - dt * 0.52)

        pulse_decay = math.exp(-dt * 6.2)
        self.beat_pulse *= pulse_decay
        if self.beat_pulse < 0.004:
            self.beat_pulse = 0.0

    def reset_bpm_if_stale(self, now=None):
        if now is None:
            now = time.monotonic()
        if self._last_beat_time > 0.0 and (now - self._last_beat_time) > 3.5:
            self.bpm = None


class AudioBeatMonitor:
    """Captures system output audio (monitor/sink loopback only) via GStreamer."""

    def __init__(self, analyzer):
        self.analyzer = analyzer
        self.pipeline = None
        self.bus = None
        self._bus_watch_id = None
        self._retry_source_id = None
        self._probe_source_id = None
        self._candidates = []
        self._candidate_idx = 0
        self._got_spectrum = False
        self._playing_hint = False
        self._closed = False

        self.mode = "idle"  # "live", "connecting", "fallback"
        self.backend_name = ""
        self.status_message = "Initializing audio monitor…"

    def set_playing(self, playing):
        self._playing_hint = bool(playing)
        if playing and self.mode == "fallback" and not self._retry_source_id and GST_AVAILABLE:
            self._schedule_retry(8)

    def start(self):
        if self._closed:
            return
        if not GST_AVAILABLE:
            self._enter_fallback("GStreamer Python bindings not installed")
            return
        try:
            Gst.init(None)
        except Exception as exc:
            self._enter_fallback(f"GStreamer init failed: {exc}")
            return

        if not Gst.ElementFactory.find("spectrum"):
            self._enter_fallback("Install gstreamer1.0-plugins-good for live beat sync")
            return

        self._candidates = self._build_candidates()
        if not self._candidates:
            self._enter_fallback("No system audio monitor source available")
            return

        self._candidate_idx = 0
        self._try_current_candidate()

    def _build_candidates(self):
        """Build sink-monitor-only capture backends (never touches the microphone)."""
        candidates = []

        if Gst.ElementFactory.find("pulsesrc"):
            pactl_monitor = _discover_pactl_monitor()
            if pactl_monitor:
                candidates.append(("PulseAudio monitor", "pulsesrc", {"device": pactl_monitor}))

            gst_monitor = _discover_gst_monitor()
            if gst_monitor and gst_monitor != pactl_monitor:
                candidates.append(("System output monitor", "pulsesrc", {"device": gst_monitor}))

        if Gst.ElementFactory.find("pipewiresrc"):
            pw_sink = _discover_pipewire_default_sink()
            if pw_sink:
                candidates.append(
                    (
                        "PipeWire sink",
                        "pipewiresrc",
                        {
                            "target-object": pw_sink,
                            "stream-properties": "properties,stream.capture.sink=true",
                        },
                    )
                )
            candidates.append(
                (
                    "PipeWire sink",
                    "pipewiresrc",
                    {
                        "stream-properties": "properties,stream.capture.sink=true",
                    },
                )
            )

        return candidates

    def _teardown_pipeline(self):
        if self._probe_source_id:
            GLib.source_remove(self._probe_source_id)
            self._probe_source_id = None
        if self.bus and self._bus_watch_id:
            try:
                self.bus.remove_signal_watch()
            except Exception:
                pass
            try:
                self.bus.disconnect(self._bus_watch_id)
            except Exception:
                pass
            self._bus_watch_id = None
        if self.pipeline:
            try:
                self.pipeline.set_state(Gst.State.NULL)
            except Exception:
                pass
            self.pipeline = None
        self.bus = None

    def _try_current_candidate(self):
        self._teardown_pipeline()
        if self._closed:
            return
        if self._candidate_idx >= len(self._candidates):
            self._enter_fallback("Could not connect to PipeWire or PulseAudio monitor")
            self._schedule_retry(12)
            return

        label, factory_name, props = self._candidates[self._candidate_idx]
        self.mode = "connecting"
        self.backend_name = label
        self.status_message = f"Connecting to {label}…"
        self._got_spectrum = False

        try:
            pipeline = Gst.Pipeline.new("lofiglow-beat-monitor")
            src = Gst.ElementFactory.make(factory_name, "src")
            queue = Gst.ElementFactory.make("queue", "queue")
            convert = Gst.ElementFactory.make("audioconvert", "convert")
            resample = Gst.ElementFactory.make("audioresample", "resample")
            capsfilter = Gst.ElementFactory.make("capsfilter", "caps")
            spectrum = Gst.ElementFactory.make("spectrum", "spectrum")
            sink = Gst.ElementFactory.make("fakesink", "sink")

            elements = [src, queue, convert, resample, capsfilter, spectrum, sink]
            if any(el is None for el in elements):
                self._candidate_idx += 1
                self._try_current_candidate()
                return

            for key, value in props.items():
                if key == "stream-properties":
                    st = Gst.Structure.new_from_string(value)
                    src.set_property(key, st)
                else:
                    src.set_property(key, value)

            queue.set_property("leaky", 2)  # downstream
            queue.set_property("max-size-buffers", 4)
            capsfilter.set_property(
                "caps",
                Gst.Caps.from_string(f"audio/x-raw,rate={SAMPLE_RATE},channels=1"),
            )
            spectrum.set_property("bands", FFT_BANDS)
            spectrum.set_property("threshold", int(DB_FLOOR))
            spectrum.set_property("interval", SPECTRUM_INTERVAL_NS)
            spectrum.set_property("post-messages", True)
            spectrum.set_property("message-magnitude", True)
            spectrum.set_property("message-phase", False)
            sink.set_property("sync", False)
            sink.set_property("async", False)

            for el in elements:
                pipeline.add(el)
            for a, b in zip(elements, elements[1:]):
                if not a.link(b):
                    raise RuntimeError(f"Failed linking {a.get_name()} to {b.get_name()}")

            bus = pipeline.get_bus()
            bus.add_signal_watch()
            self._bus_watch_id = bus.connect("message", self._on_bus_message)
            self.pipeline = pipeline
            self.bus = bus

            state_ret = pipeline.set_state(Gst.State.PLAYING)
            if state_ret == Gst.StateChangeReturn.FAILURE:
                self._candidate_idx += 1
                self._try_current_candidate()
                return

            # Give the backend a short window to verify it stays alive / starts streaming
            self._probe_source_id = GLib.timeout_add(3000, self._check_candidate_health)
        except Exception:
            self._candidate_idx += 1
            self._try_current_candidate()

    def _check_candidate_health(self):
        self._probe_source_id = None
        if self._closed or not self.pipeline:
            return False
        if self._got_spectrum:
            return False
        _, state, _ = self.pipeline.get_state(0)
        if state == Gst.State.PLAYING:
            # Connected cleanly; waiting for audio output to begin
            self.mode = "live"
            self.status_message = f"Listening via {self.backend_name}"
            return False
        self._candidate_idx += 1
        self._try_current_candidate()
        return False

    def _on_bus_message(self, _bus, message):
        if self._closed:
            return
        mtype = message.type
        if mtype == Gst.MessageType.ELEMENT:
            struct = message.get_structure()
            if struct and struct.get_name() == "spectrum":
                mags = parse_spectrum_magnitudes(struct)
                if mags:
                    if not self._got_spectrum:
                        self._got_spectrum = True
                        self.mode = "live"
                        self.status_message = f"Live beats via {self.backend_name}"
                    self.analyzer.update_from_db(mags)
        elif mtype == Gst.MessageType.ERROR:
            self._candidate_idx += 1
            self._try_current_candidate()
        elif mtype == Gst.MessageType.EOS:
            self._candidate_idx += 1
            self._try_current_candidate()

    def _enter_fallback(self, reason):
        self._teardown_pipeline()
        self.mode = "fallback"
        self.backend_name = "Ambient pulse"
        self.status_message = f"{reason} — using ambient MPRIS pulse"

    def _schedule_retry(self, delay_seconds):
        if self._retry_source_id or self._closed:
            return
        self._retry_source_id = GLib.timeout_add_seconds(delay_seconds, self._on_retry)

    def _on_retry(self):
        self._retry_source_id = None
        if self._closed or self.mode == "live":
            return False
        self.start()
        return False

    def stop(self):
        self._closed = True
        if self._retry_source_id:
            GLib.source_remove(self._retry_source_id)
            self._retry_source_id = None
        self._teardown_pipeline()


class BeatVisualizer(Gtk.DrawingArea):
    """Beat-reactive Cairo visualizer led by a classic iTunes-style light show."""

    MODES = ("itunes", "bars", "wave", "dots")
    MODE_LABELS = {
        "itunes": "iTunes",
        "bars": "Bars",
        "wave": "Wave",
        "dots": "Dots",
    }

    def __init__(
        self,
        analyzer,
        monitor=None,
        on_mode_changed=None,
        on_toggle_fullscreen=None,
        fullscreen=False,
    ):
        super().__init__()
        self.analyzer = analyzer
        self.monitor = monitor
        self.on_mode_changed = on_mode_changed
        self.on_toggle_fullscreen = on_toggle_fullscreen
        self.fullscreen = fullscreen
        self.mode_index = 0
        self.playing = False
        self._last_tick = time.monotonic()
        self._frame_dt = 1.0 / 60.0

        self._trail_surface = None
        self._prev_surface = None
        self._glow_sprite = None
        self._orb_sprite = None
        self._trail_w = 0
        self._trail_h = 0
        self._particles = None
        self._rings = None
        self._last_beat_count = 0
        self._hue_offset = 0.08  # start warm amber/gold and drift smoothly

        self.set_size_request(-1, -1 if fullscreen else 108)
        self.set_hexpand(True)
        self.set_vexpand(fullscreen)
        self.add_events(Gdk.EventMask.BUTTON_PRESS_MASK)
        self.set_tooltip_text(
            "Double-click to exit fullscreen"
            if fullscreen
            else "Click to switch style · Double-click for fullscreen"
        )
        self.connect("draw", self._on_draw)
        self.connect("button-press-event", self._on_click)

    def _ensure_itunes_state(self):
        if self._particles is None:
            rng = random.Random(42)
            # 3D warp starfield particles: [x, y, z, prev_z, hue_shift, size]
            self._particles = [
                [
                    rng.uniform(-1.1, 1.1),
                    rng.uniform(-0.85, 0.85),
                    rng.uniform(0.12, 1.6),
                    1.6,
                    rng.uniform(-0.18, 0.18),
                    rng.uniform(0.7, 2.1),
                ]
                for _ in range(72)
            ]
        if self._rings is None:
            self._rings = []
        if not hasattr(self, "_hue_offset"):
            self._hue_offset = 0.08
        if not hasattr(self, "_last_beat_count"):
            self._last_beat_count = 0
        if not hasattr(self, "_trail_surface"):
            self._trail_surface = None
            self._trail_w = 0
            self._trail_h = 0
        if not hasattr(self, "_prev_surface"):
            self._prev_surface = None
        if not hasattr(self, "_glow_sprite"):
            self._glow_sprite = None
        if not hasattr(self, "_orb_sprite"):
            self._orb_sprite = None
        if not hasattr(self, "_frame_dt"):
            self._frame_dt = 1.0 / 60.0

    def _get_glow_sprites(self):
        """Bake reusable A8 radial glow sprites once (15x faster than RadialGradient fills)."""
        if self._glow_sprite is None:
            spr = cairo.ImageSurface(cairo.FORMAT_A8, 128, 128)
            scr = cairo.Context(spr)
            g = cairo.RadialGradient(64, 64, 1, 64, 64, 64)
            g.add_color_stop_rgba(0.0, 1, 1, 1, 1.0)
            g.add_color_stop_rgba(0.45, 1, 1, 1, 0.34)
            g.add_color_stop_rgba(0.75, 1, 1, 1, 0.10)
            g.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
            scr.set_source(g)
            scr.rectangle(0, 0, 128, 128)
            scr.fill()
            self._glow_sprite = spr
        if self._orb_sprite is None:
            ospr = cairo.ImageSurface(cairo.FORMAT_A8, 128, 128)
            ocr = cairo.Context(ospr)
            og = cairo.RadialGradient(64, 64, 1, 64, 64, 64)
            og.add_color_stop_rgba(0.0, 1, 1, 1, 1.0)
            og.add_color_stop_rgba(0.24, 1, 1, 1, 0.72)
            og.add_color_stop_rgba(0.58, 1, 1, 1, 0.24)
            og.add_color_stop_rgba(1.0, 1, 1, 1, 0.0)
            ocr.set_source(og)
            ocr.rectangle(0, 0, 128, 128)
            ocr.fill()
            self._orb_sprite = ospr
        return self._glow_sprite, self._orb_sprite

    def reset_trails(self):
        self._trail_surface = None
        self._prev_surface = None
        self._trail_w = 0
        self._trail_h = 0

    @property
    def visual_mode(self):
        return self.MODES[self.mode_index]

    def set_mode_index(self, index):
        self.mode_index = index % len(self.MODES)
        if self.visual_mode == "itunes":
            self.reset_trails()
        self.queue_draw()

    def cycle_mode(self):
        self.mode_index = (self.mode_index + 1) % len(self.MODES)
        if self.visual_mode == "itunes":
            self.reset_trails()
        if self.on_mode_changed:
            self.on_mode_changed(self.visual_mode)
        self.queue_draw()

    def _on_click(self, _widget, event):
        if event.type == Gdk.EventType._2BUTTON_PRESS and self.on_toggle_fullscreen:
            self.on_toggle_fullscreen()
            return True
        if event.type == Gdk.EventType.BUTTON_PRESS and not self.fullscreen:
            self.cycle_mode()
            return True
        return False

    def step_particles(self, dt):
        """Advance classic iTunes hue drift, shockwave rings, and warp stars."""
        self._ensure_itunes_state()
        beat = self.analyzer.beat_pulse
        bass = self.analyzer.bass
        level = self.analyzer.level

        # Hue drifts slowly like nostalgic iTunes, nudged forward on beats
        self._hue_offset = (self._hue_offset + dt * (0.045 + level * 0.09 + beat * 0.14)) % 1.0

        # Spawn expanding shockwave ring on every fresh detected beat
        if self.analyzer.beat_count > self._last_beat_count:
            self._last_beat_count = self.analyzer.beat_count
            self._rings.append(
                {
                    "r": 0.06,
                    "alpha": 0.85,
                    "hue": (self._hue_offset + 0.06) % 1.0,
                    "speed": 0.42 + beat * 0.38,
                }
            )
            if len(self._rings) > 8:
                self._rings = self._rings[-8:]

        alive_rings = []
        for ring in self._rings:
            ring["r"] += dt * ring["speed"]
            ring["alpha"] -= dt * 0.72
            if ring["alpha"] > 0.02 and ring["r"] < 1.35:
                alive_rings.append(ring)
        self._rings = alive_rings

        # Advance 3D warp starfield particles toward the viewer
        speed = 0.24 + bass * 0.55 + beat * 1.15 + level * 0.25
        for p in self._particles:
            p[3] = p[2]
            p[2] -= dt * speed
            if p[2] <= 0.06:
                angle = random.random() * math.tau
                dist = random.uniform(0.18, 1.15)
                p[0] = math.cos(angle) * dist
                p[1] = math.sin(angle) * dist * 0.72
                p[2] = random.uniform(1.15, 1.65)
                p[3] = p[2]
                p[4] = random.uniform(-0.18, 0.18)
                p[5] = random.uniform(0.75, 2.2)

    def step(self, dt, now=None, advance_analyzer=True):
        """Advance visualizer state by exact frame-clock delta `dt`."""
        dt = _clamp(dt, 0.001, 0.05)
        self._frame_dt = dt
        if now is None:
            now = time.monotonic()
        if advance_analyzer:
            if self.monitor and self.monitor.mode == "fallback":
                self.analyzer.step_fallback(dt, self.playing)
            self.analyzer.step_animation(dt, now)
            self.analyzer.reset_bpm_if_stale(now)
        self.step_particles(dt)
        self.queue_draw()

    def tick(self, advance_analyzer=True):
        now = time.monotonic()
        dt = _clamp(now - self._last_tick, 0.004, 0.05)
        self._last_tick = now
        self.step(dt, now=now, advance_analyzer=advance_analyzer)
        return True

    def _on_draw(self, _widget, cr):
        w = self.get_allocated_width()
        h = self.get_allocated_height()
        if w <= 8 or h <= 8:
            return False

        self.draw_to_context(cr, w, h)
        return False

    def draw_to_context(self, cr, w, h):
        """Render the current visualizer frame to any Cairo context."""
        cr.set_antialias(cairo.ANTIALIAS_BEST)

        if self.visual_mode == "itunes":
            self._draw_itunes(cr, w, h, self.analyzer.beat_pulse)
            return

        if getattr(self, "fullscreen", False):
            # Deep dark theater canvas in fullscreen for non-iTunes modes too
            bg = cairo.RadialGradient(w * 0.5, h * 0.5, 10, w * 0.5, h * 0.5, max(w, h) * 0.72)
            bg.add_color_stop_rgb(0.0, 0.095, 0.112, 0.108)
            bg.add_color_stop_rgb(1.0, 0.032, 0.038, 0.042)
            cr.set_source(bg)
            cr.rectangle(0, 0, w, h)
            cr.fill()

        beat = self.analyzer.beat_pulse
        level = self.analyzer.level
        baseline_y = h * 0.74 if self.visual_mode == "bars" else h * 0.50

        # Soft elliptical beat-reactive amber glow (stays comfortably inside bounds)
        if beat > 0.01 or level > 0.03:
            glow_alpha = _clamp(0.05 + beat * 0.16 + level * 0.07, 0.0, 0.26)
            cr.save()
            cr.translate(w * 0.5, baseline_y)
            cr.scale(w * 0.44, max(h * 0.52, 24.0))
            grad = cairo.RadialGradient(0, 0, 0.04, 0, 0, 1.0)
            grad.add_color_stop_rgba(0.0, COL_AMBER[0], COL_AMBER[1], COL_AMBER[2], glow_alpha)
            grad.add_color_stop_rgba(0.50, COL_SAGE[0], COL_SAGE[1], COL_SAGE[2], glow_alpha * 0.28)
            grad.add_color_stop_rgba(1.0, COL_AMBER[0], COL_AMBER[1], COL_AMBER[2], 0.0)
            cr.set_source(grad)
            cr.arc(0, 0, 1.0, 0, math.tau)
            cr.fill()
            cr.restore()

        if self.visual_mode == "bars":
            self._draw_bars(cr, w, h, baseline_y, beat)
        elif self.visual_mode == "wave":
            self._draw_wave(cr, w, h, h * 0.50, beat)
        else:
            self._draw_dots(cr, w, h, h * 0.80, beat)

    def _hsv(self, h, s=0.82, v=1.0):
        return colorsys.hsv_to_rgb(h % 1.0, _clamp(s), _clamp(v))

    def _ensure_trail_surface(self, w, h):
        # Cap internal feedback buffer to 640px wide (RGB24) for silky locked 60 FPS
        max_w = 640
        if w > max_w:
            scale = max_w / w
            tw = max_w
            th = max(32, int(round(h * scale)))
        else:
            tw = max(32, int(round(w)))
            th = max(32, int(round(h)))
        if (
            self._trail_surface is None
            or self._prev_surface is None
            or self._trail_w != tw
            or self._trail_h != th
        ):
            self._trail_surface = cairo.ImageSurface(cairo.FORMAT_RGB24, tw, th)
            self._prev_surface = cairo.ImageSurface(cairo.FORMAT_RGB24, tw, th)
            self._trail_w = tw
            self._trail_h = th
            tcr = cairo.Context(self._trail_surface)
            tcr.set_source_rgb(0.022, 0.020, 0.040)
            tcr.rectangle(0, 0, tw, th)
            tcr.fill()
        return self._trail_surface, self._prev_surface, tw, th

    def _draw_itunes(self, cr, w, h, beat):
        """Classic old iTunes visualizer: swirling feedback trails, glowing ribbons, radial burst & warp stars."""
        self._ensure_itunes_state()
        surf, prev_copy, tw, th = self._ensure_trail_surface(w, h)
        glow_spr, orb_spr = self._get_glow_sprites()
        cx, cy = tw * 0.5, th * 0.5
        min_dim = min(tw, th)
        phase = self.analyzer.phase
        bass = self.analyzer.bass
        mids = self.analyzer.mids
        highs = self.analyzer.highs
        level = self.analyzer.level
        bars = self.analyzer.bars
        n_bars = len(bars)

        # Frame-rate independent motion factor (normalized to classic 30 Hz feel)
        dt_scale = _clamp(self._frame_dt * 30.0, 0.12, 2.0)

        # 1. Reuse ping-pong surface for feedback transform (zoom-out tunnel + subtle swirl)
        pcr = cairo.Context(prev_copy)
        pcr.set_operator(cairo.OPERATOR_SOURCE)
        pcr.set_source_surface(surf, 0, 0)
        pcr.paint()

        tcr = cairo.Context(surf)
        tcr.set_antialias(cairo.ANTIALIAS_FAST)

        zoom = 1.0 + (0.012 + beat * 0.022 + bass * 0.009) * dt_scale
        swirl = (
            math.sin(phase * 0.28) * 0.0045
            + beat * 0.004 * (1.0 if math.sin(phase * 0.7) >= 0 else -1.0)
        ) * dt_scale
        tcr.save()
        tcr.set_operator(cairo.OPERATOR_SOURCE)
        tcr.translate(cx, cy)
        tcr.rotate(swirl)
        tcr.scale(zoom, zoom)
        tcr.translate(-cx, -cy)
        fpat = cairo.SurfacePattern(prev_copy)
        fpat.set_filter(cairo.FILTER_BILINEAR)
        tcr.set_source(fpat)
        tcr.paint()
        tcr.restore()

        # Frame-rate independent dark veil (preserves identical lush trail decay at 60/120 Hz)
        keep_30 = _clamp(0.73 + level * 0.06 - (0.04 if level < 0.05 else 0.0), 0.62, 0.80)
        fade_alpha = 1.0 - (keep_30 ** dt_scale)
        tcr.set_operator(cairo.OPERATOR_OVER)
        tcr.set_source_rgba(0.020, 0.018, 0.036, fade_alpha)
        tcr.rectangle(0, 0, tw, th)
        tcr.fill()

        # Switch to additive glow blending just like classic OpenGL iTunes visualizer
        tcr.save()
        tcr.set_operator(cairo.OPERATOR_ADD)

        h1 = self._hue_offset
        h2 = (h1 + 0.14 + mids * 0.06) % 1.0
        h3 = (h1 + 0.52 + highs * 0.08) % 1.0
        c1 = self._hsv(h1, 0.88, 1.0)
        c2 = self._hsv(h2, 0.85, 1.0)
        c3 = self._hsv(h3, 0.86, 1.0)

        # 2. Soft drifting nebula clouds via pre-baked A8 glow sprite (scaled for 60 Hz)
        for ox, oy, rad_f, col, alpha_f in (
            (math.sin(phase * 0.35) * tw * 0.22, math.cos(phase * 0.27) * th * 0.18, 0.52, c1, (0.09 + beat * 0.11) * dt_scale),
            (math.cos(phase * 0.31) * tw * 0.24, math.sin(phase * 0.41) * th * 0.16, 0.46, c3, (0.08 + mids * 0.10) * dt_scale),
        ):
            r = max(12.0, min_dim * rad_f * (1.0 + bass * 0.22))
            sc = r / 64.0
            tcr.save()
            tcr.translate(cx + ox, cy + oy)
            tcr.scale(sc, sc)
            tcr.set_source_rgba(col[0], col[1], col[2], alpha_f)
            tcr.mask_surface(glow_spr, -64, -64)
            tcr.restore()

        # 3. 3D Warp starfield streaks accelerating on every beat
        fov = min_dim * 0.56
        for p in self._particles:
            px, py, pz, prev_z, h_shift, sz = p
            sx = cx + (px / pz) * fov * 1.15
            sy = cy + (py / pz) * fov
            ox = cx + (px / max(0.06, prev_z)) * fov * 1.15
            oy = cy + (py / max(0.06, prev_z)) * fov
            if not (-20 <= sx <= tw + 20 and -20 <= sy <= th + 20):
                continue
            depth_alpha = _clamp((1.65 - pz) / 1.45, 0.08, 0.95)
            pcol = self._hsv(h1 + h_shift, 0.62, 1.0)
            alpha = depth_alpha * (0.45 + beat * 0.42 + highs * 0.20)
            tcr.set_source_rgba(pcol[0], pcol[1], pcol[2], alpha)
            tcr.set_line_width(max(0.8, sz * depth_alpha * (1.0 + beat * 0.65)))
            tcr.move_to(ox, oy)
            tcr.line_to(sx, sy)
            tcr.stroke()
            # Bright star head
            tcr.set_source_rgba(1.0, 0.97, 0.92, alpha * 0.85)
            tcr.arc(sx, sy, max(0.7, sz * 0.55 * depth_alpha), 0, math.tau)
            tcr.fill()

        # 4. Expanding beat shockwave rings
        for ring in self._rings:
            rr = ring["r"] * min_dim * 0.72
            rcol = self._hsv(ring["hue"], 0.75, 1.0)
            tcr.set_source_rgba(rcol[0], rcol[1], rcol[2], ring["alpha"] * 0.52)
            tcr.set_line_width(2.0 + ring["alpha"] * 2.5)
            tcr.arc(cx, cy, rr, 0, math.tau)
            tcr.stroke()

        # 5. Radial classic iTunes spectrum mandala around the central orb
        base_r = min_dim * (0.17 + beat * 0.045 + bass * 0.03)
        spike_scale = min_dim * (0.28 + beat * 0.14)
        spokes = 64
        spin = phase * 0.16
        for i in range(spokes):
            # Mirror spectrum symmetrically so left/right form a hypnotic mandala
            m_idx = i if i < spokes // 2 else (spokes - 1 - i)
            bar_idx = int(m_idx / (spokes / 2) * (n_bars - 1))
            val = bars[min(n_bars - 1, bar_idx)]
            idle = 0.06 + 0.04 * math.sin(phase * 2.1 + i * 0.35)
            amp = max(val ** 0.82 if val > 0 else 0.0, idle)
            ang = spin + (i / spokes) * math.tau
            r0 = base_r * (0.95 + 0.05 * math.sin(phase * 3.0 + i * 0.5))
            r1 = r0 + amp * spike_scale

            x0, y0 = cx + math.cos(ang) * r0, cy + math.sin(ang) * r0
            x1, y1 = cx + math.cos(ang) * r1, cy + math.sin(ang) * r1

            scol = self._hsv(h1 + (m_idx / (spokes / 2)) * 0.48, 0.86, 1.0)
            tcr.set_source_rgba(scol[0], scol[1], scol[2], 0.30 + amp * 0.44)
            tcr.set_line_width(max(1.2, min_dim * 0.0072))
            tcr.set_line_cap(cairo.LINE_CAP_ROUND)
            tcr.move_to(x0, y0)
            tcr.line_to(x1, y1)
            tcr.stroke()

            # Bright glowing tip dot
            if amp > 0.16:
                tcr.set_source_rgba(1.0, 0.96, 0.90, _clamp(0.42 + amp * 0.5))
                tcr.arc(x1, y1, max(1.0, min_dim * 0.0045), 0, math.tau)
                tcr.fill()

        # 6. Three intertwined classic iTunes harmonic luminous ribbons
        ribbon_specs = (
            (1.0, 1.0, 0.0, c1, 0.95),
            (0.84, -1.25, 2.05, c2, 0.85),
            (0.68, 1.65, 4.10, c3, 0.78),
        )
        steps = 48
        max_rib_amp = th * (0.28 + beat * 0.12)
        for amp_mul, freq_mul, offset_p, col, alpha_mul in ribbon_specs:
            pts = []
            for i in range(steps):
                t = i / (steps - 1)
                x = t * tw
                env = math.sin(t * math.pi) ** 0.52
                b_i = min(n_bars - 1, int(t * n_bars))
                spec_v = bars[b_i]
                wave1 = math.sin(t * 7.5 * freq_mul + phase * 2.4 * freq_mul + offset_p)
                wave2 = math.sin(t * 14.0 - phase * 3.1 + offset_p * 0.7) * 0.42
                idle = 0.16 + 0.10 * math.sin(phase * 1.3 + offset_p)
                amp = (idle + spec_v * 0.78 + beat * 0.22) * amp_mul
                y = cy + (wave1 * 0.72 + wave2 * 0.28) * max_rib_amp * env * amp
                pts.append((x, y))

            def _trace():
                tcr.move_to(pts[0][0], pts[0][1])
                for i in range(1, len(pts)):
                    px, py = pts[i - 1]
                    nx, ny = pts[i]
                    mx, my = (px + nx) * 0.5, (py + ny) * 0.5
                    tcr.curve_to(px, py, mx, my, nx, ny)

            # Outer soft phosphor glow
            _trace()
            tcr.set_source_rgba(col[0], col[1], col[2], 0.18 * alpha_mul)
            tcr.set_line_width(max(5.0, min_dim * 0.028))
            tcr.stroke()

            # Saturated luminous ribbon
            _trace()
            tcr.set_source_rgba(col[0], col[1], col[2], 0.58 * alpha_mul)
            tcr.set_line_width(max(2.2, min_dim * 0.009))
            tcr.stroke()

            # Hot white-gold inner filament
            _trace()
            tcr.set_source_rgba(1.0, 0.96, 0.90, 0.76 * alpha_mul * (0.75 + beat * 0.25))
            tcr.set_line_width(max(0.9, min_dim * 0.0032))
            tcr.stroke()

        # 7. Central luminous blooming beat core orb via pre-baked sprite
        orb_r = max(14.0, min_dim * (0.14 + beat * 0.08 + bass * 0.04))
        tcr.save()
        tcr.translate(cx, cy)
        sc_outer = orb_r / 64.0
        tcr.scale(sc_outer, sc_outer)
        tcr.set_source_rgba(c2[0], c2[1], c2[2], _clamp((0.28 + beat * 0.28) * dt_scale))
        tcr.mask_surface(orb_spr, -64, -64)
        tcr.scale(0.48, 0.48)
        tcr.set_source_rgba(1.0, 0.97, 0.91, _clamp((0.46 + beat * 0.36) * dt_scale))
        tcr.mask_surface(orb_spr, -64, -64)
        tcr.restore()

        tcr.restore()  # end OPERATOR_ADD

        # Blit internal feedback surface onto the widget context (smooth fast scaling)
        cr.save()
        if not getattr(self, "fullscreen", False):
            # Cozy rounded corners inside LoFiGlow panel
            self._rounded_rect(cr, 0, 0, w, h, 12)
            cr.clip()
        else:
            cr.set_operator(cairo.OPERATOR_SOURCE)
        cr.scale(w / tw, h / th)
        pat = cairo.SurfacePattern(surf)
        pat.set_filter(cairo.FILTER_GOOD if w <= tw * 1.4 else cairo.FILTER_BILINEAR)
        cr.set_source(pat)
        cr.paint()
        cr.restore()

        # Subtle glass vignette border on compact inline view
        if not getattr(self, "fullscreen", False):
            self._rounded_rect(cr, 0.5, 0.5, w - 1, h - 1, 12)
            cr.set_source_rgba(0.95, 0.91, 0.82, 0.08 + beat * 0.08)
            cr.set_line_width(1.0)
            cr.stroke()

    def _rounded_rect(self, cr, x, y, w, h, r):
        if h <= 0 or w <= 0:
            return
        r = min(r, w * 0.5, h * 0.5)
        cr.new_sub_path()
        cr.arc(x + w - r, y + r, r, -math.pi / 2, 0)
        cr.arc(x + w - r, y + h - r, r, 0, math.pi / 2)
        cr.arc(x + r, y + h - r, r, math.pi / 2, math.pi)
        cr.arc(x + r, y + r, r, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def _draw_bars(self, cr, w, h, baseline_y, beat):
        bars = self.analyzer.bars
        peaks = self.analyzer.peaks
        n = len(bars)
        pad_x = 2.0
        usable_w = max(10.0, w - pad_x * 2)
        gap = max(2.5, min(5.0, usable_w * 0.008))
        bar_w = max(2.5, (usable_w - gap * (n - 1)) / n)
        max_bar_h = max(10.0, baseline_y - 9.0)
        refl_max_h = max(4.0, h - baseline_y - 4.0)

        # Quiet hairline horizon
        cr.set_source_rgba(COL_BASE[0], COL_BASE[1], COL_BASE[2], 0.85)
        cr.set_line_width(1.0)
        cr.move_to(pad_x, baseline_y + 0.5)
        cr.line_to(w - pad_x, baseline_y + 0.5)
        cr.stroke()

        phase = self.analyzer.phase
        for i, val in enumerate(bars):
            x = pad_x + i * (bar_w + gap)
            # Tiny idle breathing so silence feels calm and intentional
            idle = 0.045 + 0.020 * (0.5 + 0.5 * math.sin(phase * 1.4 + i * 0.35))
            expressive = (val ** 0.86) if val > 0.0 else 0.0
            amp = max(expressive, idle)
            # Slight punch across bars when a beat hits
            amp = _clamp(amp + beat * 0.09 * (1.0 - (i / max(1, n)) * 0.55))
            bh = max(3.0, amp * max_bar_h)
            y = baseline_y - bh

            # Color shifts from sage → amber → warm cream with energy & beat
            heat = _clamp(val * 1.05 + beat * 0.25)
            col = _lerp_rgb(COL_SAGE, COL_AMBER, heat)
            if heat > 0.72:
                col = _lerp_rgb(col, COL_CREAM, (heat - 0.72) / 0.28 * 0.55)

            bar_grad = cairo.LinearGradient(0, baseline_y, 0, y)
            alpha = 0.38 if val < 0.045 else _clamp(0.72 + val * 0.28)
            bar_grad.add_color_stop_rgba(0.0, COL_MUTED[0], COL_MUTED[1], COL_MUTED[2], alpha * 0.85)
            bar_grad.add_color_stop_rgba(0.45, col[0], col[1], col[2], alpha)
            bar_grad.add_color_stop_rgba(1.0, col[0], col[1], col[2], _clamp(alpha + 0.12))
            cr.set_source(bar_grad)
            self._rounded_rect(cr, x, y, bar_w, bh, bar_w * 0.48)
            cr.fill()

            # Soft reflection beneath baseline
            rh = max(1.5, min(refl_max_h, bh * 0.28))
            refl_grad = cairo.LinearGradient(0, baseline_y + 2, 0, baseline_y + 2 + rh)
            refl_grad.add_color_stop_rgba(0.0, col[0], col[1], col[2], 0.20 * _clamp(amp * 1.4, 0.25, 1.0))
            refl_grad.add_color_stop_rgba(1.0, col[0], col[1], col[2], 0.0)
            cr.set_source(refl_grad)
            self._rounded_rect(cr, x, baseline_y + 2, bar_w, rh, bar_w * 0.4)
            cr.fill()

            # Floating cream peak-hold dot
            pk = peaks[i]
            if pk > 0.12:
                py = max(3.0, baseline_y - pk * max_bar_h - 3.5)
                dot_alpha = _clamp(0.45 + beat * 0.45, 0.4, 0.92)
                pcol = _lerp_rgb(COL_AMBER, COL_CREAM, 0.55 + beat * 0.45)
                cr.set_source_rgba(pcol[0], pcol[1], pcol[2], dot_alpha)
                self._rounded_rect(cr, x, py, bar_w, 2.2, 1.1)
                cr.fill()

    def _draw_wave(self, cr, w, h, cy, beat):
        bars = self.analyzer.bars
        n = len(bars)
        pad_x = 4.0
        usable_w = max(10.0, w - pad_x * 2)
        max_amp = h * 0.45
        phase = self.analyzer.phase

        def _points(scale, freq_mult, flip):
            pts = []
            steps = n
            for i in range(steps):
                t = i / max(1, steps - 1)
                x = pad_x + t * usable_w
                # Taper ends smoothly so the wave floats cleanly inside the panel
                envelope = math.sin(t * math.pi) ** 0.65
                raw = (bars[i] ** 0.82) if bars[i] > 0.0 else 0.0
                ripple = 0.5 + 0.5 * math.sin(phase * 3.8 + t * freq_mult)
                idle = 0.06 + 0.04 * math.sin(phase * 1.8 + t * 7.0)
                amp = max(raw, idle) * (0.68 + 0.32 * ripple) * (1.0 + beat * 0.28)
                y = cy + flip * _clamp(amp, 0.0, 1.0) * max_amp * envelope * scale
                pts.append((x, y))
            return pts

        def _trace_smooth(pts):
            cr.move_to(pts[0][0], pts[0][1])
            for i in range(1, len(pts)):
                px, py = pts[i - 1]
                cx, cy_p = pts[i]
                mx = (px + cx) * 0.5
                my = (py + cy_p) * 0.5
                cr.curve_to(px, py, mx, my, cx, cy_p)

        top_pts = _points(1.0, 9.0, -1.0)
        bot_pts = _points(0.78, 9.0, 1.0)

        # Filled mirrored ribbon
        _trace_smooth(top_pts)
        for x, y in reversed(bot_pts):
            cr.line_to(x, y)
        cr.close_path()
        ribbon_grad = cairo.LinearGradient(0, cy - max_amp, 0, cy + max_amp)
        ribbon_grad.add_color_stop_rgba(0.0, COL_CREAM[0], COL_CREAM[1], COL_CREAM[2], 0.26 + beat * 0.14)
        ribbon_grad.add_color_stop_rgba(0.5, COL_AMBER[0], COL_AMBER[1], COL_AMBER[2], 0.18 + beat * 0.12)
        ribbon_grad.add_color_stop_rgba(1.0, COL_SAGE[0], COL_SAGE[1], COL_SAGE[2], 0.10)
        cr.set_source(ribbon_grad)
        cr.fill()

        # Subtle lower contour
        _trace_smooth(bot_pts)
        cr.set_source_rgba(COL_SAGE[0], COL_SAGE[1], COL_SAGE[2], 0.55 + beat * 0.25)
        cr.set_line_width(1.6)
        cr.stroke()

        # Primary upper glowing contour
        _trace_smooth(top_pts)
        col = _lerp_rgb(COL_AMBER, COL_CREAM, beat * 0.65)
        cr.set_source_rgba(col[0], col[1], col[2], 0.92)
        cr.set_line_width(2.2 + beat * 0.8)
        cr.stroke()

        # Thin center resting line
        cr.set_source_rgba(COL_BASE[0], COL_BASE[1], COL_BASE[2], 0.65)
        cr.set_line_width(1.0)
        cr.move_to(pad_x, cy)
        cr.line_to(w - pad_x, cy)
        cr.stroke()

    def _draw_dots(self, cr, w, h, baseline_y, beat):
        bars = self.analyzer.bars
        peaks = self.analyzer.peaks
        n = len(bars)
        pad_x = 4.0
        usable_w = max(10.0, w - pad_x * 2)
        rows = 8
        col_w = usable_w / n
        radius = max(1.6, min(3.2, min(col_w * 0.30, (baseline_y - 8.0) / (rows * 2.5))))
        row_step = max(radius * 2.4, (baseline_y - 10.0) / rows)

        for i, val in enumerate(bars):
            cx = pad_x + (i + 0.5) * col_w
            lit = int(round(_clamp(val + beat * 0.08) * rows))
            peak_row = int(round(_clamp(peaks[i]) * rows)) - 1
            for r in range(rows):
                cy = baseline_y - r * row_step
                if r < lit:
                    t = r / max(1, rows - 1)
                    col = _lerp_rgb(COL_SAGE, COL_AMBER, t)
                    if r >= rows - 2:
                        col = _lerp_rgb(col, COL_CREAM, 0.45 + beat * 0.45)
                    cr.set_source_rgba(col[0], col[1], col[2], 0.88)
                    dot_r = radius * (1.0 + (beat * 0.16 if r == lit - 1 else 0.0))
                elif r == peak_row and peaks[i] > 0.14:
                    cr.set_source_rgba(COL_CREAM[0], COL_CREAM[1], COL_CREAM[2], 0.68)
                    dot_r = radius * 0.88
                else:
                    cr.set_source_rgba(COL_BASE[0], COL_BASE[1], COL_BASE[2], 0.55)
                    dot_r = radius * 0.65
                cr.arc(cx, cy, dot_r, 0, math.tau)
                cr.fill()
