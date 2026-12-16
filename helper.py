"""Помощник для занятий: YouTube (или запись OBS) → Календарь → расшифровка → Claude → Google Диск.

Команды:
  helper.sh auth     — один раз: дать доступ к YouTube, Календарю и Диску
  helper.sh check    — проверить настройки и доступы
  helper.sh status   — показать последние трансляции и к какому ученику они относятся
  helper.sh run      — обработать новые завершённые трансляции (запускается по таймеру)
  helper.sh run --now — то же, не дожидаясь ночного окна (process_hours)
  helper.sh prepare  — только подготовить следующую трансляцию (таймер каждые 2 минуты)
  helper.sh obs      — включить/выключить трансляцию в OBS по календарю (таймер каждую минуту)
  helper.sh obs extend [минуты] — продлить текущее занятие (по умолчанию на 15 минут)
  helper.sh obs status — что помощник сделает с OBS сейчас и дальше
  helper.sh migrate-folders [--dry-run] — один раз: разложить старые документы по папкам уроков
                                          <Ученик>/Занятия/<дата> и собрать «Статистику ученика»
  helper.sh migrate-ids [--dry-run]     — один раз: названия «Имя (S-xxx)» по листу Students
                                          и уже обработанные уроки в журнал Log
"""
from __future__ import annotations

import datetime as dt
import fcntl
import html
import io
import json
import logging
import re
import sys
import tempfile
import traceback
from pathlib import Path

HOME = Path.home()
BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE))

CONFIG_FILE = BASE / "config.json"
# Структура на Диске: Занятия/<Ученик>/{Статистика ученика, Занятия/<дата урока>/{конспект, расшифровка}}
LESSONS_FOLDER = "Занятия"
STATS_DOC = "Статистика ученика"
OLD_SUBFOLDERS = ("Конспекты", "Расшифровки")   # прежняя структура, переносится migrate-folders
FOLDER_MIME = "application/vnd.google-apps.folder"
DOC_MIME = "application/vnd.google-apps.document"
# «Daniil (S-003)» → S-003
ID_RE = re.compile(r"\s*\((S-\d+)\)\s*$")
# «2026-12-05 17-08 Daniil — конспект» → дата, время начала, вид
DOC_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}) (\d{2}-\d{2}) .+ — (конспект|расшифровка)$")
CLIENT_SECRET = BASE / "client_secret.json"
# Токен подписки Claude (`claude setup-token`): с ним `claude -p` работает и из systemd
CLAUDE_TOKEN_FILE = BASE / "claude_token.txt"
STATE_FILE = BASE / "state.json"
LOCK_FILE = BASE / ".lock"
LOG_FILE = BASE / "helper.log"
OBS_STATE_FILE = BASE / "obs_state.json"
OBS_LOCK_FILE = BASE / ".obs.lock"
# Готовые расшифровки ждут здесь, пока Claude недоступен, чтобы не нагружать видеокарту повторно
CACHE_DIR = BASE / "cache"

# Google не разрешает запрашивать YouTube и Диск в одном окне входа,
# поэтому доступов два, у каждого свой файл-токен.
ACCESS = {
    "youtube": {
        "title": "YouTube",
        "scopes": ["https://www.googleapis.com/auth/youtube.force-ssl"],  # список трансляций, названия, плейлисты
        "token": BASE / "token_youtube.json",
        # Свой ключ приложения: с общим ключом вход в YouTube (канал-бренд) отзывал
        # доступ к Календарю и Диску и наоборот. Нет файла — берётся общий.
        "client": BASE / "client_secret_youtube.json",
    },
    "workspace": {
        "title": "Календарь и Диск",
        "scopes": ["https://www.googleapis.com/auth/calendar.readonly",   # только чтение расписания
                   "https://www.googleapis.com/auth/drive.file",          # только файлы, созданные помощником
                   # таблицы Students / Open Questions созданы не помощником — нужен доступ к таблицам
                   "https://www.googleapis.com/auth/spreadsheets"],
        "token": BASE / "token_workspace.json",
    },
}

DEFAULT_CONFIG = {
    # Обрабатываются только трансляции, начатые после этого момента
    "start_from": "2026-11-30T00:00:00+07:00",
    "timezone": "Europe/Moscow",
    # ID канала с трансляциями (UC…). Пусто — запомнится при первом входе (helper.sh auth),
    # дальше помощник откажется работать с другим каналом.
    "youtube_channel_id": "",
    # Цвет событий-занятий в Google Календаре (10 = зелёный «Базилик»)
    "lesson_color_id": "10",
    # Насколько раньше начала события можно начать трансляцию (минуты)
    "early_start_minutes": 30,
    "drive_root_folder": "Занятия",
    "stats_sheet_name": "Статистика тем",
    "unknown_student": "Без ученика",
    # Таблица учеников Daily Tracker (лист Students + журнал Log) и таблица Open Questions.
    # Пусто — ученики берутся просто по имени из календаря, как раньше.
    "students_sheet_id": "",
    "open_questions_sheet_id": "",
    "open_questions_tab": "Current Questions",
    # Старые названия событий календаря → Student ID, например {"Ivan ⭐️": "S-009"}
    "student_aliases": {},
    "rename_on_youtube": True,
    "add_to_playlist": True,
    # Конспект пишет Claude по подписке: `claude -p` (Claude Code), без API-ключа
    "claude_bin": str(HOME / ".local" / "bin" / "claude"),
    "claude_model": "sonnet",
    "claude_timeout": 600,
    "max_attempts": 20,
    # Название ключа трансляции в YouTube Studio (пусто — ключ последней трансляции)
    "stream_key_name": "",
    # Папка записей OBS («Записывать при трансляции»). Пусто — локальные записи не используются.
    # Запись берётся для расшифровки вместо скачивания с YouTube и удаляется после обработки;
    # если YouTube трансляцию не записал, конспект всё равно делается из локальной записи.
    "local_recordings_dir": "",
    "delete_local_after_processing": True,
    # Запись без трансляции на YouTube обрабатывается, когда она не менялась столько минут
    "orphan_recording_minutes": 20,
    # Когда расшифровывать (нагружает видеокарту): "01:00-08:00" — только ночью, пусто — сразу.
    # Следующая трансляция на YouTube готовится всегда. Запись, которая ждёт дольше
    # max_wait_hours (например, компьютер ночью был выключен), обрабатывается в любое время.
    "process_hours": "",
    "max_wait_hours": 24,
    # Трансляция в OBS по календарю (helper.sh obs). OBS → Tools → WebSocket Server Settings →
    # Enable WebSocket server; пароль помощник читает из настроек OBS сам.
    "obs_auto": False,
    "obs_start_after_min": 1,       # включить через столько минут после начала занятия
    "obs_stop_before_end_min": 1,   # выключить за столько минут до конца (отрицательное — после)
    "obs_warn_min": 3,              # предупредить до выключения
    "obs_extend_min": 15,           # на сколько продлевает кнопка «Продлить»
    "obs_ws_config": "",            # путь к config.json obs-websocket (пусто — найти самому)
}

VIDEO_EXT = {".mp4", ".mkv", ".mov", ".flv", ".ts"}

log = logging.getLogger("lesson-helper")


# ---------------------------------------------------------------- утилиты
def load_config() -> dict:
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        cfg.update(json.loads(CONFIG_FILE.read_text(encoding="utf-8")))
    else:
        CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    return cfg


def load_state() -> dict:
    return json.loads(STATE_FILE.read_text(encoding="utf-8")) if STATE_FILE.exists() else {}


def save_state(state: dict) -> None:
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def parse_time(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def hms(seconds: float) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02}:{m:02}:{s:02}"


def hms_to_sec(text: str) -> int:
    parts = [int(p) for p in re.findall(r"\d+", text or "")][-3:]
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


def student_name(summary: str) -> str:
    """Имя из названия события как есть, вместе с эмодзи: 'Ivan ⚽️' и 'Ivan' — разные ученики."""
    return re.sub(r"\s+", " ", (summary or "").replace("\ufe0f", "")).strip() or "Без имени"


