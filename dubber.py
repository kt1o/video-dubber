"""
Переозвучка видео: Whisper (текст + таймкоды) -> Yandex SpeechKit (мужской голос) -> ffmpeg.

Запуск без окна, для проверки:
    python dubber.py input.mp4 [output.mp4]
"""
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import requests

def _find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    import imageio_ffmpeg  # тянет с собой готовый ffmpeg.exe
    return imageio_ffmpeg.get_ffmpeg_exe()


FFMPEG = _find_ffmpeg()
SR = 48000           # частота, в которой собираем звук
MAX_SPEED = 1.6      # максимальное ускорение речи SpeechKit, чтобы влезть в таймкод
log = logging.getLogger("dubber")


@dataclass
class Segment:
    idx: int
    start: float
    end: float
    text: str


# ---------- ffmpeg / wav helpers ----------

_NOWINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def run(cmd):
    p = subprocess.run([str(c) for c in cmd], capture_output=True, text=True,
                       encoding="utf-8", errors="ignore", creationflags=_NOWINDOW)
    if p.returncode != 0:
        raise RuntimeError(f"{cmd[0]} упал: {p.stderr[-800:]}")
    return p.stdout


def probe_duration(path) -> float:
    import av
    with av.open(str(path)) as c:
        if c.duration:
            return c.duration / 1_000_000
        st = c.streams.video[0] if c.streams.video else c.streams.audio[0]
        return float(st.duration * st.time_base)


def has_audio(path) -> bool:
    import av
    with av.open(str(path)) as c:
        return len(c.streams.audio) > 0


def probe_video(path) -> tuple[int, int, float]:
    """Ширина и высота кадра (уже с учётом поворота с телефона) и fps."""
    import av
    with av.open(str(path)) as c:
        rate = c.streams.video[0].average_rate
    fps = float(rate) if rate else 30.0
    p = subprocess.run([FFMPEG, "-hide_banner", "-i", str(path), "-frames:v", "1",
                        "-vf", "showinfo", "-f", "null", "-"], capture_output=True, text=True, creationflags=_NOWINDOW,
                       encoding="utf-8", errors="ignore")
    m = re.search(r" s:(\d+)x(\d+)", p.stderr)
    if not m:
        raise RuntimeError("Не смог прочитать размер видео")
    return int(m.group(1)), int(m.group(2)), (fps if 1 < fps < 121 else 30.0)


