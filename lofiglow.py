#!/usr/bin/env python3
"""LoFiGlow: a cozy desktop clock with an MPRIS now-playing display."""

import math
import os
import random
import sys
from datetime import datetime

import gi

gi.require_version("Gtk", "3.0")
from gi.repository import Gdk, Gio, GLib, Gtk, Pango


APP_DIR = os.path.dirname(os.path.abspath(__file__))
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
    def __init__(self):
        super().__init__()
        self.set_size_request(84, 84)
        self.angle = 0.0
        self.playing = False
        self.connect("draw", self.draw_record)

    def tick(self):
        if self.playing:
            self.angle = (self.angle + 0.025) % (math.pi * 2)
            self.queue_draw()
        return True

    def draw_record(self, _widget, cr):
        w, h = self.get_allocated_width(), self.get_allocated_height()
        x, y, radius = w / 2, h / 2, min(w, h) / 2 - 3
        cr.set_source_rgb(0.11, 0.13, 0.12)
        cr.arc(x, y, radius, 0, math.tau)
        cr.fill()
        cr.set_source_rgb(0.28, 0.32, 0.28)
        cr.set_line_width(1)
        for ring in (radius * .78, radius * .61, radius * .45):
            cr.arc(x, y, ring, 0, math.tau)
            cr.stroke()
        cr.set_source_rgb(0.79, 0.57, 0.34)
        cr.arc(x, y, radius * .27, 0, math.tau)
        cr.fill()
        cr.set_source_rgb(0.16, 0.19, 0.17)
        cr.arc(x, y, radius * .07, 0, math.tau)
        cr.fill()
        return False


class LoFiGlow(Gtk.Application):
    def __init__(self):
        super().__init__(application_id="app.lofiglow.Clock", flags=Gio.ApplicationFlags.FLAGS_NONE)
        self.track_key = None

    def do_activate(self):
        if getattr(self, "window", None):
            self.window.present()
            return
        self.window = Gtk.ApplicationWindow(application=self, title="LoFiGlow")
        self.window.set_default_size(760, 510)
        self.window.set_position(Gtk.WindowPosition.CENTER)
        self.window.set_border_width(34)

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
        clock_area.set_margin_top(25)
        clock_area.set_margin_bottom(27)
        self.clock = Gtk.Label()
        self.clock.set_xalign(0)
        self.clock.get_style_context().add_class("clock")
        self.date = Gtk.Label()
        self.date.set_xalign(0)
        self.date.get_style_context().add_class("date")
        clock_area.pack_start(self.clock, False, False, 0)
        clock_area.pack_start(self.date, False, False, 0)
        root.pack_start(clock_area, True, True, 0)

        panel = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=18)
        panel.get_style_context().add_class("panel")
        panel.set_border_width(17)
        self.vinyl = Vinyl()
        panel.pack_start(self.vinyl, False, False, 0)

        details = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=5)
        details.set_valign(Gtk.Align.CENTER)
        status = Gtk.Label(label="NOW PLAYING")
        status.set_xalign(0)
        status.get_style_context().add_class("status")
        self.track = Gtk.Label(label="Finding your soundtrack…")
        self.track.set_xalign(0)
        self.track.set_ellipsize(Pango.EllipsizeMode.END)
        self.track.get_style_context().add_class("track")
        self.artist = Gtk.Label(label="Open a music player to begin")
        self.artist.set_xalign(0)
        self.artist.set_ellipsize(Pango.EllipsizeMode.END)
        self.artist.get_style_context().add_class("artist")
        details.pack_start(status, False, False, 0)
        details.pack_start(self.track, False, False, 0)
        details.pack_start(self.artist, False, False, 0)
        panel.pack_start(details, True, True, 0)
        root.pack_start(panel, False, False, 0)

        foot = Gtk.Label(label="Take it slow. You're right where you need to be.")
        foot.set_margin_top(17)
        foot.get_style_context().add_class("hint")
        root.pack_start(foot, False, False, 0)

        self.update_clock()
        self.update_song()
        GLib.timeout_add_seconds(1, self.update_clock)
        GLib.timeout_add_seconds(3, self.update_song)
        GLib.timeout_add(40, self.vinyl.tick)
        self.window.show_all()

    def update_clock(self):
        now = datetime.now()
        self.clock.set_text(now.strftime("%I:%M").lstrip("0"))
        self.date.set_text(now.strftime("%A  ·  %B %-d"))
        return True

    def update_song(self):
        now_playing = mpris_now_playing()
        if not now_playing:
            self.track.set_text("No song playing right now")
            self.artist.set_text("Your quiet moment is still yours")
            self.vinyl.playing = False
        else:
            status, title, artist = now_playing
            self.track.set_text(title)
            self.artist.set_text(artist if status == "Playing" else f"Paused · {artist}")
            self.vinyl.playing = status == "Playing"
        return True


if __name__ == "__main__":
    sys.exit(LoFiGlow().run(sys.argv))
