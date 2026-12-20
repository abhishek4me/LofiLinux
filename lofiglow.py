#!/usr/bin/env python3
"""LoFiGlow: a cozy desktop clock with an MPRIS now-playing display."""

import math
import os
import random
import sys
from datetime import datetime

import cairo
import gi

gi.require_version("Gdk", "3.0")
gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango


APP_DIR = os.path.dirname(os.path.abspath(__file__))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from visualizer import AudioBeatMonitor, BeatAnalyzer, BeatVisualizer, COL_AMBER, COL_CREAM  # noqa: E402

CSS = """
* { font-family: 'Inter', 'Noto Sans', sans-serif; }
window { background-color: #171b1a; color: #eee8d8; }
.eyebrow { color: #9ba18b; font-size: 11px; font-weight: bold; letter-spacing: 2px; }
.clock { color: #f3e9d2; font-size: 104px; font-weight: 800; }
.date { color: #b0b39e; font-size: 15px; }
.panel { background-color: #222825; border: 1px solid #343d36; border-radius: 18px; }
.track { color: #f3e9d2; font-size: 19px; font-weight: bold; }
.artist { color: #a8b19c; font-size: 14px; }
.status { color: #d2a76c; font-size: 10px; font-weight: bold; letter-spacing: 1.5px; }
.beat-pill {
    color: #b7bfa8;
    background-color: #2a322d;
    border: 1px solid #39443c;
    border-radius: 10px;
    padding: 2px 8px;
    font-size: 9px;
    font-weight: bold;
    letter-spacing: 1px;
}
.beat-pill-live { color: #d2a76c; border-color: #5b4d38; }
.mode-btn {
    color: #9ba18b;
    background-color: #28302b;
    border: 1px solid #364038;
    border-radius: 10px;
    padding: 2px 9px;
    font-size: 9px;
    font-weight: bold;
    letter-spacing: 0.8px;
    min-height: 0;
    min-width: 0;
}
.mode-btn:hover { color: #f3e9d2; border-color: #596356; background-color: #303933; }
.fs-window { background-color: #05050a; }
.fs-pill {
    color: rgba(243, 233, 210, 0.88);
    background-color: rgba(12, 13, 22, 0.56);
    border: 1px solid rgba(243, 233, 210, 0.16);
    border-radius: 14px;
    padding: 4px 11px;
    font-size: 10px;
    font-weight: bold;
    letter-spacing: 1px;
}
.fs-pill-live { color: #f0c27d; border-color: rgba(210, 167, 108, 0.42); }
.fs-btn {
    color: rgba(243, 233, 210, 0.88);
    background-color: rgba(12, 13, 22, 0.56);
    border: 1px solid rgba(243, 233, 210, 0.18);
    border-radius: 14px;
    padding: 4px 12px;
    font-size: 10px;
    font-weight: bold;
    letter-spacing: 0.9px;
    min-height: 0;
    min-width: 0;
}
.fs-btn:hover {
    color: #ffffff;
    background-color: rgba(34, 36, 54, 0.78);
    border-color: rgba(243, 233, 210, 0.42);
}
.fs-track { color: rgba(248, 242, 228, 0.92); font-size: 20px; font-weight: bold; }
.fs-artist { color: rgba(210, 206, 194, 0.74); font-size: 13px; }
.fs-hint { color: rgba(210, 206, 194, 0.48); font-size: 10px; letter-spacing: 0.8px; }
.divider { background-color: #2f3831; min-height: 1px; }
.hint { color: #788276; font-size: 11px; }
"""


def variant_value(connection, bus_name, property_name):
    """Read a single MPRIS property, returning its unpacked value."""
    result = connection.call_sync(
        bus_name,
        "/org/mpris/MediaPlayer2",
        "org.freedesktop.DBus.Properties",
        "Get",
        GLib.Variant("(ss)", ("org.mpris.MediaPlayer2.Player", property_name)),
        GLib.VariantType.new("(v)"),
        Gio.DBusCallFlags.NONE,
        800,
        None,
    )
    return result.get_child_value(0).get_variant()


