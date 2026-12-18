#!/bin/zsh
cd "$(dirname "$0")"
mkdir -p captures bin

if [ ! -x "bin/m1_stabilize" ] && [ -f "m1_stabilize.swift" ] && command -v swiftc >/dev/null 2>&1; then
  swiftc -O m1_stabilize.swift -o bin/m1_stabilize >/dev/null 2>&1 || true
fi

URL="http://127.0.0.1:8765"
if ! curl -s "$URL/api/state" >/dev/null 2>&1; then
  nohup python3 -u ./camera_app.py --listen-port 8765 > captures/webapp_server.log 2>&1 &
  for i in {1..20}; do
    if curl -s "$URL/api/state" >/dev/null 2>&1; then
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
