#!/usr/bin/env bash
set -euo pipefail
BAND_DEB_URL="https://downloads.band.ai/desktop/latest/linux/band-amd64.deb"
BAND_HOME="$HOME/.local/band-pkg"
mkdir -p "$HOME/.local/bin" /tmp/band-setup
if [ ! -x "$BAND_HOME/usr/bin/band" ]; then
  echo "Downloading Band CLI from $BAND_DEB_URL"
  curl -fL "$BAND_DEB_URL" -o /tmp/band-setup/band-amd64.deb
  rm -rf "$BAND_HOME"
  mkdir -p "$BAND_HOME"
  dpkg-deb -x /tmp/band-setup/band-amd64.deb "$BAND_HOME"
fi
ln -sf "$BAND_HOME/usr/bin/band" "$HOME/.local/bin/band"
ln -sf "$BAND_HOME/usr/bin/jam" "$HOME/.local/bin/jam"
ln -sf "$BAND_HOME/usr/bin/jamd" "$HOME/.local/bin/jamd"
export PATH="$HOME/.local/bin:$BAND_HOME/usr/bin:$PATH"
echo "band: $(command -v band)"
band --help | head -n 5
if band whoami; then
  echo "Already signed in to Band."
else
  echo "Starting Band sign-in. Open the printed URL in the same browser and sign in with Gmail."
  band init --no-browser --device
  echo "=== band whoami ==="
  band whoami
fi
# Codespaces has no systemd user service: run jamd in background.
if ! band daemon status >/dev/null 2>&1; then
  echo "Starting Band daemon (jamd) in background..."
  nohup band daemon run > /tmp/jamd.log 2>&1 &
  sleep 5
fi
echo "=== band whoami (daemon) ==="
band whoami || true
echo "=== band doctor ==="
band doctor || true
echo "=== band list ==="
band list || true
