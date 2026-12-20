#!/bin/sh
set -eu
APP_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DATA_HOME=${XDG_DATA_HOME:-"$HOME/.local/share"}
APP_HOME="$DATA_HOME/applications"
mkdir -p "$APP_HOME"
cat > "$APP_HOME/lofiglow.desktop" <<EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=LoFiGlow Clock
Comment=A cozy clock with your now-playing song
Exec=python3 "$APP_DIR/lofiglow.py"
Icon=$APP_DIR/lofiglow.svg
Terminal=false
Categories=Utility;Clock;
StartupNotify=true
EOF
chmod +x "$APP_DIR/run.sh" "$APP_DIR/install.sh" "$APP_HOME/lofiglow.desktop"
printf 'Installed LoFiGlow Clock in your applications menu.\n'
printf 'If GTK is missing, install dependencies with:\n'
printf '  sudo apt install python3-gi gir1.2-gtk-3.0\n'
