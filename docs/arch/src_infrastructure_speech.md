# `src/infrastructure/speech` — локальное распознавание речи

Голосовой ввод композера: короткая запись из браузера превращается в текст,
который пользователь видит в поле ввода **до** отправки. Аудио не сохраняется:
байты живут в памяти одного HTTP-запроса, в БД и S3 не попадают.

## Почему локально

`faster-whisper` на CTranslate2 (`int8`, CPU). Облачный STT отправил бы голос
пользователя третьей стороне и потребовал бы ключ в конфиге стенда; браузерный
Web Speech API — тоже внешний сервис. Локальная модель держит приватность и
работает без сети после первой загрузки весов.

## Настройки (`SpeechConfig`, префикс `SPEECH_`)

| Поле | Дефолт | Смысл |
|---|---|---|
| `enabled` | `true` | выключенный маршрут отвечает `503 speech_unavailable` |
| `model` | `small` | ~500 MB в памяти; `medium`/`large` на 4 ядрах дают паузу, читаемую как зависание |
| `device` / `compute_type` | `cpu` / `int8` | `float16` на CPU запрещён инвариантом |
| `cpu_threads` | `4` | физические ядра i5-10300H: HT конкурирует с UI и worker |
| `num_workers` | `1` | один декодировщик на процесс |
| `beam_size` | `1` | жадный поиск: ширина луча не окупается на короткой фразе |
| `vad_filter` | `true` | отсечение тишины |
| `language` | `ru` | автоопределение на короткой фразе уводит в латиницу |
| `max_audio_bytes` / `max_audio_seconds` | 25 MB / 120 с | пределы записи; проверяются до и во время инференса |

Отдельного `config/speech.toml` нет и `SpeechConfig.config_files = ()` (файл не
читается): все значения — дефолты класса и env `SPEECH_*`. Стенд переопределяет
модель и потоки через `environment/.env.local`; шаблон ключей —
`environment/.env.local.sample`.

Модель загружается **лениво** и один раз на процесс (`WhisperTranscriber._load`
под блокировкой): старт UI не ждёт веса, первый голосовой ввод ждёт. Ошибка
загрузки кэшируется — повторный запрос не скачивает веса заново.

## Границы

- `WhisperTranscriber` синхронный: инференс блокирует поток, поэтому маршрут
  `/api/transcribe` уводит вызов в рабочий поток (`anyio.to_thread`), а не в
  event loop.
- Отказы типизированы: `SpeechUnavailableError` (503) и `SpeechRejectedError`
  с кодом (`unsupported_audio` 415, `too_large`/`too_long` 413,
  `empty_audio`/`empty_transcript` 422). Тишина — не пустой текст: клиент обязан
  сказать «не распознано».
- **Ранняя проверка длительности.** До загрузки модели и декодирования
  `WhisperTranscriber` читает длительность контейнера через PyAV
  (`av.open(BytesIO)`: `duration`/потоки, при отсутствии метаданных — demux по
  `pts` без декодирования) и отклоняет `too_long`. Метаданные бывают
  отсутствуют или неточны, поэтому post-check по `info.duration` и
  `segment.end` сохраняется.
- **Браузерный контракт.** `src/infrastructure/config/speech.py` — владелец `AUDIO_MIME_SUFFIXES`,
  `PREFERRED_RECORDING_MIME` и `DEFAULT_RECORDING_MIME`; разметка композера
  несёт `data-mic-max-seconds`, `data-mic-mime-type`, `data-mic-fallback-mime`
  и `data-mic-error-<code>` (подписи из i18n). `assets/mic.js` читает их из
  разметки и не хранит копий лимита, MIME или карты ошибок.
- Веса — кэш HuggingFace (`models--Systran--faster-whisper-*`); `download_root`
  и `local_files_only` задают офлайн-стенд.
- PyAV закреплён `<19`: `av 19.0.0` убрал `metadata_errors` из `av.open`, который
  faster-whisper 1.2 передаёт при декодировании, и запись падает на `TypeError`;
  версии 17.x/18.x аргумент сохраняют.

## HTTP-граница

`POST /api/transcribe` (`src/ui_reflex/auth/routes.py`): обязательный
`X-Sisyphus-CSRF`, серверная сессия, тело-стрим с обрывом на пределе размера,
ответ `{ok, text}` с `Cache-Control: no-store`. HTTP-граница работает с
прикладным фасадом `SpeechTranscriptionService` (`src/application/speech/`):
он отдаёт `max_audio_bytes` и `transcribe` через
`SpeechTranscriptionPort`, поэтому UI не читает `WhisperTranscriber.config` и
не зависит от инфраструктурного конфига. Модель и база не нужны, чтобы
отклонить запрос: проверки идут раньше инференса.

`TranscriptionAdmissionGate` ограничивает число одновременных распознаваний
(по умолчанию 1 слот, максимум 2). Занятый слот даёт быстрый `429` с
`Retry-After` до чтения тела и постановки в очередь; слот освобождается в
`finally` на всех ветках, включая `413` и ошибки. Общий лимит защищает
event loop и память UI-процесса от параллельных 25-МБ буферов; распределённый
per-principal rate limit остаётся эксплуатационным долгом.