def mpris_now_playing():
    """Return (status, title, artist) from the active MPRIS player, if any."""
    try:
        connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        response = connection.call_sync(
            "org.freedesktop.DBus",
            "/org/freedesktop/DBus",
            "org.freedesktop.DBus",
            "ListNames",
            None,
            GLib.VariantType.new("(as)"),
            Gio.DBusCallFlags.NONE,
            800,
            None,
        )
        names = response.get_child_value(0).unpack()
        players = sorted(n for n in names if n.startswith("org.mpris.MediaPlayer2."))
        discovered = []
        for name in players:
            try:
                status = variant_value(connection, name, "PlaybackStatus").unpack()
                metadata = variant_value(connection, name, "Metadata")
                title_v = metadata.lookup_value("xesam:title", GLib.VariantType.new("s"))
                artist_v = metadata.lookup_value("xesam:artist", GLib.VariantType.new("as"))
                title = title_v.unpack() if title_v else "Unknown track"
                artists = artist_v.unpack() if artist_v else []
                player_label = name[len("org.mpris.MediaPlayer2."):]
                artist = ", ".join(artists) if artists else player_label
                discovered.append((status, title, artist))
            except (GLib.Error, AttributeError, TypeError):
                continue
        return next((item for item in discovered if item[0] == "Playing"), discovered[0] if discovered else None)
    except GLib.Error:
        return None


class Vinyl(Gtk.DrawingArea):
    def __init__(self, analyzer=None):
        super().__init__()
        self.analyzer = analyzer
        self.set_size_request(92, 92)
        self.angle = 0.0
        self.playing = False
        self.connect("draw", self.draw_record)

    def tick(self, dt=1.0 / 60.0):
        if self.playing:
            beat_boost = self.analyzer.beat_pulse * 0.62 if self.analyzer else 0.0
            self.angle = (self.angle + (0.95 + beat_boost) * dt) % math.tau
        self.queue_draw()
        return True

    def draw_record(self, _widget, cr):
        cr.set_antialias(cairo.ANTIALIAS_BEST)
        w, h = self.get_allocated_width(), self.get_allocated_height()
        x, y = w / 2, h / 2
        beat = self.analyzer.beat_pulse if self.analyzer else 0.0
        bass = self.analyzer.bass if self.analyzer else 0.0
        base_r = min(w, h) / 2 - 8
        radius = base_r * (1.0 + beat * 0.055 + bass * 0.030)

        # Warm beat-reactive glow halo behind the vinyl
        if beat > 0.01 or bass > 0.04:
            halo_r = base_r + 7.0 + beat * 5.0
            alpha = min(0.45, 0.08 + beat * 0.30 + bass * 0.10)
            halo = cairo.RadialGradient(x, y, base_r * 0.72, x, y, halo_r)
            halo.add_color_stop_rgba(0.0, COL_AMBER[0], COL_AMBER[1], COL_AMBER[2], alpha)
            halo.add_color_stop_rgba(0.6, COL_CREAM[0], COL_CREAM[1], COL_CREAM[2], alpha * 0.35)
            halo.add_color_stop_rgba(1.0, COL_AMBER[0], COL_AMBER[1], COL_AMBER[2], 0.0)
            cr.set_source(halo)
            cr.arc(x, y, halo_r, 0, math.tau)
            cr.fill()

        # Subtle beat rim ring
        if beat > 0.05:
            cr.set_source_rgba(COL_AMBER[0], COL_AMBER[1], COL_AMBER[2], min(0.7, beat * 0.65))
            cr.set_line_width(1.5)
            cr.arc(x, y, radius + 2.2, 0, math.tau)
            cr.stroke()

        cr.save()
        cr.translate(x, y)
        cr.rotate(self.angle)

        # Record disc
        cr.set_source_rgb(0.11, 0.13, 0.12)
        cr.arc(0, 0, radius, 0, math.tau)
        cr.fill()

        # Rotating subtle vinyl sheen arcs so spinning is unmistakably visible
        cr.set_source_rgba(0.95, 0.91, 0.82, 0.08 + beat * 0.06)
        cr.set_line_width(max(2.0, radius * 0.22))
        cr.arc(0, 0, radius * 0.64, -0.55, 0.20)
        cr.stroke()
        cr.arc(0, 0, radius * 0.64, math.pi - 0.55, math.pi + 0.20)
        cr.stroke()

        # Grooves
        cr.set_source_rgb(0.28, 0.32, 0.28)
        cr.set_line_width(1)
        for ring in (radius * 0.80, radius * 0.63, radius * 0.46):
            cr.arc(0, 0, ring, 0, math.tau)
            cr.stroke()

        # Warm amber center label
        cr.set_source_rgb(0.79, 0.57, 0.34)
        cr.arc(0, 0, radius * 0.28, 0, math.tau)
        cr.fill()

        # Rotating label notch so rotation stays clear even in small viewports
        cr.set_source_rgba(0.95, 0.91, 0.82, 0.82)
        cr.arc(radius * 0.16, 0, max(1.6, radius * 0.045), 0, math.tau)
        cr.fill()

        # Spindle hole
        cr.set_source_rgb(0.16, 0.19, 0.17)
        cr.arc(0, 0, radius * 0.075, 0, math.tau)
        cr.fill()

        cr.restore()
        return False


