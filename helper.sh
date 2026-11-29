#!/usr/bin/env bash
# Помощник для занятий: ./helper.sh [auth|check|status|run]
set -euo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
ENV="${LESSON_ENV:-$HOME/whisper-env}"
SITE=$("$ENV/bin/python" -c 'import site; print(site.getsitepackages()[0])')
export LD_LIBRARY_PATH="$SITE/nvidia/cublas/lib:$SITE/nvidia/cudnn/lib:${LD_LIBRARY_PATH:-}"
# Node.js для yt-dlp (при запуске по таймеру PATH короткий)
NODE_DIR=$(ls -d "$HOME"/.nvm/versions/node/*/bin 2>/dev/null | tail -1 || true)
export PATH="${NODE_DIR:+$NODE_DIR:}$PATH"
exec "$ENV/bin/python" -I "$DIR/helper.py" "$@"
