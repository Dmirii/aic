# AIC verification plan — full project

**Purpose:** distinguish completed offline tests from checks that require the target Windows machine or real accounts. Never paste tokens, app passwords, private email addresses, or Telegram IDs into chat or source files.

## Current verification status

| Area | Status | What has/hasn't been verified |
|---|---|---|
| Automated regression suite | **PASS — Arena 184 tests** | Latest full run includes local system-context isolation, explicit history recall, FTS5 archive search/deletion, pending remote-reply cancellation/clearing through archive and retention flows, backup confirmation/integrity, active-session pagination, search-limit behavior and the existing fake IMAP/WebDAV/remote-channel coverage. The Yandex, IMAP-preflight and this history/context increment have not been transferred/tested on Windows. |
| Python compilation, dashboard JavaScript and HTML | **PASS in Arena** | After the latest code edits, `compileall` and `node --check` passed for both dashboards; duplicate-ID checks found 124 unique local-dashboard IDs and 21 status-dashboard IDs. This is not a real-browser or Windows/Surface visual check. |
| Local-chat session lifecycle and archive | **PASS with API/store tests; browser restore not live-tested** | Persistent localStorage session IDs, restored/paginated messages, explicit close/new-session semantics, local-only FTS search, read-only viewing, local/Telegram/Mail.ru channel allowlist, deletion preview, cancellation/clearing of affected pending remote reply copies in deletion and retention, separate backup confirmation and backup integrity are covered by unit/API tests. Browser UI is syntax-checked only; no live browser or cross-restart check was run. |
| Local system context and status isolation | **PASS with unit/API tests** | Tests verify PC clock/UTC/MSK formatting, Windows 11/build reporting, processor/CPU-count, RAM/Python/model facts in local prompt and absence from remote prompts/status/health response. No Windows hardware or live time synchronization was checked; the snapshot intentionally trusts host clock without a network check. |
| Public-safe status projection | **PASS with unit/API tests** | Exact key allowlist, coarse states, quarter-hour timestamp rounding, malformed-adapter fail-closed behavior and private-marker absence are covered. No snapshot has been published to GitHub Pages; the projection currently includes no public counters. |
| Local/static status-page data flow | **Code-checked, not browser-tested** | Local API route, Node DOM-stub smoke test and page are checked; static-page behavior with a real neighboring `status.json` has not been tested on deployed GitHub Pages. Publishing remains undecided/manual; no automatic publisher or token exists. |
| Browser speech behavior | **PASS with browser stubs** | Local-voice filtering, manual play, opt-in auto-play, stop and chunking; no real system voice/browser playback. |
| Telegram adapter, opt-in web search and voice upload | **PASS with fakes; partial live check** | Offline tests cover private allowlist, explicit-search opt-in, current-message-only planning, shared daily quota, URL/snippet return, Mail.ru exclusion and voice fallback. Owner reports Telegram Bot API online; no search request has yet been tested through Telegram after the change. |
| Windows speech/FFmpeg pipeline | **Mocked only** | Process arguments, secret-minimized environment, size/time limits and temporary-file cleanup tested; no Windows SAPI voice or real FFmpeg encoder. |
| Windows install and native folder picker | **PARTIAL / previous source regression reported** | User reports the transferred source passed `compileall` and ran 146 tests total with 2 skipped. Native folder picker, physical Surface 4 rendering and the new read-only IMAP preflight mode have not been tested on Windows. |
| Live Ollama | **NOT CONFIRMED** | Tests use fake model providers; current Windows Ollama/model readiness was not separately confirmed in this increment. |
| Mail.ru | **NOT CONNECTED / IMAP PREFLIGHT PENDING** | AIC page opens; the card reports the adapter running but its last poll failed. User-run TCP test to `imap.mail.ru:993` returned `True`; user says the app password has full Mail.ru access. This does not verify IMAP login/TLS/INBOX. The new read-only `run.ps1 -DiagnoseMailru` reports only a safe failure stage and has not yet been run on Windows. |
| Yandex Mail + Disk | **IMPLEMENTED WITH FAKES / NO LIVE CONNECTION** | Independent `.env` opt-ins, on-demand IMAP/WebDAV adapters, API/UI commands and coarse status were tested against fake IMAP and `httpx.MockTransport`. No real password, mailbox read, WebDAV request or tariff check was used; the current source is not on Windows. |
| Live web research | **LOCAL WEB-UI SEARCH PASS (USER-REPORTED)** | Owner reports the local web UI returned the requested information after SearXNG health passed. Arena tests use fixtures only; public-page fetch behavior and a Telegram search request are not live-tested. The new Telegram route requires its explicit `.env` opt-in. |

