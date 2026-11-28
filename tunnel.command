#!/bin/bash
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/bin:/bin:$PATH"
if ! lsof -nP -iTCP:8899 -sTCP:LISTEN >/dev/null 2>&1; then
  python3 home_proxy.py >>/tmp/linkdrop-tunnel.log 2>&1 &
fi
exec ssh -N \
  -o ExitOnForwardFailure=yes \
  -o ServerAliveInterval=20 \
  -o ServerAliveCountMax=3 \
  -o BatchMode=yes \
  -R 127.0.0.1:8899:127.0.0.1:8899 \
  docchat
