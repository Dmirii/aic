# Инструкция владельца: проверка цикла задач уровней 1–2

Цель: убедиться на вашей машине, что цикл уровней 1–2 работает так, как описано, и что
он ничего лишнего не делает. Все команды выполняются в PowerShell в папке
`C:\Users\Dimaaru\local-assistant-core`. Тесты проверяют код офлайн, а эта инструкция — живую
работу с Ollama, дашбордом и фоновым тиком.

Не присылайте в чат содержимое `.env`, токены, пароли и текст книги.

## 0. Подготовка

1. Обновите проект: `git pull`.
2. Сделайте резервную копию папок `data` и файла `.env` в отдельное место вне проекта.
3. Проверьте, что Ollama запущена и нужная модель установлена: `ollama list`.
4. Откройте PowerShell и запустите сервер в отдельном окне, оставьте его работать:
   ```powershell
   powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$env:USERPROFILE\local-assistant-core\run.ps1"
   ```
5. В другом окне PowerShell проверьте готовность:
   ```powershell
   Invoke-RestMethod http://127.0.0.1:8000/health/ready
   ```

## 1. Офлайн-тесты (быстрая проверка окружения)

```powershell
cd $env:USERPROFILE\local-assistant-core
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```
Ожидается: `Ran 292 tests`, `OK (skipped=2)`. Два пропуска — тесты на симлинки.

## 2. Дашборд

Откройте `http://127.0.0.1:8000/` и проверьте:
- раздел 11 / СХЕМА: блоки 01–04 и подпись «ЦИКЛ ЗАДАЧ УРОВНЕЙ 1–2 · ВЫКЛЮЧЕН ПО УМОЛЧАНИЮ»;
- раздел 09 «ЗАДАЧИ» виден: карточка «Автоматический режим», «+ Новая задача» наверху, служебный блок свёрнут;
- карточки каналов видны в разделе 02 (Telegram, Mail.ru, Яндекс Почта, Яндекс Диск);
- свёрнутые разделы показывают сводку и сигнал внимания.

Напишите в локальном чате короткий вопрос. Ответ модели подтверждает, что Ollama работает.

## 3. Цикл выключен по умолчанию

```powershell
Invoke-RestMethod http://127.0.0.1:8000/v1/work-cycle
```
Ожидается: `enabled : False`.

## 4. Создайте тестовую задачу

```powershell
$item = Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/work-items -ContentType 'application/json' -Body '{"origin":"user","title":"Тест: черновик","goal":"Короткий внутренний черновик для проверки цикла","requested_level":1,"step_budget":5}'
$id = $item.id
$id
```

Добавьте шаг черновика:
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/work-items/$id/steps" -ContentType 'application/json' -Body '{"title":"Черновик заметки","action_kind":"draft.write_internal"}'
```

Запросите одобрение области задачи:
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/work-items/$id/scope-request"
```
Ожидается: `status` = `awaiting_approval`.

## 5. Одобрение владельцем

Ответ `/goal` содержит строки «Одобрить: /approve <номер>» и «Отменить: /reject <номер>».
Отправьте `/approve <номер>` в том же чате (или в Telegram/почте), откуда пришёл `/goal`.
После этого статус задачи должен стать `active`. В дашборде решение не принимается:
там задача видна в списке со значком «решение по шагу».

Проверка:
```powershell
(Invoke-RestMethod http://127.0.0.1:8000/v1/work-items/$id).status
```

## 6. Включите цикл и выполните один тик

```powershell
Invoke-RestMethod -Method Put -Uri http://127.0.0.1:8000/v1/work-cycle -ContentType 'application/json' -Body '{"enabled":true}'
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/work-cycle/tick?max_steps=1"
```
Ожидается: в ответе `executed` = 1.

Проверьте задачу и журнал (в дашборде):
```powershell
Invoke-RestMethod http://127.0.0.1:8000/v1/work-items/$id
```
В журнале должна появиться запись о выполнении шага. **Текст черновика в журнал попадать не должен** — журнал
записывает только тип и название шага.

Если Ollama недоступна, шаг `draft.write_internal` должен блокироваться, а сервер продолжать работать.
Это тоже стоит проверить: остановите Ollama, выполните тик и убедитесь, что сервер не падает.

## 7. Негативные проверки

Внешняя отправка не должна выполняться без одобренной задачи:
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/work-items/$id/steps" -ContentType 'application/json' -Body '{"title":"Тест внешней отправки","action_kind":"external.send_message"}'
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/work-cycle/tick?max_steps=1"
```
Ожидается: шаг не выполнен, журнал содержит запись о том, что шаг удержан, а не отправлен.

Неизвестное действие должно отклоняться:
```powershell
Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/v1/work-items/$id/steps" -ContentType 'application/json' -Body '{"title":"Тест shell","action_kind":"shell.exec"}'
```
Ожидается: ошибка 422. Команда не выполняется.

## 8. Аварийная остановка

```powershell
Invoke-RestMethod -Method Post -Uri http://127.0.0.1:8000/v1/work-cycle/kill-switch
```
Ожидается: `enabled : False`, активные задачи переходят в `paused` с кодом `kill_switch`.

## 9. Фоновый тик (необязательно)

1. Остановите сервер (Ctrl+C в его окне).
2. В `.env` добавьте строку `AIC_WORK_CYCLE_INTERVAL_SECONDS=5`.
3. Запустите `run.ps1` снова.
4. Включите цикл (шаг 6, первая команда) и подождите 20–30 секунд.
5. Шаги должны выполняться сами, без вызова `tick`.

Не забудьте выключить цикл после проверки:
```powershell
Invoke-RestMethod -Method Put -Uri http://127.0.0.1:8000/v1/work-cycle -ContentType 'application/json' -Body '{"enabled":false}'
```

## 10. Что записать

Для каждого пункта: «прошло», «не прошло» или «не проверено», время и текст ошибки без секретов.
Если пункт не прошёл, остановитесь и пришлите результат. Так мы поймём, что чинить.

## Команды в чате (2026-12-26)
Проверьте в локальном чате AIC по порядку:
1. `/helpp` — должен прийти ответ «Такой команды нет. Список команд: /help».
2. `/tasks` — список открытых задач или «Открытых задач нет».
3. Если есть задача: `/pause <номер>`, затем `/resume <номер>` с номером из `/tasks`.
4. `/project <номер>`, затем `/progress` — ход задачи и шаги.
5. `/image ромашка` — список ссылок на картинки (до 3).
6. `/stop` — аварийная остановка. Включить цикл снова можно только кнопкой в дашборде. Делайте только при необходимости.
Ничего не сообщайте в чате с реальными данными, которые не хотите показывать.