## Phase H — work registry and level-1 cycle (2026-12-22)

Automated: `tests/test_work_registry.py`, `tests/test_work_cycle.py`, `tests/test_work_e2e.py`, `tests/test_permission_matrix.py`, `tests/dashboard_work_harness.js`. Arena offline total: 292 Python tests OK.

Manual on Windows: follow `docs/windows-checklist.md` sections 1–5. Pass criteria: draft produced by Ollama, journal without draft text, steps without a handler not executed, background tick works at the configured interval, kill switch pauses active items.

## Phase A — automated suite (Arena and user-reported Windows run)

```powershell
.\.venv\Scripts\python.exe -m compileall -q app tests
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The latest Arena run after the code edits completed **184 tests successfully**. `.venv/bin/python -m compileall -q app tests` and `node --check` for both dashboard inline scripts passed; HTML parsing, duplicate-ID and local Markdown-link checks passed. Tests cover local-only system-context injection (including CPU/Python facts), Windows version/build formatting, remote/status isolation, bounded explicit history recall, no automatic cross-session context, active-session API pagination, FTS search, archive deletion and retention cleanup of pending remote reply text, plus separate backup confirmation/integrity. Existing tests continue to cover Yandex settings/secret hiding, read-only IMAP `BODY.PEEK`, oversized UID metadata rejection, WebDAV safety, Telegram search and Mail.ru preflight. No live browser, Windows system, Ollama, external service or Windows project was used. The owner reports an earlier Windows source passed `compileall` and ran **146 tests total, 2 skipped** (`OK`); this Arena-only increment has not been transferred or tested there. Automated checks do not validate native dialogs, visual-browser behavior, Windows RAM APIs, or accessibility.

## Phase B — Windows target, local only

This phase is conditional and must not be started until the owner separately authorizes a Windows transfer. If authorized later, keep the existing `.env`, `requirements.lock` and `data` safe; the source ZIP intentionally excludes them. Start with a backup and a scratch database/folder, not sensitive personal files.

1. User reports that the previous transferred update passed `compileall` and ran 146 tests total with 2 skipped (`OK`). The current Yandex, IMAP-preflight and history/system-context increments remain only in the Arena workspace. Do not copy or overlay them into the Windows project without a separate explicit request. If such authorization is given later, preserve `.env`, `data`, `.venv` and `requirements.lock`, and run the full compile/test suite before starting AIC.
2. Confirm Uvicorn binds only to `127.0.0.1`; verify `/docs` and OpenAPI are disabled and the redesigned dashboard loads from the local URL, including the local portrait, Mail.ru/Telegram/Web Search cards, and the prominent native folder-picker button.
3. If a Windows transfer is separately authorized, verify local chat with the installed Ollama model; confirm Enter sends and Shift+Enter adds a line break. Reload/restart the browser and confirm the active conversation restores, then end it and verify it remains only in the archive; a newly started session must not inherit the old turns automatically. Use a disposable database to exercise archive search/view/delete and the separate backup-scrub confirmation.
4. In a disposable folder, choose a root in the dashboard, scan manually, preview a small TXT/MD/CSV/JSON file, and save only after the separate confirmation. Confirm entries remain `candidate`, do not affect model context, and the source file is unchanged. Restart and confirm root persistence; remove the root and verify that the folder itself remains.
5. Exercise portable export/import, retention preview/apply, backup and rollback using a disposable database. Confirm previews/confirmations work and that no test touches the real database unexpectedly.
6. In a browser with a Russian voice marked local, test the voice selector, test-voice button, per-answer playback, stop, and auto-play only after opting in. Confirm the UI refuses remote voices and that no TTS server/API is called.
7. If testing Telegram voice, first verify Windows exposes a Russian `System.Speech` voice and `ffmpeg` with `libopus` is on `PATH`. Leave `AIC_TELEGRAM_VOICE_REPLIES_ENABLED=false` until these prerequisites are confirmed.

## Phase C — Telegram staging account

Use a dedicated test bot and a private test user. Telegram configuration stays only in local `.env`:

- `AIC_TELEGRAM_BOT_TOKEN`
- numeric `AIC_TELEGRAM_ALLOWED_USER_IDS`
- `AIC_TELEGRAM_WEB_SEARCH_ENABLED=false` by default; only after the updated source is transferred may the owner optionally set it to `true` (requires selected local SearXNG)
- set `AIC_TELEGRAM_VOICE_REPLIES_ENABLED=true` only after local voice/FFmpeg prerequisites are verified

Optional explicit-search check (only after transfer of this source update):

- Keep `AIC_TELEGRAM_WEB_SEARCH_ENABLED=false` first; send a normal text message and confirm the daily search count does not rise.
- If the owner wants to test the new feature, confirm SearXNG is selected/healthy in local AIC, change only `AIC_TELEGRAM_WEB_SEARCH_ENABLED=true`, then send one harmless explicit public-search request from the allowlisted private chat. Confirm source URLs/snippets and shared-quota counting. Do not use prior turns, file contents, profile or location in the request; code tests cover that only the current message is supplied to search. Mail.ru must never invoke search. Set the flag back to `false` afterward if the owner did not ask to keep it enabled.

Checks:

1. Start the bot from a private chat; send a normal text message and confirm a text reply when voice is disabled.
2. Confirm an unallowlisted user and a group chat do not reach the model; unsupported commands/media are rejected without model access.
3. Enable voice locally and confirm a short reply arrives as a Telegram voice note with a bounded caption. Confirm audio is generated locally and no audio file remains in project data/SQLite.
4. Temporarily make the local voice/encoder unavailable and confirm the adapter falls back to text. Test Telegram's explicit voice rejection and confirm text fallback.
5. Test network interruption carefully. An accepted Bot API send with a lost response may be resent by the existing retry path; do not treat this as exactly-once delivery.
6. Turn the flag back off and confirm Telegram returns to text-only output.

Do not enable proactive Mail.ru sending as part of the Telegram test.

## Phase D — Mail.ru (safe startup diagnosis; no test mail)

Follow [`MAILRU-DIAGNOSTICS.md`](MAILRU-DIAGNOSTICS.md) on the user's Windows computer. The previous check established that AIC starts, TCP/993 responds, and the app-password scope was reported as full Mail.ru access, but IMAP login/read-only mailbox access remain unverified. After transferring the new helper, stop AIC and run `run.ps1 -DiagnoseMailru`; report only its `Result:` code. It uses local root `.env`, performs IMAP/TLS login + read-only INBOX/UID metadata checks, and never fetches bodies or sends mail. Do not inspect/request `.env` values or full logs. This diagnostic does not test SMTP.

Only if the owner later explicitly approves live staging tests: use a dedicated test mailbox, application password and exact local allowlists. Never put the password or addresses in chat. Use test accounts only.

1. Start with the mailbox's existing UID baseline; confirm old messages are not auto-replied to.
2. Send a new plain-text message from an allowed test sender and confirm the bounded response and dedupe behavior.
3. Confirm a non-allowlisted sender is skipped before body fetch/send; confirm attachments are not fetched and IMAP remains read-only.
4. Exercise limited recent-mail search only with synthetic test content, then confirm no message is marked Seen or mutated.
5. Do not enable autonomous SMTP sending until trusted sender authentication is addressed. Current authorization trusts the normalized `From` header; SPF/DKIM/DMARC verification is not implemented.

## Phase E — Yandex Mail and Disk (owner-local, read-only)

The Arena copy implements independent `AIC_YANDEX_MAIL_*` and `AIC_YANDEX_DISK_*` opt-ins, but this increment has not been transferred to Windows. No account credentials were entered or live connections made in Arena. Preserve the current `.env`; enter each app password only in the private local file and never paste it into chat or logs. Follow [`YANDEX-INTEGRATIONS.md`](YANDEX-INTEGRATIONS.md). Use separate password types: «Почта» for IMAP and «Файлы WebDAV» for Disk. The official WebDAV help says a Yandex 360 plan may be required (since 22 June 2026).

1. Do not overlay or transfer the current Arena source without separate explicit owner authorization. If authorized later, preserve `.env`, `data`, `.venv` and `requirements.lock`, make a backup, run compile/tests before starting AIC, and keep both services disabled until the source is reviewed locally.
2. Configure and test one service at a time. For Mail, set its three values and `AIC_YANDEX_MAIL_ENABLED=true`; for Disk, set login/password and `AIC_YANDEX_DISK_ENABLED=true`. `run.ps1` explicitly allowlists these variable names. Incomplete configurations fail closed. No startup connection occurs.
3. Mail check: use the local dashboard or explicit `/yandex-mail [phrase]` command. Confirm a read-only INBOX search, text-only response, no attachments and no Seen/mutation changes. It considers only up to 50 recent UID candidates and returns at most five results. The query is matched locally; it is not sent as an IMAP search term. No SMTP capability is present.
4. Disk check: list only a folder you intentionally selected, preview a small TXT/MD/CSV/JSON file, then if desired download a known-safe file explicitly. Downloads are browser attachments capped at 16 MiB; model context receives only the bounded redacted text preview, never binary bytes. No upload, rename, delete or publication operation exists.
5. Confirm local status changes only after an explicit read. Public status v3 exposes only coarse Yandex Mail/Disk states. Confirm no account, path, filename, email body or secret appears in `/v1/status/public`.
6. If authentication fails, verify the app-password type, IMAP permission and/or WebDAV tariff locally. Do not weaken TLS, allow redirects, add a proxy, or switch to write-capable methods. Disable an integration by setting its flag to false, clearing the local password and restarting.

Only owner-authorized live checks may read the account. Chat responses are saved in ordinary local chat history; raw connector result packets are not persisted. Tests in Arena use fakes/`MockTransport` only.

## Phase F — local SearXNG research and external network

The local-chat planner, SearXNG provider, privacy screening, daily stop and bounded fetch workflow are implemented and fixture-tested. `.env.example` keeps Telegram search disabled by default. The owner reports Docker Compose/SearXNG health and a successful local-web-interface search on Windows; Arena has not run external queries. The previous source update, including opt-in Telegram search, was copied to Windows and regression-tested per owner report; a live Telegram search request is still untested. The newly added IMAP-preflight helper is not in that Windows copy yet.

1. Docker Desktop and a local SearXNG health check were already reported as working on the target Windows host. Do not reinstall system components; if the container is stopped, the owner may restart it with the existing project script. Do not use an arbitrary public SearXNG instance.
2. The owner reports `install-searxng.ps1` completed, creating the ignored `searxng\.env`, starting the container and health-checking `http://127.0.0.1:8888`. Do not modify the container networking; keep its existing loopback-only binding. To stop the service, run `searxng\stop-searxng.ps1`.
3. Inspect `searxng\settings.yml`: the only enabled upstream engines must be Google and DuckDuckGo. Do not add other engines without the owner's explicit clarification/permission. SearXNG is a metasearch proxy; the two upstreams may impose throttling, outages or their own terms/privacy practices. Do not promise guaranteed or unlimited queries.
4. Verify root `.env` has `AIC_SEARCH_PROVIDER=searxng`, chosen limits, and no cloud/paid fallback. Keep the base `.env.example` disabled. Defaults: at most 10 listed results/request, at most 5 fetched pages/request, 25 search reservations per host-local day, and an 8-second provider timeout. Verify the day quota stops requests rather than switching provider or charging. The reservations survive process restarts, but owner settings define limits.
5. The owner reports that local web search already returned the requested information; do not repeat solely for verification. For Telegram, the opt-in code was included in the transferred update, but the feature is not live-tested. Keep it off unless the owner wants to exercise it; then enable `AIC_TELEGRAM_WEB_SEARCH_ENABLED=true`, send one harmless explicit request, confirm an ordinary message does not search and the reply returns source URLs/snippets. Treat snippets/pages as untrusted. Mail.ru must never invoke web search.
6. Verify the local dashboard reports actual SearXNG health and the shared search count, plus the Telegram opt-in's real availability. To fully disable web search, set both `AIC_SEARCH_PROVIDER=disabled` and `AIC_TELEGRAM_WEB_SEARCH_ENABLED=false` in the root `.env`, then restart and confirm no request is issued.
7. Weather currently has no selected dedicated API provider. Verify a weather request without a named city asks the user even while web search is disabled; it must not inspect IP/device geolocation or save inferred location. Without an attached verified live source, the model must not invent current conditions. Do not configure an external weather service without separate owner confirmation.

