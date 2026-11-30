"""Помощник для занятий: YouTube → Календарь → расшифровка → Gemini → Google Диск.

Команды:
  helper.sh auth     — один раз: дать доступ к YouTube, Календарю и Диску
  helper.sh check    — проверить настройки и доступы
  helper.sh status   — показать последние трансляции и к какому ученику они относятся
  helper.sh run      — обработать новые завершённые трансляции (запускается по таймеру)
  helper.sh prepare  — только подготовить следующую трансляцию (таймер каждые 2 минуты)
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
CLIENT_SECRET = BASE / "client_secret.json"
GEMINI_KEY_FILE = BASE / "gemini_key.txt"
STATE_FILE = BASE / "state.json"
LOCK_FILE = BASE / ".lock"
LOG_FILE = BASE / "helper.log"

# Google не разрешает запрашивать YouTube и Диск в одном окне входа,
# поэтому доступов два, у каждого свой файл-токен.
ACCESS = {
    "youtube": {
        "title": "YouTube",
        "scopes": ["https://www.googleapis.com/auth/youtube.force-ssl"],  # список трансляций, названия, плейлисты
        "token": BASE / "token_youtube.json",
    },
    "workspace": {
        "title": "Календарь и Диск",
        "scopes": ["https://www.googleapis.com/auth/calendar.readonly",   # только чтение расписания
                   "https://www.googleapis.com/auth/drive.file"],         # только файлы, созданные помощником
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
    "rename_on_youtube": True,
    "add_to_playlist": True,
    "gemini_model": "gemini-3.8-flash",
    "gemini_fallback_models": ["gemini-3.7-flash", "gemini-3.6-flash", "gemini-3.5-flash"],
    "max_attempts": 20,
    # Название ключа трансляции в YouTube Studio (пусто — ключ последней трансляции)
    "stream_key_name": "",
}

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
    """'Аня ⭐️' → 'Аня', 'John 🇬🇧' → 'John'."""
    name = re.sub(r"[^\w\s\-.']", " ", summary or "", flags=re.UNICODE)
    return re.sub(r"\s+", " ", name).strip() or "Без имени"


def video_url(video_id: str, t: int | None = None) -> str:
    return f"https://youtu.be/{video_id}" + (f"?t={t}" if t else "")


# ---------------------------------------------------------------- Google
class NeedLogin(RuntimeError):
    pass


def google_creds(kind: str, interactive: bool = False):
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    acc = ACCESS[kind]
    token: Path = acc["token"]
    creds = None
    if token.exists() and not interactive:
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
        if not CLIENT_SECRET.exists():
            sys.exit(f"Нет файла {CLIENT_SECRET} — скачай его из Google Cloud (см. README).")
        print(f"\n=== Вход: {acc['title']} ===")
        flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), acc["scopes"])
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
    def lesson_event(self, start: dt.datetime, end: dt.datetime, cfg: dict) -> dict | None:
        early = dt.timedelta(minutes=cfg["early_start_minutes"])
        # Занятия бывают в разных календарях (основной, календарь платформы занятий и т. п.)
        calendars = [c["id"] for c in self.cal.calendarList().list().execute().get("items", [])
                     if c.get("selected", True) and "holiday" not in c["id"]] or ["primary"]
        events = []
        for cal_id in calendars:
            events += self.cal.events().list(
                calendarId=cal_id,
                timeMin=(start - dt.timedelta(hours=6)).isoformat(),
                timeMax=(end + dt.timedelta(hours=6)).isoformat(),
                singleEvents=True, orderBy="startTime", maxResults=100,
            ).execute().get("items", [])
        best, best_overlap = None, dt.timedelta(0)
        for ev in events:
            if ev.get("colorId") != cfg["lesson_color_id"] or "dateTime" not in ev.get("start", {}):
                continue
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
    def folder(self, name: str, parent: str | None = None) -> str:
        q = (f"name = '{name.replace(chr(39), chr(92) + chr(39))}' and "
             "mimeType = 'application/vnd.google-apps.folder' and trashed = false")
        if parent:
            q += f" and '{parent}' in parents"
        found = self.drive.files().list(q=q, spaces="drive", fields="files(id)").execute()["files"]
        if found:
            return found[0]["id"]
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

    def append_topics(self, sid: str, student: str, rows: list[list]) -> None:
        tab = "'" + student.replace("'", "''") + "'"
        self.sheets.spreadsheets().values().append(
            spreadsheetId=sid, range=f"{tab}!A:D", valueInputOption="USER_ENTERED",
            body={"values": rows},
        ).execute()


# ---------------------------------------------------------------- Gemini
def analyze(transcript: str, student: str, date: str, cfg: dict) -> dict:
    from google import genai
    from google.genai import types
    from pydantic import BaseModel

    class Topic(BaseModel):
        title: str
        start: str          # чч:мм:сс
        details: str

    class Analysis(BaseModel):
        lesson_title: str
        summary: str
        topics: list[Topic]
        key_points: list[str]
        homework: list[str]
        review_questions: list[str]
        student_notes: str

    if not GEMINI_KEY_FILE.exists():
        raise RuntimeError(f"Нет файла с ключом Gemini: {GEMINI_KEY_FILE}")
    client = genai.Client(api_key=GEMINI_KEY_FILE.read_text().strip(),
                          http_options=types.HttpOptions(timeout=180_000))
    prompt = f"""Ты помощник репетитора. Ниже расшифровка занятия с учеником {student} от {date}.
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
- student_notes: что получалось у ученика и где были трудности (если это слышно), иначе пустая строка.