def build_prank(video, png, total_dur, workdir: Path):
    """
    Кадры анимации свиньи одинакового размера (прозрачный холст на весь экран):
    свинья растёт и проявляется, к середине видео — на весь экран.
    Отдаём ffmpeg списком concat с длительностями — так работает в любой версии ffmpeg.
    """
    from PIL import Image
    W, H, _ = probe_video(video)
    pig = Image.open(png).convert("RGBA")
    pw, ph = pig.size
    k_full = min(W / pw, H / ph)
    cw, ch = max(2, int(pw * k_full)) // 2 * 2, max(2, int(ph * k_full)) // 2 * 2
    half = max(0.5, total_dur / 2)
    steps = int(max(10, min(120, half * 4)))
    d = workdir / "pig"
    d.mkdir(exist_ok=True)
    lines = ["ffconcat version 1.0"]
    for i in range(steps + 1):
        t = half * i / steps
        grow = min(1.0, 0.1 + 0.9 * t / half)
        alpha = min(1.0, t / (half * 0.7))
        w, h = max(1, int(pw * k_full * grow)), max(1, int(ph * k_full * grow))
        frame = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        if alpha > 0:
            p = pig.resize((w, h), Image.LANCZOS)
            if alpha < 1:
                p.putalpha(p.getchannel("A").point(lambda v: int(v * alpha)))
            frame.alpha_composite(p, ((cw - w) // 2, (ch - h) // 2))
        name = f"p{i:03d}.png"
        frame.save(d / name, compress_level=1)
        lines.append(f"file '{name}'")
        lines.append(f"duration {half / steps if i < steps else 1:.4f}")
    lines.append(f"file 'p{steps:03d}.png'")
    lst = d / "list.txt"
    lst.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return lst


def extract_audio(video, out_wav, channels=1, sr=16000):
    run([FFMPEG, "-y", "-i", video, "-vn", "-ac", channels, "-ar", sr,
         "-c:a", "pcm_s16le", out_wav])
    return out_wav


def read_wav(path) -> np.ndarray:
    """float32, форма (n,) для моно или (n, ch)."""
    with wave.open(str(path), "rb") as w:
        ch = w.getnchannels()
        data = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
    return data.reshape(-1, ch) if ch > 1 else data


def write_wav(path, samples: np.ndarray, sr=SR):
    s = np.clip(samples, -1, 1)
    ch = 1 if s.ndim == 1 else s.shape[1]
    with wave.open(str(path), "wb") as w:
        w.setnchannels(ch)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes((s * 32767).astype("<i2").tobytes())


def trim_silence(x: np.ndarray, thr=0.01, pad=0.03) -> np.ndarray:
    idx = np.where(np.abs(x) > thr)[0]
    if len(idx) == 0:
        return x[:0]
    p = int(pad * SR)
    return x[max(0, idx[0] - p): idx[-1] + p]


def atempo(x: np.ndarray, factor: float) -> np.ndarray:
    """Ускорить звук без изменения высоты (ffmpeg atempo)."""
    if abs(factor - 1) < 0.01 or len(x) == 0:
        return x
    with tempfile.TemporaryDirectory() as d:
        a, b = Path(d, "a.wav"), Path(d, "b.wav")
        write_wav(a, x)
        chain, f = [], factor
        while f > 2.0:
            chain.append("atempo=2.0")
            f /= 2.0
        chain.append(f"atempo={f:.4f}")
        run([FFMPEG, "-y", "-i", a, "-filter:a", ",".join(chain), b])
        return read_wav(b)


# ---------- распознавание ----------

_whisper = None
_whisper_name = None


def group_sentences(words, max_len=20.0, pause=0.9) -> list[Segment]:
    """
    Склеивает слова в целые предложения: граница — точка/вопрос/восклицание,
    длинная пауза, а для очень длинных кусков — запятая. Так фраза не рвётся посередине.
    words: объекты со start, end, word.
    """
    out, cur = [], []

    def flush():
        if cur:
            text = "".join(w.word for w in cur).strip()
            if text and "\ufffd" not in text:  # битые символы = галлюцинация Whisper
                out.append(Segment(len(out) + 1, cur[0].start, cur[-1].end, text))
        cur.clear()

    for i, w in enumerate(words):
        cur.append(w)
        t = w.word.strip()
        nxt = words[i + 1] if i + 1 < len(words) else None
        dur = w.end - cur[0].start
        gap = (nxt.start - w.end) if nxt else 0
        # пауза режет фразу, только если дальше правда новое предложение (заглавная буква):
        # после заставки/музыки Whisper ставит первому слову кривые таймкоды, и выходит ложная пауза
        nxt_txt = nxt.word.strip() if nxt else ""
        new_sentence = bool(nxt_txt) and nxt_txt[0].isupper()
        if (t.endswith((".", "!", "?", "…"))
                or (gap > pause and new_sentence)
                or (dur > max_len * 0.6 and t.endswith((",", ";", ":")))
                or dur > max_len):
            flush()
    flush()
    return out


def transcribe(wav_path, model_size="large-v3-turbo", language="ru", progress=None) -> list[Segment]:
    global _whisper, _whisper_name
    from faster_whisper import WhisperModel
    if _whisper is None or _whisper_name != model_size:
        log.info("Загружаю Whisper %s…", model_size)
        _whisper = WhisperModel(model_size, device="cpu", compute_type="int8",
                                cpu_threads=os.cpu_count() or 4)
        _whisper_name = model_size
    # отдаём готовый массив звука, а не путь: так faster-whisper не лезет в PyAV
    # (у faster-whisper это ломается на новом av)
    audio = read_wav(wav_path)
    if audio.ndim > 1:
        audio = audio.mean(axis=1)
    segs, info = _whisper.transcribe(audio, language=language or None, beam_size=5,
                                     vad_filter=True, word_timestamps=True,
                                     condition_on_previous_text=True)
    words = []
    for s in segs:
        if progress:
            progress(s.end, info.duration)
        words.extend(w for w in (s.words or []) if w.word.strip())
    return group_sentences(words)


def format_transcript(segs: list[Segment]) -> str:
    return "\n".join(f"{s.idx}. {s.text}" for s in segs)


def apply_edits(segs: list[Segment], text: str, full=False) -> tuple[list[Segment], int]:
    """
    Принимает текст вида «3. новый текст». Можно прислать только изменённые строки.
    Пустой текст после номера — фраза удаляется. Строка без номера дописывается к предыдущей.
    """
    by_idx = {s.idx: s for s in segs}
    edits: dict[int, str] = {}
    cur = None
    for line in text.splitlines():
        m = re.match(r"^\s*(\d+)\s*[.)]\s?(.*)$", line)
        if m and int(m.group(1)) in by_idx:
            cur = int(m.group(1))
            edits[cur] = m.group(2).strip()
        elif cur is not None and line.strip():
            edits[cur] = (edits[cur] + " " + line.strip()).strip()
    for i, t in edits.items():
        by_idx[i].text = t
    if full:  # весь текст целиком: удалённые строки = удалённые фразы
        segs = [s for s in segs if s.idx in edits]
    return [s for s in segs if s.text.strip()], len(edits)


# ---------- синтез ----------

def split_text(text: str, limit: int = 230) -> list[str]:
    """Режет длинный текст на куски не длиннее limit: сначала по . ! ? ; :, потом по запятым, потом по пробелам."""
    text = text.strip()
    if len(text) <= limit:
        return [text]
    for pat in (r"(?<=[.!?…;:])\s+", r"(?<=,)\s+|\s+(?=—|–)", r"\s+"):
        pieces = [p for p in re.split(pat, text) if p.strip()]
        if len(pieces) < 2:
            continue
        out, cur = [], ""
        for p in pieces:
            cand = f"{cur} {p}".strip()
            if len(cand) <= limit:
                cur = cand
            else:
                if cur:
                    out.append(cur)
                cur = p
        if cur:
            out.append(cur)
        res = []
        for chunk in out:  # кусок всё ещё длинный — режем мельче
            res.extend(split_text(chunk, limit) if len(chunk) > limit else [chunk])
        return res
    return [text[i:i + limit] for i in range(0, len(text), limit)]


V1_VOICES = {"filipp", "ermil", "zahar", "jane", "omazh", "alena", "marina", "madirus", "madi_ru"}
LIVETTS_VOICES = {"denis", "sergey", "vasily", "sofia", "vera", "irina"}


class SpeechKit:
    """Yandex SpeechKit. Старые голоса — через API v1, новые (denis, alexander, …) — через API v3."""
    URL_V1 = "https://tts.api.cloud.yandex.net/speech/v1/tts:synthesize"
    URL_V3 = "https://tts.api.cloud.yandex.net/tts/v3/utteranceSynthesis"

    def __init__(self, api_key, voice="denis", folder_id=None, emotion=None, lang="ru-RU"):
        self.api_key, self.voice, self.folder_id = api_key, voice, folder_id
        self.emotion, self.lang = emotion, lang
        self.chars = 0  # сколько символов отправили (за них платим)
        self._cache = {}

    def _headers(self):
        h = {"Authorization": (f"Bearer {self.api_key}" if self.api_key.startswith("t1.")
                               else f"Api-Key {self.api_key}")}
        if self.folder_id:
            h["x-folder-id"] = self.folder_id
        return h

    def _post(self, url, **kw):
        for attempt in range(4):
            r = requests.post(url, headers=self._headers(), timeout=120, **kw)
            if r.status_code == 200:
                return r
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            raise RuntimeError(f"SpeechKit {r.status_code}: {r.text[:400]}")

    def synth(self, text: str, speed: float = 1.0) -> np.ndarray:
        if self.voice in V1_VOICES:
            return self._synth_v1(text, speed)
        # v3: синтезируем один раз на обычной скорости, ускоряем сами — не платим дважды
        if text not in self._cache:
            parts = split_text(text, 200)  # у v3/LiveTTS ограничение на длину одного запроса
            pause = np.zeros(int(0.08 * SR), np.float32)
            audio = []
            for i, p in enumerate(parts):
                if i:
                    audio.append(pause)
                audio.append(trim_silence(self._synth_v3(p)) if len(parts) > 1 else self._synth_v3(p))
            self._cache[text] = np.concatenate(audio)
        return atempo(self._cache[text], speed)

    def _synth_v1(self, text, speed):
        data = {"text": text, "lang": self.lang, "voice": self.voice,
                "format": "lpcm", "sampleRateHertz": str(SR), "speed": f"{speed:.2f}"}
        if self.folder_id:
            data["folderId"] = self.folder_id
        if self.emotion:
            data["emotion"] = self.emotion
        r = self._post(self.URL_V1, data=data)
        self.chars += len(text)
        return np.frombuffer(r.content, dtype="<i2").astype(np.float32) / 32768

    def _synth_v3(self, text):
        import base64
        import json
        hints = [{"voice": self.voice}]
        if self.emotion:
            hints.append({"role": self.emotion})
        body = {"text": text, "hints": hints,
                "outputAudioSpec": {"containerAudio": {"containerAudioType": "WAV"}}}
        if self.voice in LIVETTS_VOICES:
            body["model"] = "livetts"
        r = self._post(self.URL_V3, json=body)
        # ответ — несколько JSON подряд, в каждом кусок аудио в base64 (ищем audioChunk.data где угодно)
        def chunks(o):
            if isinstance(o, dict):
                ac = o.get("audioChunk")
                if isinstance(ac, dict) and ac.get("data"):
                    yield ac["data"]
                for k, v in o.items():
                    if k != "audioChunk":
                        yield from chunks(v)
            elif isinstance(o, list):
                for v in o:
                    yield from chunks(v)

        dec, pos, raw, txt = json.JSONDecoder(), 0, bytearray(), r.text
        while pos < len(txt):
            while pos < len(txt) and txt[pos].isspace():
                pos += 1
            if pos >= len(txt):
                break
            obj, pos = dec.raw_decode(txt, pos)
            if isinstance(obj, dict) and obj.get("error"):
                raise RuntimeError(f"SpeechKit: {obj['error']}")
            for c in chunks(obj):
                raw += base64.b64decode(c)
        if not raw:
            raise RuntimeError(f"SpeechKit вернул пустой ответ: {txt[:300]}")
        self.chars += len(text)
        # WAV любой частоты -> моно 48 кГц через ffmpeg
        with tempfile.TemporaryDirectory() as d:
            src, dst = Path(d, "in.wav"), Path(d, "out.wav")
            src.write_bytes(bytes(raw))
            run([FFMPEG, "-y", "-i", src, "-ac", 1, "-ar", SR, "-c:a", "pcm_s16le", dst])
            return read_wav(dst)


def dub_segments(segs: list[Segment], tts, total_dur: float, progress=None) -> np.ndarray:
    """Озвучивает фразы и раскладывает их по таймкодам. Возвращает моно-дорожку."""
    voice = np.zeros(int((total_dur + 0.5) * SR), dtype=np.float32)
    for i, s in enumerate(segs):
        if progress:
            progress(i + 1, len(segs))
        next_start = segs[i + 1].start if i + 1 < len(segs) else total_dur
        slot = max(0.4, next_start - s.start - 0.05)

        clip = trim_silence(tts.synth(s.text))
        d = len(clip) / SR
        if d > slot:  # не влезает — просим Яндекс говорить быстрее
            clip = trim_silence(tts.synth(s.text, speed=min(MAX_SPEED, d / slot * 1.03)))
            d = len(clip) / SR
            if d > slot:  # всё ещё длинно — дожимаем ffmpeg (не больше чем вдвое)
                clip = atempo(clip, min(d / slot, 2.0))

        a = int(s.start * SR)
        if a + len(clip) > len(voice):
            voice = np.concatenate([voice, np.zeros(a + len(clip) - len(voice), np.float32)])
        voice[a:a + len(clip)] += clip
    return voice


# ---------- фон и сборка ----------

def demucs_available() -> bool:
    try:
        import demucs  # noqa: F401
        return True
    except ImportError:
        return False


def background_track(video, workdir: Path, mode: str):
    """Звук видео без голоса (музыка/шумы) или None, если фон не нужен."""
    if mode == "auto":
        mode = "demucs" if demucs_available() else "mute"
    if mode != "demucs":
        return None
    orig = extract_audio(video, workdir / "orig.wav", channels=2, sr=44100)
    run([sys.executable, "-m", "demucs", "--two-stems=vocals", "-n", "htdemucs",
         "-o", workdir / "sep", orig])
    nv = workdir / "sep" / "htdemucs" / "orig" / "no_vocals.wav"
    bg = workdir / "bg.wav"
    run([FFMPEG, "-y", "-i", nv, "-ac", 2, "-ar", SR, "-c:a", "pcm_s16le", bg])
    return read_wav(bg)


def mux(video, voice: np.ndarray, bg, out_path, total_dur, workdir: Path,
        voice_gain=1.0, bg_gain=0.8, prank_png=None):
    n = int(total_dur * SR)
    v = np.zeros(n, np.float32)
    v[:min(n, len(voice))] = voice[:n]
    mix = np.repeat(v[:, None], 2, axis=1) * voice_gain
    if bg is not None:
        m = min(n, len(bg))
        mix[:m] += bg[:m] * bg_gain
    peak = np.abs(mix).max() if len(mix) else 0
    if peak > 0.98:
        mix *= 0.98 / peak
    mix_path = workdir / "mix.wav"
    write_wav(mix_path, mix)
    tail = ["-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", out_path]
    if prank_png:
        lst = build_prank(video, prank_png, total_dur, workdir)
        run([FFMPEG, "-y", "-i", video, "-f", "concat", "-safe", "0", "-i", lst, "-i", mix_path,
             "-filter_complex",
             "[1:v]format=rgba[pig];"
             "[0:v][pig]overlay=x=(W-w)/2:y=(H-h)/2:eof_action=repeat,format=yuv420p[v]",
             "-map", "[v]", "-map", "2:a:0", "-t", f"{total_dur:.3f}",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "23"] + tail)
        return out_path
    base = [FFMPEG, "-y", "-i", video, "-i", mix_path, "-map", "0:v:0", "-map", "1:a:0"]
    try:
        run(base + ["-c:v", "copy"] + tail)
    except RuntimeError:  # кодек видео не лезет в mp4 — перекодируем
        run(base + ["-c:v", "libx264", "-preset", "veryfast", "-crf", "23"] + tail)
    return out_path


# ---------- CLI ----------

def main():
    from dotenv import load_dotenv
    load_dotenv()
    logging.basicConfig(level=logging.INFO)
    if len(sys.argv) < 2:
        print("python dubber.py input.mp4 [output.mp4]")
        return
    src = Path(sys.argv[1])
    dst = Path(sys.argv[2]) if len(sys.argv) > 2 else src.with_name(src.stem + "_dub.mp4")
    work = Path(tempfile.mkdtemp(prefix="dub_"))
    try:
        dur = probe_duration(src)
        segs = transcribe(extract_audio(src, work / "asr.wav"),
                          os.getenv("ASR_MODEL", "large-v3-turbo"), os.getenv("WHISPER_LANG", "ru"))
        print(format_transcript(segs))
        tts = SpeechKit(os.environ["YANDEX_API_KEY"], os.getenv("TTS_VOICE", "denis"),
                        os.getenv("YANDEX_FOLDER_ID") or None, os.getenv("TTS_EMOTION", "casual") or None)
        voice = dub_segments(segs, tts, dur, lambda i, n: print(f"\rОзвучка {i}/{n}", end=""))
        print()
        bg = background_track(src, work, os.getenv("BACKGROUND", "auto"))
        prank = Path(__file__).with_name("pig.png") if os.getenv("PRANK", "0") == "1" else None
        mux(src, voice, bg, dst, dur, work, prank_png=prank)
        print(f"Готово: {dst}  (символов SpeechKit: {tts.chars})")
    finally:
        shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    main()
