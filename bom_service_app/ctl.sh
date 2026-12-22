#!/bin/bash
# 用法：ctl.sh start|stop|status
D="$(cd "$(dirname "$0")" && pwd)"; cd "$D"; PIDF="$D/service.pid"
export PYTHONPATH="$D/lib"
PY="$HOME/drawbridge-miniforge/envs/drawbridge-native/bin/python"
alive(){ [ -f "$PIDF" ] && tr '\0' ' ' < "/proc/$(cat "$PIDF")/cmdline" 2>/dev/null | grep -q "app:app.*8010"; }
case "$1" in
 start) alive && { echo running; exit; }; setsid nohup "$PY" -m uvicorn app:app --host 127.0.0.1 --port 8010 --workers 1 >> service.log 2>&1 < /dev/null & echo $! > "$PIDF"; sleep 4; alive && curl -sf http://127.0.0.1:8010/api/health;;
 stop) alive && kill "$(cat "$PIDF")" && rm "$PIDF";;
 *) alive && echo running || echo stopped;;
esac
