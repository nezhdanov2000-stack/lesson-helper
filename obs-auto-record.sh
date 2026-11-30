#!/usr/bin/env bash
# Включает в OBS «Записывать при трансляции» в папку записей (OBS должен быть закрыт).
# Использование: ./obs-auto-record.sh [папка]   (по умолчанию ~/Videos/OBS-lessons)
set -euo pipefail
DIR="${1:-$HOME/Videos/OBS-lessons}"
CFG="${OBS_CONFIG:-$( [ -d "$HOME/snap/obs-studio/common/.config/obs-studio" ] && echo "$HOME/snap/obs-studio/common/.config/obs-studio" || echo "$HOME/.config/obs-studio")}"
if pgrep -x obs >/dev/null; then echo "Сначала закройте OBS — иначе он перезапишет настройки при выходе." >&2; exit 1; fi
USER_INI="$CFG/user.ini"; [ -f "$USER_INI" ] || USER_INI="$CFG/global.ini"
PROFILE=$(sed -n 's/^ProfileDir=//p' "$USER_INI" | head -1); PROFILE="$CFG/basic/profiles/${PROFILE:-Untitled}/basic.ini"
mkdir -p "$DIR"
stamp=$(date +%Y%m%d-%H%M%S)
cp "$USER_INI" "$USER_INI.bak-$stamp"; cp "$PROFILE" "$PROFILE.bak-$stamp"
set_key() {  # файл секция ключ значение
  python3 - "$@" <<'PY'
import sys, re
path, sec, key, val = sys.argv[1:]
lines = open(path, encoding="utf-8").read().splitlines()
out, cur, done = [], None, False
for i, l in enumerate(lines):
    m = re.match(r"\[(.+)\]", l)
    if m:
        if cur == sec and not done: out.append(f"{key}={val}"); done = True
        cur = m[1]
    if cur == sec and l.split("=", 1)[0] == key:
        l, done = f"{key}={val}", True
    out.append(l)
if not done:
    if cur != sec: out += ["", f"[{sec}]"]
    out.append(f"{key}={val}")
open(path, "w", encoding="utf-8").write("\n".join(out) + "\n")
PY
}
set_key "$USER_INI" BasicWindow RecordWhenStreaming true
set_key "$USER_INI" BasicWindow KeepRecordingWhenStreamStops false
set_key "$PROFILE" SimpleOutput FilePath "$DIR"
set_key "$PROFILE" SimpleOutput RecQuality Stream   # «Как у трансляции»: без второго кодирования
set_key "$PROFILE" AdvOut RecFilePath "$DIR"
echo "Готово: OBS будет записывать трансляции в $DIR (копии настроек: *.bak-$stamp)"
echo "В config.json помощника: \"local_recordings_dir\": \"$DIR\""