The owner reports that the local AIC web interface returned requested live search results on Windows; record this as a **user-reported local web-search success**, not an Arena verification. Do not state that the local query is unconfirmed, and do not repeat it solely for verification. Arena has not made a live request or fetched a public page; the Telegram route has not been live-tested on Windows. A SearXNG health probe alone does not establish those additional checks. Paid providers, Mojeek, auto-top-up and paid fallback remain prohibited under the £0 budget.

## Phase G — read-only status monitor and optional public snapshot

See [`STATUS-MONITOR.md`](STATUS-MONITOR.md) for the owner-controlled manual procedure and privacy boundary.

1. On Windows, after the updated source is copied, open `http://127.0.0.1:8000/status-preview`. Confirm the page refreshes from same-origin `/v1/status/public`, and that the download button saves only the coarse v3 snapshot. The page must not expose local status detail, counters, IDs, queries, messages, profile, paths, filenames, addresses, or secrets; the browser also accepts legacy v2 snapshots.
2. To use a static host such as GitHub Pages, place `status-dashboard.html` and an owner-approved `status.json` in the same served directory. The static page reads only `./status.json`; it cannot and must not reach the PC's `127.0.0.1` service. A local file can also be selected by the browser's JSON picker.
3. The current projection intentionally includes coarse service/model/Telegram/Mail.ru/Yandex Mail/Yandex Disk/SearXNG states and a 15-minute-rounded UTC timestamp, but no counters or Yandex identifiers/content. If a safe counter is later desired, decide the exact allowlist first and test it separately.
4. The owner has not selected a publication workflow. The page's download is manual; the snapshot is public, may remain in Git history, and must not be uploaded automatically or with a token until the owner explicitly chooses a workflow. The preferred presentation/update cadence is about twice daily; no scheduler is configured. No public Pages deployment or tablet-browser visual check has yet been performed.

