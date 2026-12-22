# Диагностика голосовых ответов Telegram

Эта диагностика отделяет **текст, который вернула модель**, от **фактического действия приложения**: локальный синтез, кодирование и отправку `sendVoice`.

Текстовый fallback не считается успешной голосовой заметкой. `last_result=connected` означает только успешный `getUpdates`; он не доказывает, что Piper, FFmpeg или Telegram отправили аудио.

## Что добавлено

- `app/tts.py` сохраняет безопасные `stage`, `code` и, где доступен, `exit_code` для ошибок Piper, Windows System.Speech, WAV, FFmpeg/libopus и проверки OGG/Opus.
- `app/telegram_adapter.py` записывает отдельный `voice_diagnostic` в локальный `/v1/status`:
  - `stage` — текущий этап;
  - `code` — безопасный код результата;
  - `outcome` — `voice_sent`, `text_fallback_sent`, `upload_uncertain` и другие состояния;
  - `exit_code` — код локального процесса, если он есть.
- Результат голосовой попытки не перезаписывается последующим успешным polling. Сырой stderr, исключения, пути, токены, allowlists и текст сообщений в диагностику не попадают.
- `run.ps1 -DiagnoseVoice` запускает локальную preflight через `app.voice_diagnostic`. Она не запускает второй AIC на порту `8000` и не делает Telegram-запрос.

Диагностические поля находятся только в локальном `/v1/status`. Публичная проекция `/v1/status/public` намеренно не включает их.

## Локальная проверка Piper / SAPI / FFmpeg

Откройте PowerShell **в корне проекта** и выполните новую команду:

```powershell
powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\run.ps1 -DiagnoseVoice
```

Это именно модульный запуск `python -m app.voice_diagnostic` через существующий `run.ps1`; не нужны Base64-скрипт, временный `.py` файл или `PYTHONPATH`. Скрипт читает локальный `.env`, но не печатает его значения. AIC можно оставить запущенным: вторая копия UI не создаётся.

Пример успешного безопасного вывода:

```text
Engine: piper_voice
Result: ogg_opus_valid
Stage: audio_validation
Audio bytes: ...
OK: local OGG/Opus synthesis passed; Telegram delivery is still untested.
```

`ogg_opus_valid` подтверждает только локальную цепочку **Piper/SAPI → WAV → FFmpeg/libopus → OGG/Opus**. Он ещё не подтверждает delivery в Telegram и совместимость конкретной пары `ru_RU-ruslan-medium.onnx` / `.onnx.json`.

При ошибке пришлите только безопасные строки `Result` (это код), `Stage` и `Exit code`, если они есть. Не присылайте полный лог, `.env`, токен, IDs, allowlists, пути или текст переписки.

## Как прочитать результат реального ответа

После успешной локальной preflight отправьте боту обычное текстовое сообщение и посмотрите в локальном `/v1/status` только:

```text
remote_channels.telegram.voice_engine
remote_channels.telegram.last_result
remote_channels.telegram.voice_diagnostic
```

| Поле / код | Что это означает |
|---|---|
| `stage=piper`, `code=piper_*` | Сбой на этапе местного Piper; сырой stderr скрыт. |
| `code=piper_native_crash` | Piper завершился с нативной Windows-ошибкой `0xC0000409`. Оба формата exit code (`3221226505` и `-1073740791`) распознаются автоматически; после краша FFmpeg не вызывается. Приложение может отправить текстовый fallback через Telegram, но voice note не создан. Попробуйте совместимый Windows Piper runtime. |
| `stage=voice_model` | Не найдена настроенная `.onnx`-модель. Проверьте локально её наличие и companion `.onnx.json`; это ещё не проверка совместимости. |
| `stage=ffmpeg`, `code=ffmpeg_*` | Piper/SAPI могли сработать, но FFmpeg/libopus не создал корректный файл. |
| `stage=wave_validation` или `audio_validation` | WAV/OGG/Opus не прошёл безопасную проверку размера или формата. |
| `stage=telegram_send_voice`, `code=voice_rejected` | Telegram явно отклонил voice note; приложение затем отправило текст. |
| `code=send_voice_timeout`, `send_voice_network_error`, `send_voice_http_error` | Результат `sendVoice` не подтверждён или получен HTTP-ответ об ошибке. Не считайте это успешной доставкой. |
| `code=voice_sent`, `outcome=voice_sent` | Telegram Bot API принял `sendVoice`. Фактическое воспроизведение у получателя всё равно нужно подтвердить пользователю. |
| `outcome=text_fallback_sent` | Приложение отправило текст вместо голосовой заметки. Это application fallback, а не формулировка модели. |
| `outcome=upload_uncertain` | Ответ `sendVoice` не получен; немедленного двойного text fallback не было. |

Если в Telegram пришёл текст и `outcome=text_fallback_sent`, причина находится в локальном голосовом пути приложения и указана в `stage`/`code`. Если модель сама написала «я только текстовый помощник», это формулировка модели; её ответ не должен использоваться как доказательство недоступности голосового движка.

## Ограничения

Arena не запускала Windows Piper, реальный FFmpeg на целевой машине и реальный Telegram `sendVoice`. Для финального критерия нужен отдельный локальный запуск `-DiagnoseVoice`, затем реальный текстовый message в Telegram и подтверждение владельца, что пришла именно voice note.
