#!/bin/zsh
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:$PATH"

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$APP_DIR"
mkdir -p captures bin

if [ ! -x "bin/m1_stabilize" ] && [ -f "m1_stabilize.swift" ] && command -v swiftc >/dev/null 2>&1; then
  swiftc -O m1_stabilize.swift -o bin/m1_stabilize >/dev/null 2>&1 || true
fi

URL="http://127.0.0.1:8765"
if ! curl -fsS "$URL/api/state" >/dev/null 2>&1; then
  PYTHON_BIN="$(command -v python3 || echo /opt/homebrew/bin/python3)"
  nohup "$PYTHON_BIN" -u "$APP_DIR/camera_app.py" --listen-port 8765 </dev/null > "$APP_DIR/captures/webapp_server.log" 2>&1 &!
  for i in {1..30}; do
    if curl -fsS "$URL/api/state" >/dev/null 2>&1; then
      break
    fi
    sleep 0.25
  done
fi

if [ -d "/Applications/Google Chrome.app" ]; then
  open -na "Google Chrome" --args --app="$URL"
elif [ -d "/Applications/Brave Browser.app" ]; then
  open -na "Brave Browser" --args --app="$URL"
elif [ -d "/Applications/Microsoft Edge.app" ]; then
  open -na "Microsoft Edge" --args --app="$URL"
else
  open "$URL"
fi
