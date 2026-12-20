# LoFiGlow Clock

A small cozy desktop clock for Zorin OS. It shows the current time in large type and reads the current track from Linux music players that expose MPRIS (including Spotify, Firefox/YouTube, and many desktop players).

## Run

On Zorin OS, install the GTK 3 Python bindings if needed:

```sh
sudo apt update
sudo apt install python3-gi gir1.2-gtk-3.0
```

Then open a terminal in this folder and run:

```sh
./run.sh
```

To add **LoFiGlow Clock** to the applications menu, run `./install.sh`. The app checks for music updates every three seconds. When a player is paused, its track remains visible with a paused label.

## Notes

- Requires Python 3 and GTK 3.
- The clock uses your system's local time and a 12-hour display.
- Track details come from MPRIS over the desktop session's D-Bus. A player may need to be open for its track to appear.
# LofiLinux
# LofiLinux
