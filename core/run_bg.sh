#!/bin/bash
set -u
ROOT=/home/dritestudio/TikLiveRec
LOGF="$ROOT/asset/logs/launcher.log"
mkdir -p "$ROOT/asset/logs" 2>/dev/null
exec >>"$LOGF" 2>&1
echo "=== launcher started $(date -Iseconds) ==="

cd "$ROOT" || exit 1

if [ "$(id -u)" -eq 0 ]; then
  chown -R dritestudio:dritestudio "$ROOT"
fi

# wait for boot-time apt deps (ffmpeg + venv support)
for i in $(seq 1 300); do
  if command -v ffmpeg >/dev/null 2>&1 && python3 -c "import venv, ensurepip" >/dev/null 2>&1; then
    break
  fi
  sleep 2
done
if ! command -v ffmpeg >/dev/null 2>&1; then
  echo "ERROR: ffmpeg missing after wait"
  exit 1
fi

if [ ! -x .venv/bin/python ]; then
  echo "creating venv..."
  python3 -m venv .venv
fi

echo "installing python deps..."
.venv/bin/pip install -q -r core/requirements.txt || true

# avoid duplicate bot instances
if pgrep -af "\.venv/bin/python .*main\.py" >/tmp/botpgrep.txt 2>&1; then
  echo "existing bot process found, not starting another:"
  cat /tmp/botpgrep.txt
  exit 0
fi

echo "starting bot..."
if [ "$(id -u)" -eq 0 ]; then
  exec runuser -u dritestudio -- /bin/bash -lc \
    "cd $ROOT && exec $ROOT/.venv/bin/python $ROOT/main.py >> $ROOT/asset/logs/bot.run.log 2>&1"
else
  exec .venv/bin/python main.py >> "$ROOT/asset/logs/bot.run.log" 2>&1
fi