def plain_name(name: str) -> str:
    """Имя без эмодзи и значков: 'Аня ⭐️' → 'Аня' (для запасного поиска и подписей)."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s\-.']", " ", name or "")).strip()


def name_key(name: str) -> str:
    """Для сравнения: без невидимого символа U+FE0F (⚽ и ⚽️ — одно и то же), пробелов и регистра."""
    return re.sub(r"\s+", " ", (name or "").replace("\ufe0f", "")).strip().casefold()


def video_url(video_id: str, t: int | None = None) -> str:
    return f"https://youtu.be/{video_id}" + (f"?t={t}" if t else "")


def local_recordings(cfg: dict) -> list[tuple[Path, dt.datetime, dt.datetime]]:
    """Записи OBS: (файл, начало, конец). Начало — из имени файла OBS
    («2026-11-30 19-57-50.mp4», местное время компьютера), конец — время изменения файла."""
    folder = Path(cfg.get("local_recordings_dir") or "").expanduser()
    if not cfg.get("local_recordings_dir") or not folder.is_dir():
        return []
    out = []
    for f in folder.iterdir():
        if f.suffix.lower() not in VIDEO_EXT or not f.is_file():
            continue
        end = dt.datetime.fromtimestamp(f.stat().st_mtime).astimezone()
        m = re.search(r"(\d{4}-\d{2}-\d{2})[ _](\d{2})-(\d{2})-(\d{2})", f.name)
        if m:
            start = dt.datetime.strptime(f"{m[1]} {m[2]}:{m[3]}:{m[4]}", "%Y-%m-%d %H:%M:%S").astimezone()
        else:
            start = dt.datetime.fromtimestamp(f.stat().st_ctime).astimezone()
        out.append((f, start, end))
    return sorted(out, key=lambda x: x[1])


def in_process_hours(cfg: dict, now: dt.datetime | None = None) -> bool:
    """Сейчас разрешено расшифровывать? Окно вида "01:00-08:00" (может переходить через полночь)."""
    from zoneinfo import ZoneInfo
    window = (cfg.get("process_hours") or "").strip()
    if not window:
        return True
    a, b = [dt.time.fromisoformat(x.strip()) for x in window.split("-")]
    t = (now or dt.datetime.now(ZoneInfo(cfg["timezone"]))).time()
    return a <= t < b if a <= b else (t >= a or t < b)


def is_finished(end: dt.datetime, minutes: float = 1) -> bool:
    """Файл не менялся minutes минут — OBS его дописал."""
    return dt.datetime.now().astimezone() - end > dt.timedelta(minutes=minutes)


def matching_recording(start: dt.datetime, recordings) -> tuple | None:
    """Запись OBS, начатая одновременно с трансляцией (± 5 минут)."""
    best = min(recordings, key=lambda r: abs(r[1] - start), default=None)
    return best if best and abs(best[1] - start) <= dt.timedelta(minutes=5) else None


def remove_recording(path: Path | None, cfg: dict) -> None:
    if path and cfg.get("delete_local_after_processing", True) and path.exists():
        path.unlink()
        log.info("Локальная запись удалена: %s", path.name)


# ---------------------------------------------------------------- Google
class NeedLogin(RuntimeError):
    pass


def client_secret(kind: str) -> Path:
    """Ключ приложения для входа: свой у доступа, если файл есть, иначе общий."""
    own = ACCESS[kind].get("client")
    return own if own and own.exists() else CLIENT_SECRET


def google_creds(kind: str, interactive: bool = False):
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    acc = ACCESS[kind]
    token: Path = acc["token"]
    creds = None
    if token.exists() and not interactive:
        granted = set(json.loads(token.read_text(encoding="utf-8")).get("scopes") or [])
        if granted and not set(acc["scopes"]) <= granted:
            raise NeedLogin(f"Для «{acc['title']}» нужен новый доступ (добавлены таблицы)")
        creds = Credentials.from_authorized_user_file(str(token), acc["scopes"])
        if creds.valid:
            return creds
        if creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except RefreshError as e:
                raise NeedLogin(f"Доступ к «{acc['title']}» истёк") from e
        else:
            creds = None
    if creds is None:
        if not interactive:
            raise NeedLogin(f"Нет доступа к «{acc['title']}»")
        from google_auth_oauthlib.flow import InstalledAppFlow
        secret = client_secret(kind)
        if not secret.exists():
            sys.exit(f"Нет файла {secret} — скачай его из Google Cloud (см. README).")
        print(f"\n=== Вход: {acc['title']} ===")
        if secret == CLIENT_SECRET and "client" in acc:
            print(f"(Нет {acc['client'].name} — вход через общий ключ, см. README)")
        flow = InstalledAppFlow.from_client_secrets_file(str(secret), acc["scopes"])
        creds = flow.run_local_server(
            port=0, open_browser=True,
            authorization_prompt_message="Если браузер не открылся, открой ссылку: {url}",
            success_message="Готово! Вкладку можно закрыть и вернуться в терминал.")
    token.write_text(creds.to_json(), encoding="utf-8")
    token.chmod(0o600)
    return creds


def notify(title: str, text: str) -> None:
    """Уведомление на рабочем столе (если запуск из таймера — через notify-send)."""
    import subprocess
    try:
        subprocess.run(["notify-send", "-u", "critical", "-a", "Помощник занятий", title, text],
                       check=False, timeout=10)
    except Exception:  # noqa: BLE001
        pass


class Google:
    def __init__(self):
        from googleapiclient.discovery import build
        yt = google_creds("youtube")
        ws = google_creds("workspace")
        self.yt = build("youtube", "v3", credentials=yt, cache_discovery=False)
        self.cal = build("calendar", "v3", credentials=ws, cache_discovery=False)
        self.drive = build("drive", "v3", credentials=ws, cache_discovery=False)
        self.sheets = build("sheets", "v4", credentials=ws, cache_discovery=False)

    # ---- YouTube
    def completed_broadcasts(self, limit: int = 50) -> list[dict]:
        res = self.yt.liveBroadcasts().list(
            part="snippet,status", broadcastStatus="completed", maxResults=limit
        ).execute()
        return res.get("items", [])

    def video(self, video_id: str) -> dict | None:
        items = self.yt.videos().list(
            part="snippet,status,processingDetails", id=video_id
        ).execute().get("items", [])
        return items[0] if items else None

    def rename_video(self, video: dict, title: str) -> None:
        sn = video["snippet"]
        body = {"id": video["id"], "snippet": {
            "title": title[:100],
            "categoryId": sn.get("categoryId", "27"),
            "description": sn.get("description", ""),
            "tags": sn.get("tags", []),
        }}
        for key in ("defaultLanguage", "defaultAudioLanguage"):
            if sn.get(key):
                body["snippet"][key] = sn[key]
        self.yt.videos().update(part="snippet", body=body).execute()

    def playlist_for(self, title: str) -> str:
        req = self.yt.playlists().list(part="snippet", mine=True, maxResults=50)
        while req is not None:
            res = req.execute()
            for p in res.get("items", []):
                if p["snippet"]["title"] == title:
                    return p["id"]
            req = self.yt.playlists().list_next(req, res)
        p = self.yt.playlists().insert(part="snippet,status", body={
            "snippet": {"title": title, "description": "Записи занятий (создано помощником)"},
            "status": {"privacyStatus": "unlisted"},
        }).execute()
        return p["id"]

    def in_playlist(self, playlist_id: str, video_id: str) -> bool:
        from googleapiclient.errors import HttpError
        try:
            res = self.yt.playlistItems().list(part="id", playlistId=playlist_id, videoId=video_id,
                                               maxResults=1).execute()
        except HttpError as e:
            if e.resp.status == 404:
                return False
            raise
        return bool(res.get("items"))

    def add_to_playlist(self, playlist_id: str, video_id: str) -> None:
        self.yt.playlistItems().insert(part="snippet", body={"snippet": {
            "playlistId": playlist_id,
            "resourceId": {"kind": "youtube#video", "videoId": video_id},
        }}).execute()

    def ensure_next_broadcast(self, cfg: dict) -> str | None:
        """Держит наготове следующую трансляцию, привязанную к ключу из OBS.

        Ключ трансляции сам эфир не создаёт: если прошлая трансляция завершилась, а новой нет,
        YouTube принимает сигнал из OBS, но ничего не записывает. Поэтому заранее создаём
        трансляцию с автостартом и автостопом — она запустится сама при Start Streaming."""
        upcoming = self.yt.liveBroadcasts().list(
            part="contentDetails", broadcastStatus="upcoming", maxResults=50).execute().get("items", [])
        streams = self.yt.liveStreams().list(part="snippet", mine=True, maxResults=50).execute().get("items", [])
        key_name = cfg.get("stream_key_name")
        stream = next((x for x in streams if x["snippet"]["title"] == key_name), None) if key_name else None
        if stream is None:  # ключ, к которому была привязана последняя трансляция
            last = self.yt.liveBroadcasts().list(part="contentDetails", broadcastStatus="all",
                                                 maxResults=1).execute().get("items", [])
            sid = last[0]["contentDetails"].get("boundStreamId") if last else None
            stream = next((x for x in streams if x["id"] == sid), None)
        if stream is None:
            log.warning("Не нашёл ключ трансляции — следующую трансляцию не создаю")
            return None
        for b in upcoming:
            cd = b.get("contentDetails", {})
            if cd.get("boundStreamId") == stream["id"] and cd.get("enableAutoStart"):
                return b["id"]
        start = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)).isoformat()
        b = self.yt.liveBroadcasts().insert(part="snippet,status,contentDetails", body={
            "snippet": {"title": "Занятие", "scheduledStartTime": start},
            "status": {"privacyStatus": "unlisted", "selfDeclaredMadeForKids": False},
            "contentDetails": {"enableAutoStart": True, "enableAutoStop": True,
                               "enableDvr": True, "recordFromStart": True,
                               "latencyPreference": "low"},
        }).execute()
        self.yt.liveBroadcasts().bind(part="id,contentDetails", id=b["id"], streamId=stream["id"]).execute()
        log.info("Создана следующая трансляция %s (ключ «%s», автостарт)", b["id"], stream["snippet"]["title"])
        return b["id"]

    # ---- Календарь
    def lesson_events(self, t0: dt.datetime, t1: dt.datetime, cfg: dict) -> list[dict]:
        """Зелёные события (занятия) со временем начала из всех календарей."""
        # Занятия бывают в разных календарях (основной, календарь платформы занятий и т. п.)
        calendars = [c["id"] for c in self.cal.calendarList().list().execute().get("items", [])
                     if c.get("selected", True) and "holiday" not in c["id"]] or ["primary"]
        events = []
        for cal_id in calendars:
            events += self.cal.events().list(
                calendarId=cal_id, timeMin=t0.isoformat(), timeMax=t1.isoformat(),
                singleEvents=True, orderBy="startTime", maxResults=100,
            ).execute().get("items", [])
        return [ev for ev in events
                if ev.get("colorId") == cfg["lesson_color_id"] and "dateTime" in ev.get("start", {})]

    def lesson_event(self, start: dt.datetime, end: dt.datetime, cfg: dict) -> dict | None:
        early = dt.timedelta(minutes=cfg["early_start_minutes"])
        best, best_overlap = None, dt.timedelta(0)
        for ev in self.lesson_events(start - dt.timedelta(hours=6), end + dt.timedelta(hours=6), cfg):
            ev_start = parse_time(ev["start"]["dateTime"])
            ev_end = parse_time(ev["end"]["dateTime"])
            # Трансляция должна НАЧАТЬСЯ во время занятия (или чуть раньше него),
            # иначе соседнее занятие «перехватит» запись, которая на него заползла.
            if not (ev_start - early <= start < ev_end):
                continue
            overlap = min(end, ev_end) - max(start, ev_start - early)
            if overlap > best_overlap:
                best, best_overlap = ev, overlap
        return best

    # ---- Диск
    def folder(self, name: str, parent: str | None = None, create: bool = True) -> str | None:
        q = (f"name = '{name.replace(chr(39), chr(92) + chr(39))}' and "
             "mimeType = 'application/vnd.google-apps.folder' and trashed = false")
        if parent:
            q += f" and '{parent}' in parents"
        found = self.drive.files().list(q=q, spaces="drive", fields="files(id)").execute()["files"]
        if found:
            return found[0]["id"]
        if not create:
            return None
        body = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
        if parent:
            body["parents"] = [parent]
        return self.drive.files().create(body=body, fields="id").execute()["id"]

    def html_doc(self, name: str, html_text: str, parent: str) -> str:
        from googleapiclient.http import MediaIoBaseUpload
        media = MediaIoBaseUpload(io.BytesIO(html_text.encode("utf-8")), mimetype="text/html")
        f = self.drive.files().create(
            body={"name": name, "parents": [parent],
                  "mimeType": "application/vnd.google-apps.document"},
            media_body=media, fields="id",
        ).execute()
        return f"https://docs.google.com/document/d/{f['id']}"

    def children(self, parent: str, mime: str | None = None) -> list[dict]:
        q = f"'{parent}' in parents and trashed = false" + (f" and mimeType = '{mime}'" if mime else "")
        out, token = [], None
        while True:
            r = self.drive.files().list(q=q, spaces="drive", pageSize=1000, pageToken=token,
                                        fields="nextPageToken, files(id, name, mimeType)").execute()
            out += r["files"]
            token = r.get("nextPageToken")
            if not token:
                return out

    def move(self, file_id: str, new_parent: str, old_parent: str) -> None:
        """Сменить папку файла. id не меняется — все ссылки на файл продолжают работать."""
        self.drive.files().update(fileId=file_id, addParents=new_parent,
                                  removeParents=old_parent, fields="id").execute()

    def export_text(self, file_id: str) -> str:
        data = self.drive.files().export(fileId=file_id, mimeType="text/plain").execute()
        return data.decode("utf-8-sig") if isinstance(data, bytes) else data

    def upsert_html_doc(self, name: str, html_text: str, parent: str) -> str:
        """Документ с таким названием в папке: перезаписать содержимое (id тот же) или создать."""
        from googleapiclient.http import MediaIoBaseUpload
        media = MediaIoBaseUpload(io.BytesIO(html_text.encode("utf-8")), mimetype="text/html")
        found = [f for f in self.children(parent, DOC_MIME) if f["name"] == name]
        if found:
            self.drive.files().update(fileId=found[0]["id"], media_body=media).execute()
            return found[0]["id"]
        return self.drive.files().create(
            body={"name": name, "parents": [parent], "mimeType": DOC_MIME},
            media_body=media, fields="id").execute()["id"]

    # ---- Таблица статистики
    def stats_sheet(self, name: str, parent: str) -> str:
        q = (f"name = '{name}' and mimeType = 'application/vnd.google-apps.spreadsheet' "
             f"and '{parent}' in parents and trashed = false")
        found = self.drive.files().list(q=q, spaces="drive", fields="files(id)").execute()["files"]
        if found:
            return found[0]["id"]
        sid = self.drive.files().create(
            body={"name": name, "parents": [parent],
                  "mimeType": "application/vnd.google-apps.spreadsheet"},
            fields="id",
        ).execute()["id"]
        first = self.sheets.spreadsheets().get(spreadsheetId=sid).execute()["sheets"][0]
        self.sheets.spreadsheets().batchUpdate(spreadsheetId=sid, body={"requests": [
            {"updateSheetProperties": {"properties": {"sheetId": first["properties"]["sheetId"],
                                                      "title": "Сводка"}, "fields": "title"}}
        ]}).execute()
        self.sheets.spreadsheets().values().update(
            spreadsheetId=sid, range="'Сводка'!A1", valueInputOption="RAW",
            body={"values": [["Ученик", "Занятий", "Последнее занятие", "Всего тем"]]},
        ).execute()
        return sid

    def ensure_student_tab(self, sid: str, student: str) -> None:
        meta = self.sheets.spreadsheets().get(spreadsheetId=sid).execute()
        if any(s["properties"]["title"] == student for s in meta["sheets"]):
            return
        self.sheets.spreadsheets().batchUpdate(spreadsheetId=sid, body={"requests": [
            {"addSheet": {"properties": {"title": student, "gridProperties": {"frozenRowCount": 1}}}}
        ]}).execute()
        tab = "'" + student.replace("'", "''") + "'"
        self.sheets.spreadsheets().values().update(
            spreadsheetId=sid, range=f"{tab}!A1", valueInputOption="RAW",
            body={"values": [["Дата", "Тема", "Момент в видео", "Конспект"]]},
        ).execute()
        self.sheets.spreadsheets().values().append(
            spreadsheetId=sid, range="'Сводка'!A:D", valueInputOption="USER_ENTERED",
            body={"values": [[
                student,
                f"=COUNTUNIQUE({tab}!A2:A)",
                f"=IFERROR(TEXT(MAX({tab}!A2:A),\"yyyy-mm-dd\"),\"\")",
                f"=COUNTA({tab}!B2:B)",
            ]]},
        ).execute()

    def read_topics(self, sid: str, student: str) -> list[tuple[str, str, str | None]]:
        """Строки вкладки ученика: (дата, тема, id конспекта из ссылки)."""
        meta = self.sheets.spreadsheets().get(spreadsheetId=sid).execute()
        if not any(s["properties"]["title"] == student for s in meta["sheets"]):
            return []
        tab = "'" + student.replace("'", "''") + "'"
        values = self.sheets.spreadsheets().values().get(
            spreadsheetId=sid, range=f"{tab}!A2:D", valueRenderOption="FORMULA",
            dateTimeRenderOption="SERIAL_NUMBER").execute().get("values", [])
        out = []
        for row in values:
            row = row + [""] * (4 - len(row))
            date = row[0]
            if isinstance(date, (int, float)):       # дата в таблице хранится числом
                date = (dt.date(1899, 12, 30) + dt.timedelta(days=int(date))).isoformat()
            m = re.search(r"/document/d/([\w-]+)", str(row[3]))
            if row[1]:
                out.append((str(date), str(row[1]), m.group(1) if m else None))
        return out

    def rename_tab(self, ssid: str, old: str, new: str) -> None:
        """Переименовать вкладку и подпись в «Сводке» (формулы Таблицы поправят сами)."""
        meta = self.sheets.spreadsheets().get(spreadsheetId=ssid).execute()
        tab = next(x for x in meta["sheets"] if x["properties"]["title"] == old)
        self.sheets.spreadsheets().batchUpdate(spreadsheetId=ssid, body={"requests": [
            {"updateSheetProperties": {"properties": {"sheetId": tab["properties"]["sheetId"],
                                                      "title": new}, "fields": "title"}}]}).execute()
        col = self.sheets.spreadsheets().values().get(
            spreadsheetId=ssid, range="'Сводка'!A:A").execute().get("values", [])
        for i, row in enumerate(col, 1):
            if row and row[0] == old:
                self.sheets.spreadsheets().values().update(
                    spreadsheetId=ssid, range=f"'Сводка'!A{i}", valueInputOption="RAW",
                    body={"values": [[new]]}).execute()

    def playlists(self) -> list[dict]:
        out, req = [], self.yt.playlists().list(part="snippet", mine=True, maxResults=50)
        while req is not None:
            res = req.execute()
            out += res.get("items", [])
            req = self.yt.playlists().list_next(req, res)
        return out

    def rename_playlist(self, pl: dict, title: str) -> None:
        sn = {"title": title, "description": pl["snippet"].get("description", "")}
        if pl["snippet"].get("defaultLanguage"):
            sn["defaultLanguage"] = pl["snippet"]["defaultLanguage"]
        self.yt.playlists().update(part="snippet", body={"id": pl["id"], "snippet": sn}).execute()

    def table(self, ssid: str, sheet: str) -> tuple[list[str], list[list]]:
        """Заголовки и строки листа (значения как видны в таблице)."""
        values = self.sheets.spreadsheets().values().get(
            spreadsheetId=ssid, range=f"'{sheet}'").execute().get("values", [])
        return (values[0], values[1:]) if values else ([], [])

    def append_by_header(self, ssid: str, sheet: str, record: dict) -> None:
        """Добавить строку, раскладывая значения по названиям столбцов; прочие ячейки не трогать."""
        header, _ = self.table(ssid, sheet)
        missing = [k for k in record if k not in header]
        if missing:
            raise RuntimeError(f"в листе «{sheet}» нет столбцов: {', '.join(missing)}")
        row = [record.get(h) for h in header]          # None — ячейка не заполняется
        self.sheets.spreadsheets().values().append(
            spreadsheetId=ssid, range=f"'{sheet}'!A1", valueInputOption="USER_ENTERED",
            insertDataOption="INSERT_ROWS", body={"values": [row]}).execute()

    def append_topics(self, sid: str, student: str, rows: list[list]) -> None:
        tab = "'" + student.replace("'", "''") + "'"
        self.sheets.spreadsheets().values().append(
            spreadsheetId=sid, range=f"{tab}!A:D", valueInputOption="USER_ENTERED",
            body={"values": rows},
        ).execute()


# ---------------------------------------------------------------- Claude
ANALYSIS_SCHEMA = {
    "type": "object",
    "properties": {
        "lesson_title": {"type": "string"},
        "summary": {"type": "string"},
        "topics": {"type": "array", "items": {
            "type": "object",
            "properties": {"title": {"type": "string"},
                           "start": {"type": "string", "description": "чч:мм:сс"},
                           "details": {"type": "string"}},
            "required": ["title", "start", "details"]}},
        "key_points": {"type": "array", "items": {"type": "string"}},
        "homework": {"type": "array", "items": {"type": "string"}},
        "review_questions": {"type": "array", "items": {"type": "string"}},
        "student_notes": {"type": "string"},
    },
    "required": ["lesson_title", "summary", "topics", "key_points", "homework",
                 "review_questions", "student_notes"],
}

ANALYSIS_PROMPT = """Ты помощник репетитора. Пользователь пришлёт расшифровку занятия с учеником.
Расшифровка сделана автоматически, в ней могут быть ошибки распознавания — исправляй по смыслу.
Пиши ответ на русском языке, даже если занятие шло на другом языке.