Расшифровка:
{transcript}"""
    import time as _time
    models = [cfg["gemini_model"]] + [m for m in cfg.get("gemini_fallback_models", [])
                                      if m != cfg["gemini_model"]]
    last_err: Exception | None = None
    for attempt in range(3):
        for model in models:
            try:
                resp = client.models.generate_content(
                    model=model, contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json", response_schema=Analysis,
                        temperature=0.2),
                )
                log.info("Gemini: модель %s", model)
                return resp.parsed.model_dump() if resp.parsed else json.loads(resp.text)
            except Exception as e:  # noqa: BLE001 — перегрузка/лимит: пробуем следующую модель
                last_err = e
                log.warning("Gemini %s: %s", model, str(e)[:200])
        _time.sleep(30 * (attempt + 1))
    raise RuntimeError(f"Gemini недоступен: {last_err}")


# ---------------------------------------------------------------- документы
def notes_html(a: dict, student: str, date: str, time_range: str, video_id: str,
               transcript_url: str) -> str:
    e = html.escape
    li = lambda items: "".join(f"<li>{e(i)}</li>" for i in items)
    topics = "".join(
        f'<li><b>{e(t["title"])}</b> — <a href="{video_url(video_id, hms_to_sec(t["start"]))}">'
        f'{e(t["start"])}</a><br>{e(t["details"])}</li>' for t in a["topics"])
    parts = [
        f"<h1>{e(student)} — {e(date)}</h1>",
        f"<p>Время: {e(time_range)}<br>"
        f'Видео: <a href="{video_url(video_id)}">{video_url(video_id)}</a><br>'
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


def transcript_html(segs, student: str, date: str, video_id: str) -> str:
    e = html.escape
    lines = "".join(
        f'<p><a href="{video_url(video_id, int(s))}">[{hms(s)}]</a> {e(t)}</p>' for s, _, t in segs)
    return (f"<html><meta charset='utf-8'><body><h1>{e(student)} — {e(date)}: расшифровка</h1>"
            f"{lines}</body></html>")


# ---------------------------------------------------------------- обработка
def process(g: Google, b: dict, cfg: dict, model_holder: dict) -> dict:
    import transcribe as tr
    from zoneinfo import ZoneInfo

    vid = b["id"]
    start = parse_time(b["snippet"]["actualStartTime"])
    end = parse_time(b["snippet"].get("actualEndTime") or b["snippet"]["actualStartTime"])
    tz = ZoneInfo(cfg["timezone"])
    lstart, lend = start.astimezone(tz), end.astimezone(tz)
    date = lstart.strftime("%Y-%m-%d")
    time_range = f"{lstart:%H:%M}–{lend:%H:%M}"

    video = g.video(vid)
    if not video:
        return {"status": "wait", "reason": "видео пока не найдено"}
    upload = video["status"].get("uploadStatus")
    if upload in ("failed", "rejected", "deleted"):
        return {"status": "failed", "reason": f"YouTube не сохранил запись ({upload})"}
    # Полной обработки в Studio (превью, качества) ждать не нужно: звук записи трансляции
    # обычно доступен сразу после её завершения. Не получилось скачать — подождём.
    processed = upload == "processed"

    ev = g.lesson_event(start, end, cfg)
    student = student_name(ev["summary"]) if ev else cfg["unknown_student"]
    log.info("%s: %s %s → %s", vid, date, time_range, student)

    # 1. Звук с YouTube → текст (звук удаляется сразу после расшифровки)
    with tempfile.TemporaryDirectory(prefix="lesson-audio-") as tmp:
        try:
            audio, _ = tr.download_audio(video_url(vid), Path(tmp))
        except SystemExit as e:
            return {"status": "wait", "reason": str(e)}
        if "model" not in model_holder:
            model_holder["model"] = tr.load_model()
        segs, duration = tr.transcribe_segments(model_holder["model"], audio,
                                                verbose=False, language=None)
    expected = (end - start).total_seconds()
    if not processed and expected > 120 and duration < 0.9 * expected:
        return {"status": "wait",
                "reason": f"YouTube отдал неполную запись ({hms(duration)} из {hms(expected)})"}
    if not segs:
        return {"status": "done", "student": student, "reason": "в записи не найдено речи"}
    transcript = "\n".join(f"[{hms(s)}] {t}" for s, _, t in segs)

    # 2. Анализ Gemini
    a = analyze(transcript, student, date, cfg)

    # 3. Google Диск: папка ученика, расшифровка, конспект
    root = g.folder(cfg["drive_root_folder"])
    sfolder = g.folder(student, root)
    t_url = g.html_doc(f"{date} {lstart:%H-%M} {student} — расшифровка",
                       transcript_html(segs, student, date, vid), sfolder)
    n_url = g.html_doc(f"{date} {lstart:%H-%M} {student} — конспект",
                       notes_html(a, student, date, time_range, vid, t_url), sfolder)

    # 4. Таблица статистики тем
    sid = g.stats_sheet(cfg["stats_sheet_name"], root)
    g.ensure_student_tab(sid, student)
    rows = [[date, t["title"],
             f'=HYPERLINK("{video_url(vid, hms_to_sec(t["start"]))}","{t["start"]}")',
             f'=HYPERLINK("{n_url}","конспект")'] for t in a["topics"]] or \
           [[date, "(темы не выделены)", "", f'=HYPERLINK("{n_url}","конспект")']]
    g.append_topics(sid, student, rows)

    # 5. YouTube: название и плейлист ученика
    if cfg["rename_on_youtube"]:
        title = a.get("lesson_title") or (a["topics"][0]["title"] if a["topics"] else "занятие")
        g.rename_video(video, f"{date} {student} — {title}")
    if cfg["add_to_playlist"] and student != cfg["unknown_student"]:
        g.add_to_playlist(g.playlist_for(f"Занятия — {student}"), vid)

    return {"status": "done", "student": student, "date": date, "notes": n_url,
            "transcript": t_url, "topics": [t["title"] for t in a["topics"]],
            "duration": hms(duration)}


def cmd_run(cfg: dict) -> None:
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
    for b in sorted(g.completed_broadcasts(), key=lambda x: x["snippet"].get("actualStartTime", "")):
        vid = b["id"]
        st = b["snippet"].get("actualStartTime")
        if not st or parse_time(st) < since:
            continue
        rec = state.get(vid, {})
        if rec.get("status") in ("done", "failed"):
            continue
        attempts = rec.get("attempts", 0) + 1
        try:
            result = process(g, b, cfg, model_holder)
        except Exception as e:  # noqa: BLE001
            log.error("%s: ошибка: %s\n%s", vid, e, traceback.format_exc())
            result = {"status": "failed" if attempts >= cfg["max_attempts"] else "error",
                      "reason": str(e)[:500]}
        # Ожидание обработки YouTube — не ошибка, попытку не считаем
        result["attempts"] = rec.get("attempts", 0) if result["status"] == "wait" else attempts
        result["checked"] = dt.datetime.now().isoformat(timespec="seconds")
        state[vid] = result
        save_state(state)
        log.info("%s: %s %s", vid, result["status"], result.get("reason") or result.get("notes", ""))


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
        mark = state.get(b["id"], {}).get("status") or ("пропуск (до start_from)" if start < since else "новая")
        print(f"{start.astimezone(tz):%Y-%m-%d %H:%M}  {b['id']}  {who:<15} {mark}  | {b['snippet']['title']}")


def cmd_check(cfg: dict) -> None:
    ok = True
    files = [(CLIENT_SECRET, "client_secret.json из Google Cloud"),
             (GEMINI_KEY_FILE, "ключ Gemini API")]
    files += [(a["token"], f"доступ: {a['title']} (helper.sh auth)") for a in ACCESS.values()]
    for f, what in files:
        print(f"{'✓' if f.exists() else '✗'} {what}: {f}")
        ok &= f.exists()
    if all(a["token"].exists() for a in ACCESS.values()):
        try:
            g = Google()
            print(f"✓ YouTube: найдено завершённых трансляций — {len(g.completed_broadcasts(5))}")
            cal = g.cal.calendars().get(calendarId="primary").execute()
            print(f"✓ Календарь: {cal.get('timeZone')}")
            root = g.folder(cfg["drive_root_folder"])
            print(f"✓ Диск: папка «{cfg['drive_root_folder']}» — https://drive.google.com/drive/folders/{root}")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"✗ Google: {e}")
    if GEMINI_KEY_FILE.exists():
        try:
            from google import genai
            client = genai.Client(api_key=GEMINI_KEY_FILE.read_text().strip(),
                                  http_options=genai.types.HttpOptions(timeout=30_000))
            for model in [cfg["gemini_model"]] + cfg.get("gemini_fallback_models", []):
                try:
                    r = client.models.generate_content(model=model, contents="Ответь одним словом: работает?")
                    print(f"✓ Gemini ({model}): {r.text.strip()[:40]}")
                    break
                except Exception as e:  # noqa: BLE001
                    print(f"  … {model} сейчас недоступна ({str(e)[:60]}), пробую следующую")
            else:
                raise RuntimeError("ни одна модель не ответила")
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f"✗ Gemini: {e}")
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
        cmd_run(cfg)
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