## Phase I — Telegram additions, autostart and owner-side stage 0 checks (2026-12-24)

- Automated: 359 tests (`python -m unittest discover -s tests -t .`) including `test_startup_notice`, `test_telegram_images`, `test_speech_text`, `test_identity_prompt`, and stage 0 `test_work_stage0`.
- Owner machine (stage 0 scenarios): step `done`, self-change `held` without blocking the queue, money budget `blocked` (`money_budget_required`), kill switch `disabled`, restart during a step → task `paused` / `interrupted_by_restart`, step `failed` without re-run. `ollama ps` showed `qwen3.5:9b` at `100% CPU`.
- Pending owner checks: dashboard labels for `blocked`, `held`, `failed`, `done`; the 300 s background timeout decision; autostart after a real reboot with VPN and Docker (checklist 6a).

## Phase J — chat approval, wording and limits (2026-12-26)

| Что проверяется | Где | Статус |
|---|---|---|
| `/approve` и `/reject` по номеру, в чате и почте | `tests/test_goal_chat_approval.py`, `tests/test_goal_channels_and_limits.py` | автоматически |
| 20 формулировок «курс USD/RUB» выбирают шаблон правилами | `tests/test_goal_channels_and_limits.py` | автоматически |
| Дневной лимит предложений и сброс на следующий день | там же | автоматически |
| Ваш тест на Windows: `/goal` → `/approve` → статус `active` | `docs/owner-test-guide.md`, раздел 5 | вручную, ждёт вас |
| Формулировки с реальной моделью | — | не сделано |
| Гонка на лимит, граница суток, часовой пояс, визуальная проверка блока задач | — | не сделано |

