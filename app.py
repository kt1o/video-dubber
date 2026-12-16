"""Переозвучка видео — окно. Запуск: start.bat (или python app.py)."""
import copy
import os
import queue
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
load_dotenv(HERE / ".env")

import dubber  # noqa: E402

API_KEY = os.getenv("YANDEX_API_KEY", "")
# один голос у всех; переопределить можно TTS_VOICE / TTS_EMOTION в .env
VOICE = os.getenv("TTS_VOICE", "denis")
EMOTION = os.getenv("TTS_EMOTION", "casual") or None
WHISPER_MODEL = os.getenv("ASR_MODEL", "large-v3-turbo")
WHISPER_LANG = os.getenv("WHISPER_LANG", "ru")
PRANK = os.getenv("PRANK", "0") == "1"
PIG = HERE / "pig.png"


def ensure_hf_mirror():
    """
    Готовит скачивание модели Whisper. Новый загрузчик HF (xet) ходит на свои серверы,
    которые в РФ часто не открываются, и молча виснет — отключаем его.
    Если сам файл модели с huggingface.co не качается — берём зеркало.
    """
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    os.environ.setdefault("HF_HUB_DOWNLOAD_TIMEOUT", "60")
    os.environ.setdefault("HF_HUB_ETAG_TIMEOUT", "20")
    if os.getenv("HF_ENDPOINT"):
        return
    import requests
    url = ("https://huggingface.co/mobiuslabsgmbh/faster-whisper-large-v3-turbo"
           "/resolve/main/model.bin")
    try:
        r = requests.get(url, timeout=8, stream=True, allow_redirects=True)
        ok = r.status_code == 200 and next(r.iter_content(65536), b"")
        r.close()
    except Exception:
        ok = False
    if not ok:
        os.environ["HF_ENDPOINT"] = "https://hf-mirror.com"


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.video: Path | None = None
        self.segs = []
        self.dur = 0.0
        self.work: Path | None = None
        self.out: Path | None = None
        self.busy = False

        root.title("Переозвучка видео")
        root.geometry("820x660")
        root.minsize(600, 450)

        top = ttk.Frame(root, padding=10)
        top.pack(fill="x")
        self.btn_open = ttk.Button(top, text="📂 Выбрать видео", command=self.choose)
        self.btn_open.pack(side="left")
        self.lbl_file = ttk.Label(top, text="Видео не выбрано", foreground="#666")
        self.lbl_file.pack(side="left", padx=10)

        bottom = ttk.Frame(root, padding=10)
        bottom.pack(fill="x", side="bottom")
        self.pbar = ttk.Progressbar(bottom, mode="determinate", maximum=100)
        self.pbar.pack(fill="x")
        self.lbl_status = ttk.Label(bottom, text="Выбери видео — я вытащу из него текст.")
        self.lbl_status.pack(anchor="w", pady=4)
        row = ttk.Frame(bottom)
        row.pack(fill="x")
        self.btn_dub = ttk.Button(row, text="🔊 Озвучить", command=self.dub, state="disabled")
        self.btn_dub.pack(side="left")
        self.btn_folder = ttk.Button(row, text="📁 Открыть папку с результатом",
                                     command=self.open_folder, state="disabled")
        self.btn_folder.pack(side="left", padx=8)

        mid = ttk.Frame(root, padding=(10, 0))
        mid.pack(fill="both", expand=True)
        ttk.Label(mid, text="Текст для озвучки. Исправь ошибки, номера в начале строк не трогай. "
                            "Чтобы убрать фразу, удали её строку целиком.",
                  wraplength=780).pack(anchor="w", pady=(0, 4))
        box = ttk.Frame(mid)
        box.pack(fill="both", expand=True)
        self.text = tk.Text(box, wrap="word", font=("Segoe UI", 11), undo=True)
        sb = ttk.Scrollbar(box, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        self.text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        if not API_KEY:
            messagebox.showwarning("Нет ключа", "В файле .env не указан YANDEX_API_KEY — "
                                                "озвучка работать не будет.")
        root.after(100, self.poll)

    # ---------- общение потоков с окном ----------
    def status(self, text, pct=None):
        self.q.put(("status", text, pct))

    def poll(self):
        try:
            while True:
                msg = self.q.get_nowait()
                kind = msg[0]
                if kind == "status":
                    self.lbl_status.config(text=msg[1])
                    if msg[2] is not None:
                        self.pbar["value"] = msg[2]
                elif kind == "transcript":
                    self.text.delete("1.0", "end")
                    self.text.insert("1.0", dubber.format_transcript(self.segs))
                    chars = sum(len(s.text) for s in self.segs)
                    self.lbl_status.config(text=f"Готово: {len(self.segs)} фраз, {chars} символов. "
                                                f"Поправь текст и жми «Озвучить».")
                    self.pbar["value"] = 100
                    self.set_busy(False)
                elif kind == "done":
                    self.out = msg[1]
                    self.lbl_status.config(text=f"Готово ✅ {self.out.name}  (потрачено символов: {msg[2]})")
                    self.pbar["value"] = 100
                    self.set_busy(False)
                    self.btn_folder.config(state="normal")
                elif kind == "error":
                    self.set_busy(False)
                    self.lbl_status.config(text="Ошибка — подробности в окне")
                    messagebox.showerror("Ошибка", msg[1])
        except queue.Empty:
            pass
        self.root.after(100, self.poll)

    def set_busy(self, busy):
        self.busy = busy
        self.btn_open.config(state="disabled" if busy else "normal")
        self.btn_dub.config(state="disabled" if busy or not self.segs else "normal")

    def run_bg(self, fn):
        def wrap():
            try:
                fn()
            except Exception as e:
                traceback.print_exc()
                self.q.put(("error", str(e)))
        self.set_busy(True)
        threading.Thread(target=wrap, daemon=True).start()

    # ---------- действия ----------
    def choose(self):
        path = filedialog.askopenfilename(
            title="Выбери видео",
            filetypes=[("Видео", "*.mp4 *.mov *.mkv *.avi *.webm *.m4v"), ("Все файлы", "*.*")])
        if not path:
            return
        self.video = Path(path)
        self.lbl_file.config(text=self.video.name, foreground="#000")
        self.segs = []
        self.text.delete("1.0", "end")
        self.btn_folder.config(state="disabled")
        if self.work:
            shutil.rmtree(self.work, ignore_errors=True)
        self.work = Path(tempfile.mkdtemp(prefix="dub_"))
        self.run_bg(self._transcribe)

    def _transcribe(self):
        if not dubber.has_audio(self.video):
            raise RuntimeError("В этом видео нет звука.")
        self.status("Достаю звук из видео…", 0)
        self.dur = dubber.probe_duration(self.video)
        wav = dubber.extract_audio(self.video, self.work / "asr.wav")
        self.status("Загружаю распознавалку…", 0)
        ensure_hf_mirror()
        started = threading.Event()
        if dubber._whisper is None:
            threading.Thread(target=self._watch_download, args=(started,), daemon=True).start()

        def prog(t, total):
            started.set()
            pct = min(100, t / max(total, 1) * 100)
            self.status(f"Распознаю речь… {int(pct)}%", pct)

        segs = dubber.transcribe(wav, WHISPER_MODEL, WHISPER_LANG, prog)
        if not segs:
            raise RuntimeError("Речи в видео не нашёл.")
        self.segs = segs
        self.q.put(("transcript",))

    def _watch_download(self, started: threading.Event):
        """Показывает, сколько модели уже скачано (загрузчик HF прогресс не пишет)."""
        root = Path(os.getenv("HF_HOME") or Path.home() / ".cache" / "huggingface")
        total_mb = 1620

        def size_mb():
            n = 0
            for p in [root / "hub" / "models--mobiuslabsgmbh--faster-whisper-large-v3-turbo"]:
                if p.exists():
                    for f in p.rglob("*"):
                        try:
                            if f.is_file() and not f.is_symlink():
                                n += f.stat().st_size
                        except OSError:
                            pass
            return n / 1024 / 1024

        last, last_t = size_mb(), time.time()
        while not started.wait(3):
            mb = size_mb()
            now = time.time()
            speed = max(0.0, (mb - last) / max(now - last_t, 0.1))
            last, last_t = mb, now
            if mb < 5:
                self.status("Загружаю распознавалку… (в первый раз она скачивается, ~1,6 ГБ)", 0)
            elif mb < total_mb * 0.98:
                eta = (total_mb - mb) / speed / 60 if speed > 0.05 else 0
                tail = f", осталось ~{eta:.0f} мин" if eta else ""
                self.status(f"Скачиваю распознавалку: {mb:.0f} из ~{total_mb} МБ "
                            f"({speed:.1f} МБ/с{tail}). Это один раз.", mb / total_mb * 100)
            else:
                self.status("Распознавалка скачана, запускаю…", 100)

    def dub(self):
        if not self.segs or self.busy:
            return
        segs, _ = dubber.apply_edits(copy.deepcopy(self.segs), self.text.get("1.0", "end"), full=True)
        if not segs:
            return messagebox.showwarning("Пусто", "Нечего озвучивать — текст пустой.")
        self._to_dub = segs
        self.run_bg(self._dub)

    def _dub(self):
        segs = self._to_dub
        tts = dubber.SpeechKit(API_KEY, VOICE, None, EMOTION)
        voice = dubber.dub_segments(
            segs, tts, self.dur,
            lambda i, n: self.status(f"Озвучиваю фразу {i} из {n}…", i / n * 80))
        self.status("Собираю видео… (длинное видео — пара минут)", 85)
        out = self.video.with_name(self.video.stem + "_озвучка.mp4")
        n = 2
        while out.exists():
            out = self.video.with_name(f"{self.video.stem}_озвучка_{n}.mp4")
            n += 1
        dubber.mux(self.video, voice, None, out, self.dur, self.work,
                   prank_png=PIG if PRANK and PIG.exists() else None)
        self.q.put(("done", out, tts.chars))

    def open_folder(self):
        if not self.out:
            return
        if sys.platform == "win32":
            subprocess.run(["explorer", "/select,", str(self.out)])
        else:
            subprocess.run(["xdg-open", str(self.out.parent)])


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    app = App(root)

    def on_close():
        if app.work:
            shutil.rmtree(app.work, ignore_errors=True)
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
