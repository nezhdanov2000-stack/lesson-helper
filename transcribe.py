"""Расшифровка занятия в текст (faster-whisper, русский язык).

Использование:
  ~/lesson-notes/transcribe.sh "https://youtu.be/XXXX"     # видео с YouTube
  ~/lesson-notes/transcribe.sh "путь/к/записи.mp4"         # локальный файл

Для ссылки: скачивается только звук во временную папку, после расшифровки он
удаляется. Текст сохраняется в ~/lesson-notes/transcripts/.
Для файла: .txt и .srt кладутся рядом с записью.
"""
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import numpy as np
from faster_whisper import WhisperModel

TRANSCRIPTS = Path.home() / "lesson-notes" / "transcripts"


def ts(seconds: float, srt: bool = False) -> str:
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    if srt:
        ms = int((seconds - int(seconds)) * 1000)
        return f"{h:02}:{m:02}:{s:02},{ms:03}"
    return f"{h:02}:{m:02}:{s:02}"


def safe_name(text: str) -> str:
    return re.sub(r'[\\/:*?"<>|\n]+', " ", text).strip()[:120] or "video"


def download_audio(url: str, tmp: Path) -> tuple[Path, str]:
    """Скачивает только звуковую дорожку. Возвращает (файл, базовое имя)."""
    ytdlp = [str(Path(sys.executable).with_name("yt-dlp")), "--no-playlist", "--no-warnings"]
    node = shutil.which("node") or next(
        iter(sorted(Path.home().glob(".nvm/versions/node/*/bin/node"))), None)
    if node:
        ytdlp += ["--js-runtimes", f"node:{node}"]

    res = subprocess.run(
        ytdlp + ["--print", "%(upload_date>%Y-%m-%d)s %(title)s", "--skip-download", url],
        capture_output=True, text=True,
    )
    if res.returncode != 0:
        err = res.stderr.strip().splitlines()[-1] if res.stderr.strip() else "неизвестная ошибка"
        if "live event has ended" in err or "will begin" in err or "is live" in err:
            sys.exit("YouTube ещё не выложил запись трансляции (идёт обработка). "
                     "Попробуй позже — обычно от нескольких минут до часа после эфира.")
        sys.exit(f"Не удалось открыть видео: {err}")
    meta = res.stdout.strip().splitlines()[-1]
    print(f"Видео: {meta}\nСкачиваю звук (без видео)…", flush=True)
    subprocess.run(
        ytdlp + ["-q", "-f", "bestaudio/best", "-o", str(tmp / "audio.%(ext)s"), url],
        check=True,
    )
    audio = next(tmp.glob("audio.*"))
    print(f"Звук: {audio.stat().st_size / 1e6:.1f} МБ (временный, будет удалён)")
    return audio, safe_name(meta)


def load_model() -> WhisperModel:
    try:
        model = WhisperModel("large-v3", device="cuda", compute_type="int8_float16")
        print("Модель загружена на видеокарту")
    except Exception as e:  # нет CUDA / не хватает памяти видеокарты
        print(f"Видеокарта недоступна ({e}), считаю на процессоре — будет медленнее")
        model = WhisperModel("large-v3", device="cpu", compute_type="int8")
    return model


def transcribe_segments(model: WhisperModel, src: Path, verbose: bool = True,
                        language: str | None = "ru"):
    """Возвращает (список (start, end, text), длительность в секундах).
    language=None — язык речи определяется автоматически."""
    # Звук достаём системным ffmpeg: 16 кГц, моно, float32
    raw = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-i", str(src),
         "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
        check=True, capture_output=True,
    ).stdout
    audio = np.frombuffer(raw, dtype=np.float32)
    segments, info = model.transcribe(audio, language=language, vad_filter=True, beam_size=5)
    if verbose:
        print(f"Длительность: {ts(info.duration)}")
    out = []
    for seg in segments:
        text = seg.text.strip()
        if verbose:
            print(f"[{ts(seg.start)}] {text}", flush=True)
        out.append((seg.start, seg.end, text))
    return out, info.duration


def transcribe(model: WhisperModel, src: Path, out_base: Path) -> None:
    t0 = time.time()
    segs, _ = transcribe_segments(model, src)
    txt_lines, srt_blocks = [], []
    for i, (start, end, text) in enumerate(segs, 1):
        txt_lines.append(f"[{ts(start)}] {text}")
        srt_blocks.append(f"{i}\n{ts(start, True)} --> {ts(end, True)}\n{text}\n")

    txt = out_base.with_name(out_base.name + ".txt")
    srt = out_base.with_name(out_base.name + ".srt")
    txt.write_text("\n".join(txt_lines) + "\n", encoding="utf-8")
    srt.write_text("\n".join(srt_blocks), encoding="utf-8")
    print(f"\nГотово за {time.time() - t0:.0f} с:\n  {txt}\n  {srt}")


def main() -> None:
    if len(sys.argv) < 2:
        sys.exit('Укажи ссылку или файл: transcribe.sh "https://youtu.be/..."')
    arg = sys.argv[1]

    if re.match(r"https?://", arg):
        TRANSCRIPTS.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="lesson-audio-") as tmp:
            audio, name = download_audio(arg, Path(tmp))
            transcribe(load_model(), audio, TRANSCRIPTS / name)
        print("Временный звук удалён.")
    else:
        src = Path(arg).expanduser()
        if not src.exists():
            sys.exit(f"Файл не найден: {src}")
        transcribe(load_model(), src, src.with_suffix(""))


if __name__ == "__main__":
    main()