## Pass criteria and reporting

Work-registry and cycle results are reported with the checklist in `docs/windows-checklist.md`, section 7.

- Record each phase as `PASS`, `FAIL`, `BLOCKED`, or `NOT READY`; include only sanitized outcomes and test IDs.
- Keep credentials, personal IDs/addresses, message bodies, real filenames, and voice samples out of logs and this plan.
- A failed live-service check should not be “fixed” by disabling allowlists, opening the API to the LAN, or falling back to a cloud TTS service.

## Команды, задачи и картинки в чате (2026-12-26)

| Проверка | Файлы | Как |
| --- | --- | --- |
| Реестр команд: `/help`, `/goal`, `/approve`, `/reject`, `/tasks`, `/pause`, `/resume`, `/stop`, `/image` — все каналы; `/project`, `/progress` — только чат | `tests/test_commands.py`, `tests/test_task_control_commands.py`, `tests/test_session_project.py` | автоматически |
| Неизвестная команда: одинаковый ответ в чате, Telegram и почте | `tests/test_unknown_command.py`, `tests/test_remote_channels.py` | автоматически |
| `/image`: общий поиск, лимит по каналам, ссылки в чате и почте, фото в Telegram | `tests/test_image_command_global.py`, `tests/test_telegram_images.py` | автоматически |
| `/tasks`, `/pause`, `/resume`, `/stop`: номера, статусы, аварийная остановка | `tests/test_task_control_commands.py` | автоматически |
| `/project`, `/progress`: привязка по сессии, шаги с отметками | `tests/test_session_project.py` | автоматически |
| Длительность шагов в журнале (`work_step_done ... мс`) | `tests/test_work_cycle.py` | автоматически |
| Порядок строк блока «Задачи», рамка управления, кнопки «Свернуть» и «?» | `tests/test_dashboard_dom.py` | структура; визуально — вручную, не сделано |
| Ваша проверка: `/tasks`, `/pause`, `/resume`, `/stop`, `/project`, `/progress`, `/image ромашка` в чате; `/helpp` — ответ «Такой команды нет» | `docs/owner-test-guide.md`, раздел «Команды в чате» | вручную, ждёт вас |

