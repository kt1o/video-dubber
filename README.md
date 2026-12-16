# video-dubber

Re-voices a video with one synthetic voice: speech recognition → editable transcript → Yandex SpeechKit → a new video with the voice-over fitted to the original timing.

Built for a college group assignment where everyone had to re-voice their videos in the same male voice. Classmates get it as a zip and run it without installing anything by hand.

**[Русская версия ниже ↓](#переозвучка-видео)**

## How it works

1. **Transcribe.** [faster-whisper](https://github.com/SYSTRAN/faster-whisper) (`large-v3-turbo`) gets the text with word timestamps, then words are grouped into sentence-sized segments by pauses.
2. **Edit.** The transcript is shown in the window with line numbers. You fix recognition mistakes and the timing stays attached to each line.
3. **Synthesize.** Each segment is voiced by Yandex SpeechKit (API v1 or v3, with emotion). Long phrases are split at sentence boundaries.
4. **Fit to time.** Every phrase is trimmed of silence and placed at its original timestamp. If it doesn't fit before the next phrase, SpeechKit is asked to speak faster, and if that's still not enough, ffmpeg `atempo` squeezes it (up to 2×). The voice stays in sync with the picture.
5. **Mux.** ffmpeg puts the new track on the video. In console mode the original background (music, noises) can be kept by separating vocals with [Demucs](https://github.com/facebookresearch/demucs).

Setup is built for non-technical users: `start.bat` installs Python via winget if it's missing, creates a venv, falls back to PyPI mirrors if the default index is slow, and uses an HF mirror if the Whisper model can't be downloaded.

## Run

```bat
:: Windows: copy .env.example to .env, put your SpeechKit key there, then
start.bat
```

Console mode, no GUI:

```bash
pip install -r requirements.txt
python dubber.py input.mp4 [output.mp4]
```

**Stack:** Python, Tkinter, faster-whisper, Yandex SpeechKit, NumPy, ffmpeg, Demucs (optional).

---

# Переозвучка видео

Переозвучивает видео одним синтетическим голосом. Программа распознаёт речь, даёт поправить текст, озвучивает его через Yandex SpeechKit и собирает новое видео, где голос попадает в тайминг оригинала.

Сделана для группового задания в колледже: всем нужно было переозвучить свои видео одним и тем же мужским голосом. Одногруппники получают её архивом и запускают без ручной установки.

## Как пользоваться

1. Распакуй архив в любую папку (не запускай прямо из архива).
2. Скопируй `.env.example` в `.env` и впиши ключ SpeechKit (`YANDEX_API_KEY`).
3. Запусти `start.bat`. Если Python не установлен, программа поставит его сама и попросит запустить `start.bat` ещё раз. Первый запуск долгий: ставятся библиотеки, а при первом видео скачивается модель распознавания (~500 МБ).
4. «Выбрать видео» → подожди, пока появится текст.
5. Исправь ошибки в тексте (номера строк не трогай) → «Озвучить».
6. Готовое видео появится рядом с исходным с припиской `_озвучка`.

Видео до 15 минут обрабатывается примерно 10–20 минут, зависит от компьютера.

## Как устроено

- **Распознавание:** faster-whisper с таймкодами слов, слова собираются в фразы по паузам.
- **Правка:** текст можно исправить, тайминг остаётся привязан к строке.
- **Озвучка:** Yandex SpeechKit (API v1 и v3, с эмоцией), длинные фразы режутся по предложениям.
- **Подгонка:** тишина по краям обрезается, фраза ставится на свой таймкод. Если она не влезает до следующей, SpeechKit просят говорить быстрее, а если и этого мало, ffmpeg дожимает её через `atempo` (не больше чем вдвое).
- **Сборка:** ffmpeg кладёт новую дорожку на видео. В консольном режиме можно сохранить фон оригинала через Demucs.

Все настройки с пояснениями лежат в `.env.example`.