Верни:
- lesson_title: короткое название урока по главной теме (3–7 слов, без даты и имени);
- summary: краткий пересказ занятия (5–10 предложений);
- topics: пройденные темы по порядку; title — короткое название темы (как в учебной программе,
  чтобы одинаковые темы на разных занятиях назывались одинаково), start — время начала темы
  в формате чч:мм:сс из таймкодов расшифровки, details — 1–2 предложения, что именно разобрали;
- key_points: ключевые определения, формулы, правила, выводы;
- homework: домашнее задание, если оно прозвучало (иначе пустой список);
- review_questions: 3–7 вопросов для повторения;
- student_notes: что получалось у ученика и где были трудности (если это слышно), иначе пустая строка."""


def claude_bin(cfg: dict) -> str:
    import shutil
    b = cfg.get("claude_bin") or "claude"
    return b if Path(b).exists() else (shutil.which("claude") or b)


def claude_env() -> dict:
    """Окружение для `claude -p`: токен подписки из claude_token.txt, без чужих ключей API."""
    import os
    env = {k: v for k, v in os.environ.items()
           if not (k.startswith("CLAUDE") or k.startswith("ANTHROPIC"))}
    if CLAUDE_TOKEN_FILE.exists():
        env["CLAUDE_CODE_OAUTH_TOKEN"] = CLAUDE_TOKEN_FILE.read_text().strip()
    return env


def run_claude(system_prompt: str, text: str, cfg: dict, schema: dict | None = None,
               timeout: int | None = None) -> dict | str:
    """Один вызов `claude -p` без инструментов. Возвращает structured_output (или текст ответа)."""
    import subprocess
    cwd = HOME / ".cache" / "lesson-helper" / "claude-cwd"   # пустая папка: Claude не видит файлов
    cwd.mkdir(parents=True, exist_ok=True)
    cmd = [claude_bin(cfg), "-p", "--model", cfg["claude_model"],
           "--input-format", "stream-json", "--output-format", "stream-json", "--verbose",
           "--tools", "", "--no-session-persistence", "--system-prompt", system_prompt]
    if schema:
        cmd += ["--json-schema", json.dumps(schema, ensure_ascii=False)]
    payload = json.dumps({"type": "user", "message": {"role": "user",
                          "content": [{"type": "text", "text": text}]}}, ensure_ascii=False) + "\n"
    try:
        proc = subprocess.run(cmd, input=payload.encode(), capture_output=True, cwd=cwd,
                              env=claude_env(), timeout=timeout or cfg["claude_timeout"])
    except FileNotFoundError:
        raise RuntimeError(f"Не найден Claude Code: {cmd[0]}")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"Claude не ответил за {timeout or cfg['claude_timeout']} с")
    result = None
    for line in proc.stdout.decode(errors="replace").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result":
            result = ev
    if result is None:
        raise RuntimeError(f"Claude завершился без ответа (код {proc.returncode}): "
                           f"{proc.stderr.decode(errors='replace')[-300:]}")
    if result.get("is_error"):
        raise RuntimeError(f"Claude: {str(result.get('result'))[:300]}")
    return result.get("structured_output") or result.get("result")


def analyze(transcript: str, student: str, date: str, cfg: dict) -> dict:
    """Конспект занятия. Ошибка — урок повторится при следующем запуске (расшифровка в кэше)."""
    out = run_claude(ANALYSIS_PROMPT, f"Занятие с учеником {student} от {date}.\n\n"
                                      f"Расшифровка:\n{transcript}", cfg, schema=ANALYSIS_SCHEMA)
    if isinstance(out, str):
        out = json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", out.strip()))
    a = {"lesson_title": "", "summary": "", "topics": [], "key_points": [], "homework": [],
         "review_questions": [], "student_notes": "", **out}
    a["topics"] = [{"title": str(t.get("title", "")), "start": str(t.get("start") or "00:00:00"),
                    "details": str(t.get("details", ""))} for t in a["topics"] if isinstance(t, dict)]
    log.info("Claude: конспект готов (модель %s)", cfg["claude_model"])
    return a


# ---------------------------------------------------------------- документы
def at_time(video_id: str | None, stamp: str, sec: float) -> str:
    """Таймкод: ссылка на момент видео или просто текст, если видео на YouTube нет."""
    e = html.escape
    return f'<a href="{video_url(video_id, int(sec))}">{e(stamp)}</a>' if video_id else e(stamp)


def notes_html(a: dict, student: str, date: str, time_range: str, video_id: str | None,
               transcript_url: str) -> str:
    e = html.escape
    li = lambda items: "".join(f"<li>{e(i)}</li>" for i in items)
    topics = "".join(
        f'<li><b>{e(t["title"])}</b> — {at_time(video_id, t["start"], hms_to_sec(t["start"]))}'
        f'<br>{e(t["details"])}</li>' for t in a["topics"])
    video = (f'<a href="{video_url(video_id)}">{video_url(video_id)}</a>' if video_id
             else "на YouTube не записалось (конспект сделан из записи на компьютере)")
    parts = [
        f"<h1>{e(student)} — {e(date)}</h1>",
        f"<p>Время: {e(time_range)}<br>"
        f"Видео: {video}<br>"
        f'Полная расшифровка: <a href="{transcript_url}">открыть</a></p>',
        f"<h2>Краткое содержание</h2><p>{e(a['summary'])}</p>",
        f"<h2>Пройденные темы</h2><ol>{topics}</ol>",
    ]
    if a.get("key_points"):
        parts.append(f"<h2>Ключевые моменты</h2><ul>{li(a['key_points'])}</ul>")
    if a.get("homework"):
        parts.append(f"<h2>Домашнее задание</h2><ul>{li(a['homework'])}</ul>")
    if a.get("review_questions"):
        parts.append(f"<h2>Вопросы для повторения</h2><ol>{li(a['review_questions'])}</ol>")
    if a.get("student_notes"):
        parts.append(f"<h2>Заметки об ученике</h2><p>{e(a['student_notes'])}</p>")
    return "<html><meta charset='utf-8'><body>" + "".join(parts) + "</body></html>"


def transcript_html(segs, student: str, date: str, video_id: str | None) -> str:
    e = html.escape
    lines = "".join(f"<p>{at_time(video_id, f'[{hms(s)}]', s)} {e(t)}</p>" for s, _, t in segs)
    return (f"<html><meta charset='utf-8'><body><h1>{e(student)} — {e(date)}: расшифровка</h1>"
            f"{lines}</body></html>")


# ---------------------------------------------------------------- обработка
def transcribe_file(audio: Path, model_holder: dict):
    import transcribe as tr
    if "model" not in model_holder:
        model_holder["model"] = tr.load_model()
    return tr.transcribe_segments(model_holder["model"], audio, verbose=False, language=None)


def cached_transcript(key: str):
    f = CACHE_DIR / f"{re.sub(r'[^\w.-]', '_', key)}.json"
    if f.exists():
        d = json.loads(f.read_text(encoding="utf-8"))
        log.info("%s: беру готовую расшифровку (видеокарта не нужна)", key)
        return [tuple(x) for x in d["segs"]], d["duration"]
    return None


def save_transcript(key: str, segs, duration: float) -> None:
    CACHE_DIR.mkdir(exist_ok=True)
    f = CACHE_DIR / f"{re.sub(r'[^\w.-]', '_', key)}.json"
    f.write_text(json.dumps({"segs": segs, "duration": duration}, ensure_ascii=False), encoding="utf-8")


def drop_transcript(key: str) -> None:
    (CACHE_DIR / f"{re.sub(r'[^\w.-]', '_', key)}.json").unlink(missing_ok=True)


def process(g: Google, b: dict, cfg: dict, model_holder: dict, recordings) -> dict:
    """Завершённая трансляция YouTube. Звук — из локальной записи OBS, если она есть,
    иначе скачивается с YouTube во временную папку."""
    import transcribe as tr

    vid = b["id"]
    start = parse_time(b["snippet"]["actualStartTime"])
    end = parse_time(b["snippet"].get("actualEndTime") or b["snippet"]["actualStartTime"])

    video = g.video(vid)
    if not video:
        return {"status": "wait", "reason": "видео пока не найдено"}
    upload = video["status"].get("uploadStatus")
    local = matching_recording(start, recordings)
    if upload in ("failed", "rejected", "deleted") and not local:
        return {"status": "failed", "reason": f"YouTube не сохранил запись ({upload})"}

    cached = cached_transcript(vid)
    if cached:
        segs, duration = cached
    elif local:
        if not is_finished(local[2]):
            return {"status": "wait", "reason": "OBS ещё дописывает запись"}
        log.info("%s: беру звук из локальной записи %s", vid, local[0].name)
        segs, duration = transcribe_file(local[0], model_holder)
    else:
        # Полной обработки в Studio ждать не нужно: звук записи трансляции обычно доступен
        # сразу после её завершения. Не получилось скачать — подождём.
        with tempfile.TemporaryDirectory(prefix="lesson-audio-") as tmp:
            try:
                audio, _ = tr.download_audio(video_url(vid), Path(tmp))
            except SystemExit as e:
                return {"status": "wait", "reason": str(e)}
            segs, duration = transcribe_file(audio, model_holder)
        expected = (end - start).total_seconds()
        if upload != "processed" and expected > 120 and duration < 0.9 * expected:
            return {"status": "wait",
                    "reason": f"YouTube отдал неполную запись ({hms(duration)} из {hms(expected)})"}
    if not cached:
        save_transcript(vid, segs, duration)
    ok_video = video if upload not in ("failed", "rejected", "deleted") else None
    result = finish(g, cfg, start, end, segs, duration, ok_video)
    if result["status"] == "done":
        drop_transcript(vid)
        if local:
            remove_recording(local[0], cfg)
    return result


def process_local(g: Google, path: Path, start: dt.datetime, end: dt.datetime,
                  cfg: dict, model_holder: dict) -> dict:
    """Запись OBS, для которой на YouTube нет трансляции (YouTube ничего не записал)."""
    log.info("%s: трансляции на YouTube нет — делаю конспект из локальной записи", path.name)
    key = f"local:{path.name}"
    cached = cached_transcript(key)
    segs, duration = cached or transcribe_file(path, model_holder)
    if not cached:
        save_transcript(key, segs, duration)
    result = finish(g, cfg, start, start + dt.timedelta(seconds=duration) if duration else end,
                    segs, duration, None)
    if result["status"] == "done":
        notify("Помощник занятий",
               f"YouTube не записал занятие {start:%d.%m %H:%M}, конспект сделан из записи на компьютере")
        drop_transcript(key)
        remove_recording(path, cfg)
    return result


# ---------------------------------------------------------------- ученики (Daily Tracker)
def student_label(name: str, sid: str | None) -> str:
    """Название папки / плейлиста / вкладки: «Daniil (S-003)»."""
    return f"{name} ({sid})" if sid else name


def base_name(title: str) -> str:
    return ID_RE.sub("", title).strip()


def title_id(title: str) -> str | None:
    m = ID_RE.search(title)
    return m.group(1) if m else None


def students_list(g: Google, cfg: dict) -> list[tuple[str, str]]:
    """(Student ID, имя) из листа Students — источник правды об учениках."""
    header, rows = g.table(cfg["students_sheet_id"], "Students")
    i, n = header.index("Student ID"), header.index("Student")
    return [(r[i].strip(), r[n].strip()) for r in rows
            if len(r) > max(i, n) and r[i].strip() and r[n].strip()]


def find_student(students: list[tuple[str, str]], name: str,
                 aliases: dict | None = None) -> list[tuple[str, str]]:
    """Сначала соответствие из student_aliases, затем точное совпадение вместе с эмодзи; если его
    нет — по имени без эмодзи, но только когда такое имя в Students одно."""
    alias = next((v for k, v in (aliases or {}).items() if name_key(k) == name_key(name)), None)
    if alias:
        return [s for s in students if s[0] == alias.strip()]
    exact = [s for s in students if name_key(s[1]) == name_key(name)]
    if exact:
        return exact
    plain = name_key(plain_name(name))
    return [s for s in students if name_key(plain_name(s[1])) == plain] if plain else []


def ask_question(g: Google, cfg: dict, question: str) -> bool:
    """Строка в Open Questions (лист Questions); повторно тот же вопрос не добавляется."""
    ssid, tab = cfg["open_questions_sheet_id"], cfg["open_questions_tab"]
    header, rows = g.table(ssid, tab)
    q = header.index("Question")
    if any(len(r) > q and r[q] == question for r in rows):
        return False
    g.append_by_header(ssid, tab, {"Created": dt.date.today().isoformat(),
                                           "Area": "lesson-helper", "Question": question,
                                           "Status": "open"})
    return True


def folder_url(folder_id: str) -> str:
    return f"https://drive.google.com/drive/folders/{folder_id}"


def log_has(g: Google, cfg: dict, folder_id: str) -> bool:
    _, rows = g.table(cfg["students_sheet_id"], "Log")
    return any(folder_id in cell for r in rows for cell in r)


def log_lesson_on(g: Google, cfg: dict, date: str, sid: str) -> list[int]:
    """Номера строк Log, где у ученика уже есть урок за этот день (из любого источника)."""
    ss = cfg["students_sheet_id"]
    rows = g.sheets.spreadsheets().values().get(
        spreadsheetId=ss, range="'Log'", valueRenderOption="UNFORMATTED_VALUE",
        dateTimeRenderOption="SERIAL_NUMBER").execute().get("values", [])
    if not rows:
        return []
    hdr = rows[0]
    di, si, ti = hdr.index("Date"), hdr.index("Student ID"), hdr.index("Type")
    out = []
    for n, r in enumerate(rows[1:], 2):
        r = r + [""] * (len(hdr) - len(r))
        d = r[di]
        if isinstance(d, (int, float)):
            d = (dt.date(1899, 12, 30) + dt.timedelta(days=int(d))).isoformat()
        if str(d).strip()[:10] == date and str(r[si]).strip() == sid and \
                str(r[ti]).strip().lower() == "lesson":
            out.append(n)
    return out


def log_lesson(g: Google, cfg: dict, date: str, sid: str, minutes: int | None, lfolder: str) -> bool:
    """Строка урока в журнал Log. Не добавляется, если эта папка урока уже в журнале или у ученика
    за этот день уже есть урок (например, внесённый вручную) — чтобы баланс не списался дважды."""
    if log_has(g, cfg, lfolder):
        return False
    if same := log_lesson_on(g, cfg, date, sid):
        log.warning("%s %s: в Log уже есть урок за этот день (строка %s) — не добавляю. "
                    "Папка урока: %s", date, sid, ", ".join(map(str, same)), folder_url(lfolder))
        return False
    g.append_by_header(cfg["students_sheet_id"], "Log", {
        "Date": date, "Student ID": sid, "Type": "lesson", "Duration (min)": minutes,
        "Source": "lesson-helper", "Note": folder_url(lfolder)})
    return True


def student_folder(g: Google, root: str, name: str, sid: str | None) -> str:
    """Папка ученика: ищется по Student ID («… (S-003)»), иначе по старому имени; название
    приводится к «Имя (S-xxx)». Без ID — просто по имени, как раньше."""
    if not sid:
        return g.folder(name, root)
    want = student_label(name, sid)
    f = next((x for x in g.children(root, FOLDER_MIME) if title_id(x["name"]) == sid), None)
    if not f:
        return g.folder(want, root)
    if f["name"] != want:
        g.drive.files().update(fileId=f["id"], body={"name": want}).execute()
    return f["id"]


def student_tab(g: Google, ssid: str, name: str, sid: str | None) -> str:
    """Вкладка ученика в «Статистике тем» — так же: по ID, иначе по старому имени."""
    want = student_label(name, sid)
    if sid:
        titles = [x["properties"]["title"] for x in
                  g.sheets.spreadsheets().get(spreadsheetId=ssid).execute()["sheets"]]
        old = next((t for t in titles if title_id(t) == sid), None)
        if old and old != want:
            g.rename_tab(ssid, old, want)
    g.ensure_student_tab(ssid, want)
    return want


def student_playlist(g: Google, name: str, sid: str | None) -> str:
    if not sid:
        return g.playlist_for(f"Занятия — {name}")
    want = student_label(name, sid)
    pls = g.playlists()
    pl = next((p for p in pls if title_id(p["snippet"]["title"]) == sid), None)
    if not pl:
        return g.playlist_for(want)
    if pl["snippet"]["title"] != want:
        g.rename_playlist(pl, want)
    return pl["id"]


def finish(g: Google, cfg: dict, start: dt.datetime, end: dt.datetime, segs, duration: float,
           video: dict | None) -> dict:
    """Ученик по календарю → Claude → Google Диск → таблица → YouTube."""
    from zoneinfo import ZoneInfo

    vid = video["id"] if video else None
    tz = ZoneInfo(cfg["timezone"])
    lstart, lend = start.astimezone(tz), end.astimezone(tz)
    date = lstart.strftime("%Y-%m-%d")
    time_range = f"{lstart:%H:%M}–{lend:%H:%M}"
    ev = g.lesson_event(start, end, cfg)
    student = student_name(ev["summary"]) if ev else cfg["unknown_student"]
    sid_ = None                       # Student ID из листа Students
    bound = ev is not None            # урок привязан к ученику
    if ev and cfg.get("students_sheet_id"):
        found = find_student(students_list(g, cfg), student, cfg.get("student_aliases"))
        if len(found) == 1:
            sid_, student = found[0]
        else:
            bound = False
            why = ("нет в листе Students" if not found else
                   "в листе Students несколько: " + ", ".join(i for i, _ in found))
            if cfg.get("open_questions_sheet_id"):
                try:
                    ask_question(g, cfg, f"Урок {date} {time_range}: ученик «{student}» из календаря — "
                                         f"{why}. К кому привязать урок?")
                except Exception as e:  # noqa: BLE001 — вопрос не записался, но урок обработаем
                    log.error("Не удалось записать вопрос в Open Questions: %s", e)
            log.warning("%s: ученик «%s» — %s; урок не привязан, кладу в «%s»",
                        date, student, why, cfg["unknown_student"])
    label = student_label(student, sid_) if bound else cfg["unknown_student"]
    log.info("%s: %s %s → %s", vid or "локальная запись", date, time_range, label)
    if not segs:
        return {"status": "done", "student": student, "reason": "в записи не найдено речи"}
    transcript = "\n".join(f"[{hms(s)}] {t}" for s, _, t in segs)

    # 1. Конспект (Claude)
    a = analyze(transcript, student, date, cfg)

    # 2. Google Диск: папка ученика, расшифровка, конспект
    root = g.folder(cfg["drive_root_folder"], "root")
    sfolder = student_folder(g, root, student, sid_) if bound else g.folder(label, root)
    lfolder = lesson_folder(g, sfolder, date, f"{lstart:%H-%M}")
    # Повторная обработка (после сбоя) перезаписывает те же документы, а не создаёт новые
    doc = lambda tid: f"https://docs.google.com/document/d/{tid}"
    t_url = doc(g.upsert_html_doc(f"{date} {lstart:%H-%M} {student} — расшифровка",
                                  transcript_html(segs, student, date, vid), lfolder))
    n_url = doc(g.upsert_html_doc(f"{date} {lstart:%H-%M} {student} — конспект",
                                  notes_html(a, student, date, time_range, vid, t_url), lfolder))

    # 3. Таблица статистики тем
    sid = g.stats_sheet(cfg["stats_sheet_name"], root)
    tab = student_tab(g, sid, student, sid_) if bound else label
    if not bound:
        g.ensure_student_tab(sid, tab)
    moment = (lambda t: f'=HYPERLINK("{video_url(vid, hms_to_sec(t["start"]))}","{t["start"]}")') if vid \
        else (lambda t: t["start"])
    rows = [[date, t["title"], moment(t), f'=HYPERLINK("{n_url}","конспект")'] for t in a["topics"]] or \
           [[date, "(темы не выделены)", "", f'=HYPERLINK("{n_url}","конспект")']]
    if any(d == n_url.rsplit("/", 1)[1] for _, _, d in g.read_topics(sid, tab)):
        log.info("%s: темы этого урока уже в «%s» — не дублирую", label, cfg["stats_sheet_name"])
    else:
        g.append_topics(sid, tab, rows)
    if bound and student != cfg["unknown_student"]:
        try:
            update_student_stats(g, student, sfolder, sid, tab)
        except Exception as e:  # noqa: BLE001 — урок уже сохранён, статистика соберётся в следующий раз
            log.warning("%s: не удалось обновить «%s»: %s", student, STATS_DOC, e)

    # 3а. Журнал Log в таблице учеников (цену и баланс считают формулы таблицы)
    if sid_:
        try:
            log_lesson(g, cfg, date, sid_, round(duration / 60), lfolder)
        except Exception as e:  # noqa: BLE001 — допишется командой migrate-ids
            log.warning("%s: не удалось записать урок в Log: %s", label, e)

    # 4. YouTube: название и плейлист ученика
    if video and cfg["rename_on_youtube"]:
        title = a.get("lesson_title") or (a["topics"][0]["title"] if a["topics"] else "занятие")
        g.rename_video(video, f"{date} {student} — {title}")
    if video and cfg["add_to_playlist"] and bound and student != cfg["unknown_student"]:
        pl = student_playlist(g, student, sid_)
        if not g.in_playlist(pl, vid):
            g.add_to_playlist(pl, vid)

    return {"status": "done", "student": student, "student_id": sid_, "bound": bound,
            "date": date, "notes": n_url, "folder": folder_url(lfolder),
            "transcript": t_url, "topics": [t["title"] for t in a["topics"]],
            "duration": hms(duration)}


def lesson_folder_name(date: str, hhmm: str, taken: dict[str, set[str]]) -> str:
    """Папка урока: «2026-12-05»; если эта папка уже занята другим уроком дня — «2026-12-05 17-08».

    taken: название папки → времена уроков, чьи документы в ней лежат.
    """
    return date if taken.get(date, set()) <= {hhmm} else f"{date} {hhmm}"


def doc_times(g: Google, folder_id: str) -> set[str]:
    return {m.group(2) for f in g.children(folder_id, DOC_MIME) if (m := DOC_RE.match(f["name"]))}


def lesson_folder(g: Google, sfolder: str, date: str, hhmm: str) -> str:
    lessons = g.folder(LESSONS_FOLDER, sfolder)
    plain = g.folder(date, lessons, create=False)
    taken = {date: doc_times(g, plain)} if plain else {}
    return g.folder(lesson_folder_name(date, hhmm, taken), lessons)


def student_lessons(g: Google, sfolder: str) -> list[dict]:
    """Уроки ученика по папкам Занятия/<дата>: название, папка, конспект, расшифровка."""
    lessons_root = g.folder(LESSONS_FOLDER, sfolder, create=False)
    out = []
    for f in g.children(lessons_root, FOLDER_MIME) if lessons_root else []:
        lesson = {"name": f["name"], "folder_id": f["id"], "date": f["name"][:10], "hhmm": "",
                  "notes_id": None, "transcript_id": None}
        for d in g.children(f["id"], DOC_MIME):
            if m := DOC_RE.match(d["name"]):
                lesson["date"], lesson["hhmm"] = m.group(1), m.group(2)
                lesson["notes_id" if m.group(3) == "конспект" else "transcript_id"] = d["id"]
        out.append(lesson)
    return sorted(out, key=lambda x: (x["date"], x["hhmm"]))


def notes_section(text: str) -> str:
    """Раздел «Заметки об ученике» из текста конспекта (что получалось и где были трудности)."""
    i = text.find("Заметки об ученике")
    return " ".join(text[i + len("Заметки об ученике"):].split()) if i >= 0 else ""


def student_stats_html(student: str, lessons: list[dict], rows: list[tuple]) -> str:
    e = html.escape
    link = lambda l: (f'<a href="https://drive.google.com/drive/folders/{l["folder_id"]}">'
                      f'{e(l["name"])}</a>' if l.get("folder_id") else e(l["name"]))
    by_notes = {l["notes_id"]: l for l in lessons if l.get("notes_id")}
    by_date = {}
    for l in lessons:
        by_date.setdefault(l["date"], l)
    topics: dict[str, list] = {}               # тема → [(дата, урок)] в порядке прохождения
    lesson_topics: dict[str, list[str]] = {}
    for date, title, doc_id in rows:
        lesson = by_notes.get(doc_id) or by_date.get(date)
        topics.setdefault(title, []).append((date, lesson))
        if lesson and title not in lesson_topics.setdefault(lesson["name"], []):
            lesson_topics[lesson["name"]].append(title)

    last = lessons[-1] if lessons else None
    parts = [f"<h1>Статистика ученика: {e(student)}</h1>",
             f"<p>Уроков: <b>{len(lessons)}</b><br>"
             f"Последний урок: {link(last) if last else '—'}<br>"
             f"Тем пройдено: {len(topics)}<br>"
             f"Обновлено: {dt.datetime.now():%Y-%m-%d %H:%M}</p>"]

    notes = [l for l in reversed(lessons) if l.get("notes")]
    parts.append("<h2>Трудности и ошибки</h2>")
    parts.append("<p><i>Из раздела «Заметки об ученике» в конспектах (анализ Claude), "
                 "сначала последние уроки.</i></p>")
    parts.append("".join(f"<p><b>{link(l)}</b>: {e(l['notes'])}</p>" for l in notes)
                 or "<p>Пока нет заметок.</p>")

    parts.append("<h2>Пройденные темы</h2>")
    if topics:
        cells = "".join(
            f"<tr><td>{e(t)}</td><td>{len(seen)}</td><td>"
            + ", ".join(link(l) if l else e(d) for d, l in seen) + "</td></tr>"
            for t, seen in topics.items())
        parts.append("<table border='1' cellpadding='4'><tr><th>Тема</th><th>Раз</th>"
                     f"<th>Уроки</th></tr>{cells}</table>")
    else:
        parts.append("<p>Пока нет тем.</p>")

    parts.append("<h2>Уроки</h2><ul>")
    for l in reversed(lessons):
        note = (f' — <a href="https://docs.google.com/document/d/{l["notes_id"]}">конспект</a>'
                if l.get("notes_id") else "")
        ts = ", ".join(e(t) for t in lesson_topics.get(l["name"], []))
        parts.append(f"<li>{link(l)}{note}{': ' + ts if ts else ''}</li>")
    parts.append("</ul>")
    return "<html><meta charset='utf-8'><body>" + "".join(parts) + "</body></html>"


def collect_stats(g: Google, student: str, sid: str, lessons: list[dict],
                  tab: str | None = None) -> tuple[str, int]:
    """HTML «Статистики ученика» и число разных тем (tab — вкладка в «Статистике тем»)."""
    for l in lessons:
        l["notes"] = notes_section(g.export_text(l["notes_id"])) if l.get("notes_id") else ""
    rows = g.read_topics(sid, tab or student)
    return student_stats_html(student, lessons, rows), len({t for _, t, _ in rows})


def update_student_stats(g: Google, student: str, sfolder: str, sid: str,
                         tab: str | None = None) -> str:
    stats_html, n = collect_stats(g, student, sid, student_lessons(g, sfolder), tab)
    return g.upsert_html_doc(STATS_DOC, stats_html, sfolder)


def cmd_migrate_folders(cfg: dict, dry_run: bool) -> None:
    """Перенести конспекты и расшифровки в Занятия/<Ученик>/Занятия/<дата урока>/.

    Документы только меняют папку (id и все ссылки прежние), ничего не удаляется.
    Опустевшие «Конспекты» и «Расшифровки» отправляются в корзину Диска.
    """
    g = Google()
    root = g.folder(cfg["drive_root_folder"], "root")
    sid = g.stats_sheet(cfg["stats_sheet_name"], root)
    print(("Проверка (ничего не меняю)" if dry_run else "Перенос") +
          f" в папке «{cfg['drive_root_folder']}»")
    total = trashed = 0
    for student in sorted(g.children(root, FOLDER_MIME), key=lambda f: f["name"]):
        name, sfolder = student["name"], student["id"]
        old = {f["name"]: f["id"] for f in g.children(sfolder, FOLDER_MIME)
               if f["name"] in OLD_SUBFOLDERS}
        docs, skipped = [], []
        for where, fid in [("", sfolder)] + [(n + "/", i) for n, i in old.items()]:
            for d in g.children(fid, DOC_MIME):
                if m := DOC_RE.match(d["name"]):
                    docs.append({**d, "parent": fid, "where": where,
                                 "date": m.group(1), "hhmm": m.group(2), "kind": m.group(3)})
                elif where:
                    skipped.append(where + d["name"])
        existing = student_lessons(g, sfolder)
        taken = {l["name"]: doc_times(g, l["folder_id"]) for l in existing}
        if not docs and not old and (name == cfg["unknown_student"] or not existing):
            continue
        print(f"\n{name}:")
        lessons_root = None if dry_run else g.folder(LESSONS_FOLDER, sfolder)
        planned: dict[tuple, dict] = {}
        for d in sorted(docs, key=lambda x: (x["date"], x["hhmm"], x["kind"])):
            key = (d["date"], d["hhmm"])
            if key not in planned:
                folder = lesson_folder_name(d["date"], d["hhmm"], taken)
                taken.setdefault(folder, set()).add(d["hhmm"])
                planned[key] = {"name": folder, "date": d["date"], "hhmm": d["hhmm"],
                                "folder_id": None if dry_run else g.folder(folder, lessons_root),
                                "notes_id": None, "transcript_id": None}
            lesson = planned[key]
            lesson["notes_id" if d["kind"] == "конспект" else "transcript_id"] = d["id"]
            print(f"  {d['where']}{d['name']}  →  {LESSONS_FOLDER}/{lesson['name']}/")
            if not dry_run:
                g.move(d["id"], lesson["folder_id"], d["parent"])
            total += 1
        for path in skipped:
            print(f"  ! {path} — не похож на конспект или расшифровку, оставляю на месте")
        for sub, fid in old.items():
            moved = {d["id"] for d in docs if d["parent"] == fid}
            rest = [f for f in g.children(fid) if f["id"] not in moved] if dry_run else g.children(fid)
            if rest:
                print(f"  ! папка «{sub}» не пустая ({len(rest)} файл.), оставляю")
            else:
                print(f"  папка «{sub}» опустеет → в корзину Диска")
                if not dry_run:
                    g.drive.files().update(fileId=fid, body={"trashed": True}).execute()
                trashed += 1
        if name == cfg["unknown_student"]:
            continue
        if dry_run:
            known = {l["name"] for l in existing}
            lessons = sorted(existing + [l for l in planned.values() if l["name"] not in known],
                             key=lambda x: (x["date"], x["hhmm"]))
            _, n_topics = collect_stats(g, name, sid, lessons)
            exists = any(f["name"] == STATS_DOC for f in g.children(sfolder, DOC_MIME))
            print(f"  «{STATS_DOC}»: {'обновлю' if exists else 'создам'} — уроков {len(lessons)}, "
                  f"тем {n_topics}, заметок о трудностях {sum(1 for l in lessons if l.get('notes'))}")
        else:
            update_student_stats(g, name, sfolder, sid)
            print(f"  «{STATS_DOC}» собрана")
    print(f"\nИтого документов: {total}, папок в корзину: {trashed}" +
          (" (запусти без --dry-run, чтобы перенести)" if dry_run and (total or trashed) else ""))


def cmd_migrate_ids(cfg: dict, dry_run: bool) -> None:
    """Папки учеников, плейлисты и вкладки → «Имя (S-xxx)»; обработанные уроки → журнал Log.

    Ничего не удаляет. Повторный запуск безопасен: уже переименованное и уже внесённое пропускается.
    """
    if not cfg.get("students_sheet_id"):
        sys.exit("В config.json не задан students_sheet_id (таблица Students).")
    g = Google()
    students = students_list(g, cfg)
    unknown = cfg["unknown_student"]
    print(("Проверка (ничего не меняю)" if dry_run else "Изменения") +
          f": в листе Students учеников — {len(students)}")

    def resolve(title: str, what: str) -> tuple[str, str] | None:
        """Ученик для объекта с таким названием или None (с объяснением)."""
        sid = title_id(title)
        if sid:
            hit = [x for x in students if x[0] == sid]
        else:
            hit = find_student(students, base_name(title))
        if len(hit) == 1:
            return hit[0]
        print(f"  ! {what} «{title}»: " + ("нет в Students" if not hit else
              "в Students несколько: " + ", ".join(i for i, _ in hit)) + " — оставляю как есть")
        return None

    changes = 0
    # 1. Папки на Диске
    root = g.folder(cfg["drive_root_folder"], "root")
    print(f"\nПапки в «{cfg['drive_root_folder']}»:")
    bound: list[tuple[str, str, str]] = []                # (Student ID, имя, id папки)
    for f in sorted(g.children(root, FOLDER_MIME), key=lambda x: x["name"]):
        if f["name"] == unknown or not (st := resolve(f["name"], "папка")):
            continue
        want = student_label(st[1], st[0])
        bound.append((st[0], st[1], f["id"]))
        if f["name"] == want:
            print(f"  {want} — уже так")
            continue
        print(f"  {f['name']}  →  {want}")
        changes += 1
        if not dry_run:
            g.drive.files().update(fileId=f["id"], body={"name": want}).execute()

    # 2. Вкладки «Статистики тем»
    ssid = g.stats_sheet(cfg["stats_sheet_name"], root)
    print(f"\nВкладки «{cfg['stats_sheet_name']}»:")
    for t in [x["properties"]["title"] for x in
              g.sheets.spreadsheets().get(spreadsheetId=ssid).execute()["sheets"]]:
        if t in ("Сводка", unknown) or not (st := resolve(t, "вкладка")):
            continue
        want = student_label(st[1], st[0])
        if t == want:
            print(f"  {want} — уже так")
            continue
        print(f"  {t}  →  {want}   (и подпись в «Сводке»)")
        changes += 1
        if not dry_run:
            g.rename_tab(ssid, t, want)

    # 3. Плейлисты YouTube
    print("\nПлейлисты YouTube:")
    for pl in g.playlists():
        t = pl["snippet"]["title"]
        if not (title_id(t) or t.startswith("Занятия — ")):
            continue                                          # чужие плейлисты не трогаем
        name = t.removeprefix("Занятия — ")
        if name == unknown or not (st := resolve(name, "плейлист")):
            continue
        want = student_label(st[1], st[0])
        if t == want:
            print(f"  {want} — уже так")
            continue
        print(f"  {t}  →  {want}")
        changes += 1
        if not dry_run:
            g.rename_playlist(pl, want)

    # 4. Журнал Log: уже обработанные уроки
    durations = {}
    for rec in load_state().values():
        m = re.search(r"/document/d/([\w-]+)", rec.get("notes") or "")
        if m and rec.get("duration"):
            hh, mm, ss = map(int, rec["duration"].split(":"))
            durations[m.group(1)] = round((hh * 3600 + mm * 60 + ss) / 60)
    _, log_rows = g.table(cfg["students_sheet_id"], "Log")
    logged = " ".join(c for r in log_rows for c in r)
    print("\nЖурнал Log (таблица Students):")
    added = 0
    lessons = sorted(((l, sid, name) for sid, name, fid in bound for l in student_lessons(g, fid)),
                     key=lambda x: (x[0]["date"], x[0]["hhmm"]))   # в журнал — по порядку дат
    for l, sid, name in lessons:
            if l["folder_id"] in logged:
                print(f"  {l['date']} {sid} {name} — уже в журнале")
                continue
            minutes = durations.get(l.get("notes_id"))
            print(f"  + {l['date']} | {sid} | lesson | "
                  f"{minutes if minutes is not None else '? (длительность неизвестна)'} мин | "
                  f"{folder_url(l['folder_id'])}")
            added += 1
            if not dry_run:
                log_lesson(g, cfg, l["date"], sid, minutes, l["folder_id"])
    print(f"\nИтого: переименований {changes}, строк в Log {added}" +
          (" (запусти без --dry-run, чтобы применить)" if dry_run and (changes or added) else ""))


def run_one(state: dict, key: str, cfg: dict, fn) -> None:
    rec = state.get(key, {})
    attempts = rec.get("attempts", 0) + 1
    try:
        result = fn()
    except Exception as e:  # noqa: BLE001
        log.error("%s: ошибка: %s\n%s", key, e, traceback.format_exc())
        result = {"status": "failed" if attempts >= cfg["max_attempts"] else "error",
                  "reason": str(e)[:500]}
    # Ожидание обработки YouTube — не ошибка, попытку не считаем
    result["attempts"] = rec.get("attempts", 0) if result["status"] == "wait" else attempts
    result["checked"] = dt.datetime.now().isoformat(timespec="seconds")
    state[key] = result
    save_state(state)
    log.info("%s: %s %s", key, result["status"], result.get("reason") or result.get("notes", ""))


def cmd_run(cfg: dict, force: bool = False) -> None:
    lock = open(LOCK_FILE, "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.info("Уже идёт другой запуск — выхожу")
        return
    try:
        g = Google()
    except NeedLogin as e:
        log.error("%s — нужен повторный вход", e)
        notify("Помощник занятий: нужен вход в Google",
               f"{e}. Запусти в терминале: ~/lesson-helper/helper.sh auth")
        return
    try:
        g.ensure_next_broadcast(cfg)
    except Exception as e:  # noqa: BLE001
        log.error("Не удалось подготовить следующую трансляцию: %s", e)
        notify("Помощник занятий", f"Не удалось подготовить трансляцию на YouTube: {e}")
    state = load_state()
    since = parse_time(cfg["start_from"])
    model_holder: dict = {}
    now = dt.datetime.now(dt.timezone.utc)
    window_open = force or in_process_hours(cfg)

    def allowed(key: str, ended: dt.datetime) -> bool:
        """Вне ночного окна запись ждёт — если только не ждёт уже слишком долго."""
        if window_open or now - ended > dt.timedelta(hours=cfg["max_wait_hours"]):
            return True
        if state.get(key, {}).get("status") != "postponed":
            state[key] = {**state.get(key, {}), "status": "postponed"}
            save_state(state)
            log.info("%s: обработка отложена до %s", key, cfg["process_hours"])
        return False

    recordings = [r for r in local_recordings(cfg) if r[1] >= since]
    broadcasts = sorted(g.completed_broadcasts(), key=lambda x: x["snippet"].get("actualStartTime", ""))
    for b in broadcasts:
        vid = b["id"]
        st = b["snippet"].get("actualStartTime")
        if not st or parse_time(st) < since:
            continue
        if state.get(vid, {}).get("status") in ("done", "failed", "skipped"):
            # обработано (например, по YouTube до того, как запись OBS появилась) — запись не нужна
            if state[vid]["status"] == "done":
                local = matching_recording(parse_time(st), recordings)
                if local and is_finished(local[2]):
                    remove_recording(local[0], cfg)
            continue
        ended = parse_time(b["snippet"].get("actualEndTime") or st)
        if not allowed(vid, ended):
            continue
        run_one(state, vid, cfg, lambda: process(g, b, cfg, model_holder, recordings))

    # Записи OBS без трансляции на YouTube: YouTube ничего не записал — делаем конспект сами
    starts = [parse_time(b["snippet"]["actualStartTime"]) for b in broadcasts
              if b["snippet"].get("actualStartTime")]
    for path, start, end in recordings:
        key = f"local:{path.name}"
        if not path.exists() or state.get(key, {}).get("status") in ("done", "failed", "skipped"):
            continue
        if any(abs(s - start) <= dt.timedelta(minutes=5) for s in starts):
            continue  # у записи есть трансляция — она обработана выше
        if not is_finished(end, cfg["orphan_recording_minutes"]):
            continue  # YouTube мог ещё не закрыть трансляцию — подождём
        if not allowed(key, end):
            continue
        run_one(state, key, cfg, lambda: process_local(g, path, start, end, cfg, model_holder))


def cmd_status(cfg: dict) -> None:
    from zoneinfo import ZoneInfo
    g = Google()
    state = load_state()
    tz = ZoneInfo(cfg["timezone"])
    since = parse_time(cfg["start_from"])
    for b in g.completed_broadcasts(15):
        st = b["snippet"].get("actualStartTime")
        if not st:
            continue
        start = parse_time(st)
        end = parse_time(b["snippet"].get("actualEndTime") or st)
        ev = g.lesson_event(start, end, cfg)
        who = student_name(ev["summary"]) if ev else cfg["unknown_student"]
        mark = {"postponed": f"ждёт ночи ({cfg['process_hours']})",
                "skipped": "пропущен вручную"}.get(state.get(b["id"], {}).get("status"), state.get(b["id"], {}).get("status")) or ("пропуск (до start_from)" if start < since else "новая")
        print(f"{start.astimezone(tz):%Y-%m-%d %H:%M}  {b['id']}  {who:<15} {mark}  | {b['snippet']['title']}")


# ---------------------------------------------------------------- OBS по календарю
def obs_client(cfg: dict):
    """Подключение к OBS (obs-websocket). None — OBS закрыт или сервер выключен."""
    import glob
    import obsws_python as obs
    logging.getLogger("obsws_python").setLevel(logging.WARNING)  # иначе пишет пароль в журнал
    paths = [cfg["obs_ws_config"]] if cfg.get("obs_ws_config") else (
        glob.glob(str(HOME / "snap/obs-studio/*/.config/obs-studio/plugin_config/obs-websocket/config.json"))
        + glob.glob(str(HOME / ".config/obs-studio/plugin_config/obs-websocket/config.json"))
        + glob.glob(str(HOME / ".var/app/com.obsproject.Studio/config/obs-studio/plugin_config/"
                        "obs-websocket/config.json")))
    confs = []
    for p in paths:
        try:
            c = json.loads(Path(p).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if c.get("server_enabled"):
            confs.append((Path(p).expanduser().stat().st_mtime, c))
    if not confs:
        return None
    c = max(confs, key=lambda x: x[0])[1]
    try:
        return obs.ReqClient(host="localhost", port=c.get("server_port", 4455),
                             password=c.get("server_password", "") if c.get("auth_required", True) else "",
                             timeout=5)
    except Exception:  # noqa: BLE001 — OBS не запущен
        return None


def obs_state() -> dict:
    if OBS_STATE_FILE.exists():
        return json.loads(OBS_STATE_FILE.read_text(encoding="utf-8"))
    return {}


def save_obs_state(st: dict) -> None:
    OBS_STATE_FILE.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")


def obs_window(ev: dict, cfg: dict, st: dict) -> tuple[dt.datetime, dt.datetime]:
    """Когда включать и выключать трансляцию для занятия (с учётом продления)."""
    start = parse_time(ev["start"]["dateTime"]) + dt.timedelta(minutes=cfg["obs_start_after_min"])
    stop = (parse_time(ev["end"]["dateTime"]) - dt.timedelta(minutes=cfg["obs_stop_before_end_min"])
            + dt.timedelta(minutes=st.get("extend", {}).get(ev["id"], 0)))
    return start, stop


def obs_warn(ev: dict, stop: dt.datetime, cfg: dict) -> None:
    """Уведомление перед выключением с кнопкой «Продлить» (ждёт ответа в фоне)."""
    import subprocess
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(cfg["timezone"])
    text = (f"«{ev.get('summary', 'Занятие')}»: трансляция и запись выключатся в "
            f"{stop.astimezone(tz):%H:%M}. Продлить: helper.sh obs extend")
    mins = cfg["obs_extend_min"]
    script = (f'a=$(notify-send -u critical -a "Помощник занятий" -w '
              f'-A "extend=Продлить на {mins} мин" "Занятие заканчивается" "$1"); '
              f'[ "$a" = extend ] && "$2" obs extend {mins}')
    try:
        subprocess.Popen(["bash", "-c", script, "obs-warn", text, str(BASE / "helper.sh")],
                         start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        notify("Занятие заканчивается", text)


def obs_stop(client, g: "Google | None") -> None:
    """Выключить трансляцию и запись; трансляцию на YouTube завершить сразу."""
    import time
    if client.get_stream_status().output_active:
        client.stop_stream()
    if client.get_record_status().output_active:
        client.stop_record()
    for _ in range(20):  # ждём, пока OBS действительно остановится
        if not client.get_stream_status().output_active and not client.get_record_status().output_active:
            break
        time.sleep(1)
    if g is None:
        return
    # С автостопом YouTube закрывает трансляцию сам, но не сразу. Если следующее занятие
    # начнётся раньше, поток уйдёт в старую трансляцию — поэтому завершаем её явно.
    try:
        for b in g.yt.liveBroadcasts().list(part="id,status", broadcastStatus="active",
                                            maxResults=10).execute().get("items", []):
            if b["status"].get("lifeCycleStatus") == "live":
                g.yt.liveBroadcasts().transition(broadcastStatus="complete", id=b["id"],
                                                 part="id").execute()
                log.info("OBS: трансляция %s на YouTube завершена", b["id"])
    except Exception as e:  # noqa: BLE001
        log.warning("OBS: не удалось завершить трансляцию на YouTube: %s", e)


def obs_plan(events: list[dict], now: dt.datetime, cfg: dict, st: dict) -> tuple[dict | None, dict | None]:
    """Текущее занятие (внутри окна трансляции) и следующее."""
    current = nxt = None
    for ev in sorted(events, key=lambda e: e["start"]["dateTime"]):
        start, stop = obs_window(ev, cfg, st)
        if start <= now < stop and current is None:
            current = ev
        elif now < start and nxt is None:
            nxt = ev
    return current, nxt


def cmd_obs(cfg: dict, args: list[str]) -> None:
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(cfg["timezone"])
    now = dt.datetime.now(dt.timezone.utc)
    with open(OBS_LOCK_FILE, "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        st = obs_state()
        if args and args[0] == "extend":
            ev_id = st.get("active_event")
            if not ev_id:
                print("Сейчас нет занятия, которое ведёт помощник — продлевать нечего.")
                return
            mins = int(args[1]) if len(args) > 1 else cfg["obs_extend_min"]
            st.setdefault("extend", {})[ev_id] = st.get("extend", {}).get(ev_id, 0) + mins
            st.setdefault("warned", {}).pop(ev_id, None)
            save_obs_state(st)
            stop = parse_time(st["active_end"]) + dt.timedelta(minutes=st["extend"][ev_id])
            msg = f"Продлено на {mins} мин: выключу в {stop.astimezone(tz):%H:%M}"
            print(msg)
            notify("Занятие продлено", msg)
            return
        if not cfg.get("obs_auto") and not (args and args[0] == "status"):
            return
        g = Google()
        events = g.lesson_events(now - dt.timedelta(hours=6), now + dt.timedelta(hours=18), cfg)
        current, nxt = obs_plan(events, now, cfg, st)
        client = obs_client(cfg)
        if args and args[0] == "status":
            print(f"Автоматика: {'включена' if cfg.get('obs_auto') else 'выключена (obs_auto)'}")
            print(f"OBS: {'на связи' if client else 'нет связи (закрыт или WebSocket выключен)'}")
            if client:
                print(f"  трансляция: {'идёт' if client.get_stream_status().output_active else 'нет'}, "
                      f"запись: {'идёт' if client.get_record_status().output_active else 'нет'}")
            for name, ev in (("Сейчас", current), ("Дальше", nxt)):
                if ev:
                    a, b = obs_window(ev, cfg, st)
                    print(f"{name}: {ev.get('summary')} — включу {a.astimezone(tz):%d.%m %H:%M}, "
                          f"выключу {b.astimezone(tz):%H:%M}")
            return
        if client is None:
            if current and st.get("no_obs_notified") != current["id"]:
                notify("Открой OBS", f"Идёт занятие «{current.get('summary')}», а OBS не отвечает — "
                                     "трансляция и запись не включены.")
                st["no_obs_notified"] = current["id"]
                save_obs_state(st)
            return
        streaming = client.get_stream_status().output_active
        recording = client.get_record_status().output_active
        active = st.get("active_event")

        # Занятие, которое вёл помощник, закончилось (или началось следующее) — выключаем
        if active and (current is None or current["id"] != active):
            if streaming or recording:
                log.info("OBS: выключаю трансляцию и запись (занятие закончилось)")
                obs_stop(client, g)
                streaming = recording = False
            st.pop("active_event", None)
            st.pop("active_end", None)

        if current:
            cid = current["id"]
            if st.get("active_event") != cid and cid not in st.get("handled", []):
                if streaming:  # включено вручную — дальше ведём сами
                    log.info("OBS: трансляция уже идёт, веду её как «%s»", current.get("summary"))
                else:
                    log.info("OBS: включаю трансляцию и запись — «%s»", current.get("summary"))
                    try:
                        g.ensure_next_broadcast(cfg)
                    except Exception as e:  # noqa: BLE001
                        log.warning("OBS: не удалось подготовить трансляцию на YouTube: %s", e)
                    client.start_stream()
                if not recording:
                    client.start_record()
                st["active_event"] = cid
                st["active_end"] = (parse_time(current["end"]["dateTime"])
                                    - dt.timedelta(minutes=cfg["obs_stop_before_end_min"])).isoformat()
                # Включаем один раз: если остановил вручную посреди занятия — не включаем снова
                st["handled"] = (st.get("handled", []) + [cid])[-50:]
            if st.get("active_event") == cid:
                _, stop = obs_window(current, cfg, st)
                if now >= stop - dt.timedelta(minutes=cfg["obs_warn_min"]) \
                        and st.get("warned", {}).get(cid) != stop.isoformat():
                    obs_warn(current, stop, cfg)
                    st.setdefault("warned", {})[cid] = stop.isoformat()
        save_obs_state(st)


def cmd_check(cfg: dict) -> None:
    ok = True
    files = [(CLIENT_SECRET, "client_secret.json из Google Cloud"),
             (CLAUDE_TOKEN_FILE, "токен подписки Claude (claude setup-token)")]
    files += [(a["token"], f"доступ: {a['title']} (helper.sh auth)") for a in ACCESS.values()]
    for k, a in ACCESS.items():
        if "client" in a:
            print(f"{'✓' if a['client'].exists() else '!'} отдельный ключ для «{a['title']}»: "
                  f"{a['client'] if a['client'].exists() else 'нет, используется общий (см. README)'}")
    for f, what in files:
        print(f"{'✓' if f.exists() else '✗'} {what}: {f}")
        ok &= f.exists()
    if all(a["token"].exists() for a in ACCESS.values()):
        try:
            g = Google()
            print(f"✓ YouTube: найдено завершённых трансляций — {len(g.completed_broadcasts(5))}")
            cal = g.cal.calendars().get(calendarId="primary").execute()
            print(f"✓ Календарь: {cal.get('timeZone')}")
            root = g.folder(cfg["drive_root_folder"], "root")
            print(f"✓ Диск: папка «{cfg['drive_root_folder']}» — https://drive.google.com/drive/folders/{root}")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"✗ Google: {e}")
    try:
        r = run_claude("Отвечай одним словом.", "Работает?", cfg, timeout=120)
        print(f"✓ Claude ({cfg['claude_model']}): {str(r).strip()[:40]}")
    except Exception as e:  # noqa: BLE001
        ok = False
        print(f"✗ Claude: {e}")
    print("\nВсё готово." if ok else "\nЕсть что настроить (см. ✗ выше).")


def main() -> None:
    BASE.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.FileHandler(LOG_FILE, encoding="utf-8"), logging.StreamHandler()],
    )
    cfg = load_config()
    cmd = sys.argv[1] if len(sys.argv) > 1 else "run"
    if cmd == "auth":
        kinds = sys.argv[2:] or list(ACCESS)
        for i, kind in enumerate(kinds, 1):
            print(f"\nШаг {i} из {len(kinds)}: {ACCESS[kind]['title']}")
            creds = google_creds(kind, interactive=True)
            if kind == "youtube":
                from googleapiclient.discovery import build
                ch = build("youtube", "v3", credentials=creds, cache_discovery=False) \
                    .channels().list(part="snippet", mine=True).execute().get("items", [])
                got = ch[0]["id"] if ch else None
                if got and not cfg["youtube_channel_id"]:
                    cfg["youtube_channel_id"] = got
                    saved = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
                    saved["youtube_channel_id"] = got
                    CONFIG_FILE.write_text(json.dumps(saved, ensure_ascii=False, indent=2),
                                           encoding="utf-8")
                if got != cfg["youtube_channel_id"]:
                    ACCESS[kind]["token"].unlink(missing_ok=True)
                    sys.exit(f"✗ Выбран канал «{ch[0]['snippet']['title'] if ch else '?'}», а нужен "
                             f"{cfg['youtube_channel_id']}. Запусти снова и выбери канал занятий: "
                             "~/lesson-helper/helper.sh auth youtube")
                print(f"✓ Канал: {ch[0]['snippet']['title']}")
            print(f"✓ Доступ «{ACCESS[kind]['title']}» сохранён.")
        print("\nВсё. Проверка: ~/lesson-helper/helper.sh check")
    elif cmd == "check":
        cmd_check(cfg)
    elif cmd == "status":
        cmd_status(cfg)
    elif cmd == "run":
        cmd_run(cfg, force="--now" in sys.argv[2:])
    elif cmd == "migrate-ids":
        cmd_migrate_ids(cfg, dry_run="--dry-run" in sys.argv[2:])
    elif cmd == "migrate-folders":
        cmd_migrate_folders(cfg, dry_run="--dry-run" in sys.argv[2:])
    elif cmd == "obs":
        try:
            cmd_obs(cfg, sys.argv[2:])
        except NeedLogin as e:
            log.error("%s — нужен повторный вход", e)
    elif cmd == "prepare":
        # Лёгкая проверка (таймер каждые 2 минуты): следующая трансляция должна быть готова,
        # даже если занятия идут одно за другим.
        try:
            Google().ensure_next_broadcast(cfg)
        except NeedLogin as e:
            log.error("%s — нужен повторный вход", e)
        except Exception as e:  # noqa: BLE001
            log.error("Не удалось подготовить следующую трансляцию: %s", e)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