## Phase K — почта как шаг задачи, канал ответа и кнопки дашборда (2026-12-29)

| Что проверяется | Где | Статус |
|---|---|---|
| Шаг отправки по списку: получатель проверяется при создании и при запуске; без списка — отказ | `tests/test_mail_send_step.py` (6) | автоматически |
| Лимит 10 писем в сутки общий с автоответами | `tests/test_mail_send_step.py` | автоматически |
| `/mailru <фраза>`: только владелец, только чтение, без модели | `tests/test_mailru_command.py` (5) | автоматически |
| Задача запоминает канал и сессию чата из `/goal` | `tests/test_goal_reply_channel.py` | автоматически |
| Результат задачи уходит в чат (сессия), Telegram и на почту владельцу; задача без канала ничего не шлёт | `tests/test_goal_reply_channel.py` (7) | автоматически |
| Озвучка и история переписки: одна кнопка, блок свёрнут | `tests/test_owner_feedback_fixes.py` | структура; вид — вручную |
| Меню разделов помещается по ширине экрана | — | вручную, ждёт вас |
| `/mailru оплата` в чате: список писем от разрешённых отправителей | — | вручную, ждёт вас |
| `/goal` в чате → `/approve` → результат приходит в тот же чат | — | вручную, ждёт вас |
| То же из Telegram и из почты | — | вручную, по желанию |
| Шаблон «найти → подготовить → отправить» и выбор шаблона кодом | — | не сделано |