class FullscreenVisualizerWindow(Gtk.Window):
    """Edge-to-edge fullscreen visualizer window that exits cleanly on Esc."""

    def __init__(self, analyzer, monitor, initial_mode_index, on_close, on_mode_changed):
        super().__init__(type=Gtk.WindowType.TOPLEVEL, title="LoFiGlow Visualizer")
        self._on_close_cb = on_close
        self._cursor_timer_id = None
        self._last_status_text = None
        self._last_status_live = False
        self._last_frame_us = None
        self._closing = False

        self.get_style_context().add_class("fs-window")
        self.set_decorated(False)
        self.set_border_width(0)
        self.set_can_focus(True)
        self.add_events(
            Gdk.EventMask.KEY_PRESS_MASK
            | Gdk.EventMask.POINTER_MOTION_MASK
            | Gdk.EventMask.BUTTON_PRESS_MASK
        )
        self.connect("key-press-event", self._on_key_press)
        self.connect("motion-notify-event", self._on_motion)
        self.connect("destroy", self._on_destroy)

        overlay = Gtk.Overlay()
        overlay.set_hexpand(True)
        overlay.set_vexpand(True)
        self.add(overlay)

        self.visualizer = BeatVisualizer(
            analyzer,
            monitor,
            on_mode_changed=self._handle_mode_changed,
            on_toggle_fullscreen=self.close,
            fullscreen=True,
        )
        self.visualizer.set_mode_index(initial_mode_index)
        self._on_mode_changed_cb = on_mode_changed
        overlay.add(self.visualizer)

        # Top-right floating controls (minimal, translucent)
        top_bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        top_bar.set_halign(Gtk.Align.END)
        top_bar.set_valign(Gtk.Align.START)
        top_bar.set_margin_top(20)
        top_bar.set_margin_end(24)

        self.beat_pill = Gtk.Label(label="● IDLE")
        self.beat_pill.get_style_context().add_class("fs-pill")
        top_bar.pack_start(self.beat_pill, False, False, 0)

        self.mode_btn = Gtk.Button(
            label=self.visualizer.MODE_LABELS[self.visualizer.visual_mode].upper()
        )
        self.mode_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.mode_btn.set_can_focus(False)
        self.mode_btn.get_style_context().add_class("fs-btn")
        self.mode_btn.set_tooltip_text("Switch visualizer style (Space / M)")
        self.mode_btn.connect("clicked", lambda _b: self.visualizer.cycle_mode())
        top_bar.pack_start(self.mode_btn, False, False, 0)

        exit_btn = Gtk.Button(label="✕ EXIT (ESC)")
        exit_btn.set_relief(Gtk.ReliefStyle.NONE)
        exit_btn.set_can_focus(False)
        exit_btn.get_style_context().add_class("fs-btn")
        exit_btn.set_tooltip_text("Exit fullscreen (Esc / F11)")
        exit_btn.connect("clicked", lambda _b: self.close())
        top_bar.pack_start(exit_btn, False, False, 0)
        overlay.add_overlay(top_bar)

        # Bottom-left floating now-playing caption
        meta_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        meta_box.set_halign(Gtk.Align.START)
        meta_box.set_valign(Gtk.Align.END)
        meta_box.set_margin_start(28)
        meta_box.set_margin_bottom(24)
        self.track_label = Gtk.Label(label="")
        self.track_label.set_xalign(0)
        self.track_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.track_label.set_max_width_chars(48)
        self.track_label.get_style_context().add_class("fs-track")
        self.artist_label = Gtk.Label(label="")
        self.artist_label.set_xalign(0)
        self.artist_label.set_ellipsize(Pango.EllipsizeMode.END)
        self.artist_label.set_max_width_chars(56)
        self.artist_label.get_style_context().add_class("fs-artist")
        hint = Gtk.Label(label="ESC TO EXIT  ·  SPACE FOR STYLE")
        hint.set_xalign(0)
        hint.set_margin_top(6)
        hint.get_style_context().add_class("fs-hint")
        meta_box.pack_start(self.track_label, False, False, 0)
        meta_box.pack_start(self.artist_label, False, False, 0)
        meta_box.pack_start(hint, False, False, 0)
        overlay.add_overlay(meta_box)

        self.show_all()
        self.fullscreen()
        self.present()
        self._schedule_cursor_hide()
        self.visualizer.add_tick_callback(self._on_frame_tick)

    def _on_frame_tick(self, _widget, frame_clock):
        if self._closing:
            return False
        frame_us = frame_clock.get_frame_time()
        if self._last_frame_us is None:
            dt = 1.0 / 60.0
        else:
            dt = max(0.001, min(0.05, (frame_us - self._last_frame_us) / 1_000_000.0))
        self._last_frame_us = frame_us
        self.visualizer.step(dt, advance_analyzer=True)
        return True

    def _handle_mode_changed(self, mode):
        self.mode_btn.set_label(self.visualizer.MODE_LABELS[mode].upper())
        if self._on_mode_changed_cb:
            self._on_mode_changed_cb(self.visualizer.mode_index)

    def update_metadata(self, title, artist, is_playing):
        self.track_label.set_text(title)
        self.artist_label.set_text(artist)
        self.visualizer.playing = is_playing

    def update_status(self, text, is_live):
        if text != self._last_status_text:
            self.beat_pill.set_text(text)
            self._last_status_text = text
        if is_live != self._last_status_live:
            ctx = self.beat_pill.get_style_context()
            if is_live:
                ctx.add_class("fs-pill-live")
            else:
                ctx.remove_class("fs-pill-live")
            self._last_status_live = is_live

    def _on_key_press(self, _widget, event):
        key = event.keyval
        if key in (Gdk.KEY_Escape, Gdk.KEY_F11, Gdk.KEY_f, Gdk.KEY_F):
            self.close()
            return True
        if key in (Gdk.KEY_space, Gdk.KEY_m, Gdk.KEY_M):
            self.visualizer.cycle_mode()
            return True
        return False

    def _set_cursor_hidden(self, hidden):
        gdk_win = self.get_window()
        if not gdk_win:
            return
        if hidden:
            display = self.get_display()
            cursor = Gdk.Cursor.new_from_name(display, "none") if display else None
            gdk_win.set_cursor(cursor)
        else:
            gdk_win.set_cursor(None)

    def _schedule_cursor_hide(self):
        if self._cursor_timer_id:
            GLib.source_remove(self._cursor_timer_id)
        self._cursor_timer_id = GLib.timeout_add(2500, self._hide_cursor_timeout)

    def _hide_cursor_timeout(self):
        self._cursor_timer_id = None
        if not self._closing:
            self._set_cursor_hidden(True)
        return False

    def _on_motion(self, _widget, _event):
        self._set_cursor_hidden(False)
        self._schedule_cursor_hide()
        return False

    def _on_destroy(self, _window):
        self._closing = True
        if self._cursor_timer_id:
            GLib.source_remove(self._cursor_timer_id)
            self._cursor_timer_id = None
        self._set_cursor_hidden(False)
        if self._on_close_cb:
            self._on_close_cb()


