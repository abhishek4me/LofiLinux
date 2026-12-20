# LoFiGlow Clock

A small cozy desktop clock for Zorin OS. It shows the current time in large type, reads the current track from Linux music players that expose MPRIS (including Spotify, Firefox/YouTube, and many desktop players), and includes a **beat-reactive visualizer** that dances in sync with your audio output.

## Run

On Zorin OS, install the GTK 3 and GStreamer Python bindings if needed:

```sh
sudo apt update
sudo apt install python3-gi gir1.2-gtk-3.0 gir1.2-gstreamer-1.0 gstreamer1.0-plugins-good
```

Then open a terminal in this folder and run:

```sh
./run.sh
```

To add **LoFiGlow Clock** to the applications menu, run `./install.sh`. The app checks for music updates every three seconds. When a player is paused, its track remains visible with a paused label.

## Visualizer

- Captures your **system audio output monitor** (PipeWire sink capture or PulseAudio `.monitor` source) — never your microphone.
- Uses GStreamer's `spectrum` FFT element with adaptive low-frequency spectral flux beat detection to estimate live BPM and pulse both the visualizer and the spinning vinyl record glow.
- Default **iTunes** mode evokes the classic old iTunes light show with swirling motion-trail feedback, additive-glowing harmonic ribbons, a radial spectrum mandala, expanding beat shockwave rings, and a 3D warp starfield that accelerates on beats.
- Click the visualizer or the mode pill (`ITUNES` / `BARS` / `WAVE` / `DOTS`) to switch styles.
- Click **⛶ FULLSCREEN** (or press `F11` / double-click the visualizer) to launch an edge-to-edge fullscreen visualizer across your screen:
  - `Esc`, `F`, `F11`, double-click, or **✕ EXIT (ESC)** exits fullscreen.
  - `Space` or `M` cycles visualizer styles.
  - The mouse cursor auto-hides after 2.5 seconds of inactivity.
- Status badge:
  - `LIVE` (with live BPM when detected): reacting to real system audio output.
  - `PULSE`: fallback gentle ambient groove while MPRIS reports playback, if GStreamer or an audio monitor isn't reachable.
  - `IDLE`: paused or no audio playing.

## Notes

- Requires Python 3 and GTK 3 (plus GStreamer 1.0 for live beat sync).
- The clock uses your system's local time and a 12-hour display.
- Track details come from MPRIS over the desktop session's D-Bus. A player may need to be open for its track to appear.