class LoFiGlow(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="app.lofiglow.Clock", flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.track_key = None
        self._last_beat_text = None
        self._last_beat_tooltip = None
        self._last_beat_live = False
        self._last_frame_us = None
        self._closing = False
        self._fs_window = None
        self._current_track = "Finding your soundtrack…"
        self._current_artist = "Open a music player to begin"
        self._is_playing = False
        self.analyzer = BeatAnalyzer(num_bars=32)
        self.audio_monitor = AudioBeatMonitor(self.analyzer)

    def do_activate(self):
        if getattr(self, "window", None):
            self.window.present()
            return
        self.window = Gtk.ApplicationWindow(application=self, title="LoFiGlow")
        self.window.set_default_size(760, 625)
        self.window.set_position(Gtk.WindowPosition.CENTER)
        self.window.set_border_width(34)
        self.window.connect("destroy", self._on_destroy)
        self.window.connect("key-press-event", self._on_main_key_press)

        provider = Gtk.CssProvider()
        provider.load_from_data(CSS.encode())
        Gtk.StyleContext.add_provider_for_screen(
            Gdk.Screen.get_default(), provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
        )

        root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
        self.window.add(root)

        top = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL)
        eyebrow = Gtk.Label(label="A LITTLE PAUSE IN THE DAY")
        eyebrow.set_xalign(0)
        eyebrow.get_style_context().add_class("eyebrow")
        top.pack_start(eyebrow, True, True, 0)
        moon = Gtk.Label(label="☾  •  ✦")
        moon.get_style_context().add_class("artist")
        top.pack_end(moon, False, False, 0)
        root.pack_start(top, False, False, 2)

        clock_area = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=3)
        clock_area.set_valign(Gtk.Align.CENTER)
        clock_area.set_margin_top(22)
        clock_area.set_margin_bottom(24)
        self.clock = Gtk.Label()
        self.clock.set_xalign(0)
        self.clock.get_style_context().add_class("clock")
        self.date = Gtk.Label()
        self.date.set_xalign(0)
        self.date.get_style_context().add_class("date")
        clock_area.pack_start(self.clock, False, False, 0)
        clock_area.pack_start(self.date, False, False, 0)
        root.pack_start(clock_area, True, True, 0)

        panel = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=14)
        panel.get_style_context().add_class("panel")
        panel.set_border_width(17)

        now_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=16)
        self.vinyl = Vinyl(self.analyzer)
        now_row.pack_start(self.vinyl, False, False, 0)

        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        details.set_valign(Gtk.Align.CENTER)

        status_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
        status = Gtk.Label(label="NOW PLAYING")
        status.set_xalign(0)
        status.get_style_context().add_class("status")
        status_row.pack_start(status, True, True, 0)

        self.beat_pill = Gtk.Label(label="● IDLE")
        self.beat_pill.get_style_context().add_class("beat-pill")
        status_row.pack_start(self.beat_pill, False, False, 0)

        self.mode_btn = Gtk.Button(label="ITUNES")
        self.mode_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.mode_btn.set_can_focus(False)
        self.mode_btn.get_style_context().add_class("mode-btn")
        self.mode_btn.set_tooltip_text("Switch visualizer style (iTunes / Bars / Wave / Dots)")
        self.mode_btn.connect("clicked", self._on_cycle_mode)
        status_row.pack_start(self.mode_btn, False, False, 0)

        self.fs_btn = Gtk.Button(label="⛶ FULLSCREEN")
        self.fs_btn.set_relief(Gtk.ReliefStyle.NONE)
        self.fs_btn.set_can_focus(False)
        self.fs_btn.get_style_context().add_class("mode-btn")
        self.fs_btn.set_tooltip_text("Open fullscreen visualizer (F11 / double-click) · Esc to exit")
        self.fs_btn.connect("clicked", lambda _b: self.toggle_fullscreen())
        status_row.pack_start(self.fs_btn, False, False, 0)

        self.track = Gtk.Label(label="Finding your soundtrack…")
        self.track.set_xalign(0)
        self.track.set_ellipsize(Pango.EllipsizeMode.END)
        self.track.get_style_context().add_class("track")
        self.artist = Gtk.Label(label="Open a music player to begin")
        self.artist.set_xalign(0)
        self.artist.set_ellipsize(Pango.EllipsizeMode.END)
        self.artist.get_style_context().add_class("artist")
        details.pack_start(status_row, False, False, 0)
        details.pack_start(self.track, False, False, 0)
        details.pack_start(self.artist, False, False, 0)
        now_row.pack_start(details, True, True, 0)
        panel.pack_start(now_row, False, False, 0)

        divider = Gtk.Box()
        divider.get_style_context().add_class("divider")
        panel.pack_start(divider, False, False, 0)

        self.visualizer = BeatVisualizer(
            self.analyzer,
            self.audio_monitor,
            on_mode_changed=self._on_mode_changed,
            on_toggle_fullscreen=self.toggle_fullscreen,
        )
        panel.pack_start(self.visualizer, False, False, 0)
        root.pack_start(panel, False, False, 0)

        foot = Gtk.Label(label="Take it slow. You're right where you need to be.")
        foot.set_margin_top(17)
        foot.get_style_context().add_class("hint")
        root.pack_start(foot, False, False, 0)

        self.update_clock()
        self.update_song()
        self.audio_monitor.start()
        self._update_beat_status()
        GLib.timeout_add_seconds(1, self.update_clock)
        GLib.timeout_add_seconds(3, self.update_song)
        self.visualizer.add_tick_callback(self._on_frame_tick)
        self.window.show_all()

    def _on_destroy(self, _window):
        self._closing = True
        if self._fs_window:
            fs = self._fs_window
            self._fs_window = None
            fs._on_close_cb = None
            fs.destroy()
        self.audio_monitor.stop()

    def _on_main_key_press(self, _widget, event):
        if event.keyval == Gdk.KEY_F11:
            self.toggle_fullscreen()
            return True
        return False

    def toggle_fullscreen(self):
        if self._fs_window:
            self._fs_window.close()
            return
        self._fs_window = FullscreenVisualizerWindow(
            self.analyzer,
            self.audio_monitor,
            initial_mode_index=self.visualizer.mode_index,
            on_close=self._on_fullscreen_closed,
            on_mode_changed=self._on_fs_mode_changed,
        )
        self._fs_window.update_metadata(
            self._current_track,
            self._current_artist,
            self._is_playing,
        )
        if self._last_beat_text:
            self._fs_window.update_status(self._last_beat_text, self._last_beat_live)

    def _on_fullscreen_closed(self):
        self._fs_window = None
        self.visualizer.reset_trails()
        if getattr(self, "window", None):
            self.window.present()

    def _on_fs_mode_changed(self, mode_index):
        self.visualizer.set_mode_index(mode_index)
        mode = self.visualizer.visual_mode
        self.mode_btn.set_label(self.visualizer.MODE_LABELS[mode].upper())

    def _on_cycle_mode(self, _button):
        self.visualizer.cycle_mode()

    def _on_mode_changed(self, mode):
        self.mode_btn.set_label(self.visualizer.MODE_LABELS[mode].upper())

    def _on_frame_tick(self, _widget, frame_clock):
        if self._closing:
            return False
        frame_us = frame_clock.get_frame_time()
        if self._last_frame_us is None:
            dt = 1.0 / 60.0
        else:
            dt = max(0.001, min(0.05, (frame_us - self._last_frame_us) / 1_000_000.0))
        self._last_frame_us = frame_us
        if not self._fs_window:
            # Fullscreen window runs its own vsync tick callback when open
            self.visualizer.step(dt, advance_analyzer=True)
            self.vinyl.tick(dt)
        self._update_beat_status()
        return True

    def _update_beat_status(self):
        mode = self.audio_monitor.mode
        bpm = self.analyzer.bpm
        if mode == "live":
            is_live = True
            text = f"● LIVE · {bpm} BPM" if bpm else "● LIVE"
        elif mode == "connecting":
            is_live = False
            text = "● SYNCING"
        elif mode == "fallback" and self.visualizer.playing:
            is_live = False
            text = f"● PULSE · {bpm} BPM" if bpm else "● PULSE"
        else:
            is_live = False
            text = "● IDLE"

        if text != self._last_beat_text:
            self.beat_pill.set_text(text)
            self._last_beat_text = text

        if is_live != self._last_beat_live:
            ctx = self.beat_pill.get_style_context()
            if is_live:
                ctx.add_class("beat-pill-live")
            else:
                ctx.remove_class("beat-pill-live")
            self._last_beat_live = is_live

        tip = self.audio_monitor.status_message
        if tip != self._last_beat_tooltip:
            self.beat_pill.set_tooltip_text(tip)
            self._last_beat_tooltip = tip

        if self._fs_window:
            self._fs_window.update_status(text, is_live)

    def update_clock(self):
        now = datetime.now()
        self.clock.set_text(now.strftime("%I:%M").lstrip("0"))
        self.date.set_text(now.strftime("%A  ·  %B %-d"))
        return True

    def update_song(self):
        now_playing = mpris_now_playing()
        if not now_playing:
            title = "No song playing right now"
            artist = "Your quiet moment is still yours"
            is_playing = False
        else:
            status, title, raw_artist = now_playing
            artist = raw_artist if status == "Playing" else f"Paused · {raw_artist}"
            is_playing = status == "Playing"
        self._current_track = title
        self._current_artist = artist
        self._is_playing = is_playing
        self.track.set_text(title)
        self.artist.set_text(artist)
        self.vinyl.playing = is_playing
        self.visualizer.playing = is_playing
        self.audio_monitor.set_playing(is_playing)
        if self._fs_window:
            self._fs_window.update_metadata(title, artist, is_playing)
        return True


if __name__ == "__main__":
    sys.exit(LoFiGlow().run(sys.argv))
