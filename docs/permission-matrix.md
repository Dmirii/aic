# Матрица разрешений AIC (P0)

**Статус:** рабочая матрица для текущего локального пилота, обновлена 2026-12-22.
Каждая строка ссылается на тест. Ссылки проверяет `tests/test_permission_matrix.py`: если тест переименуют или удалят, проверка упадёт.

Легенда колонок:
- **Кто читает / пишет** — кто может обращаться к данным.
- **Удалённая модель получает** — попадает ли это в промпт Telegram или Mail.ru.
- **Владелец** — требуется ли loopback-доступ и решение владельца.

## 1. Данные владельца и память

| Возможность | Кто читает / пишет | Удалённая модель получает | Владелец | Тест |
|---|---|---|---|---|
| Профиль владельца | локальный интерфейс читает и пишет | нет | да (loopback) | `tests/test_core.py::test_profile_round_trip`; `tests/test_remote_channels.py::test_remote_model_does_not_receive_local_profile_or_verified_knowledge` |
| Очищенная память | API создаёт только кандидатов, подтверждение владельца | нет | да | `tests/test_core.py::test_api_memory_create_is_candidate_only_and_export_is_explicit` |
| Заметки базы знаний | внешние заметки требуют подтверждённых прав хранения | нет | да | `tests/test_core.py::test_external_knowledge_requires_confirmed_storage_rights` |
| Переносимый экспорт | явный экспорт без чатов и чувствительной памяти | нет (только локальный файл) | да | `tests/test_core.py::test_portable_export_excludes_chats_sensitive_memory_and_unlicensed_research` |

## 2. Сообщения и каналы

| Возможность | Кто читает / пишет | Удалённая модель получает | Владелец | Тест |
|---|---|---|---|---|
| История сообщений | каждый канал и сессия изолированы | только текущая сессия того же канала, ограниченно | нет | `tests/test_core.py::test_history_is_separate_for_channels_even_with_same_session_id` |
| Приватный Telegram-чат | только разрешённые числовые ID | текст сообщения и ограниченная история сессии | да (allowlist) | `tests/test_remote_channels.py::test_private_allowlisted_text_is_answered_once_and_history_is_pseudonymous` |
| Группы, медиа, команды Telegram | не передаются модели | нет | да (allowlist) | `tests/test_remote_channels.py::test_non_allowlisted_group_commands_and_media_are_never_passed_to_model` |
| Неразрешённый отправитель Mail.ru | пропускается до загрузки тела | нет | да (allowlist) | `tests/test_remote_channels.py::test_unallowlisted_sender_is_skipped_before_fetching_body_and_sending` |
| Отправка письма Mail.ru моделью | только разрешённому получателю, одно письмо | — | да (allowlist) | `tests/test_remote_channels.py::test_model_can_initiate_one_new_text_email_only_to_an_allowlisted_recipient` |

## 3. Модель и инструменты

| Возможность | Кто читает / пишет | Удалённая модель получает | Владелец | Тест |
|---|---|---|---|---|
| Выбор основной модели | только владелец на loopback, только из установленных моделей Ollama | имя модели не передаётся | да | `tests/test_model_registry.py::test_model_api_validation_and_loopback_guard` |
| Общие инструменты модели | запрещены по умолчанию (`PolicyGate`) | — | — | `tests/test_core.py::test_tool_policy_denies_every_tool_by_default` |

## 4. Реестр задач и цикл уровней 1–2

| Возможность | Кто читает / пишет | Удалённая модель получает | Владелец | Тест |
|---|---|---|---|---|
| Реестр задач (API) | только loopback; удалённые клиенты получают 403 | — | да | `tests/test_work_e2e.py::test_remote_clients_cannot_reach_the_work_registry` |
| Сквозной путь задачи | владелец одобряет область, включает цикл, останавливает | черновик получает задачу и цель, но не профиль | да | `tests/test_work_e2e.py::test_owner_runs_global_task_from_approval_to_kill_switch` |
| Журнал цикла | только типы событий и названия шагов | — | нет | `tests/test_work_cycle.py::test_e2_approved_level_one_steps_execute_and_journal_omits_draft_text` |
| Шаги без обработчика | не выполняются, ждут | — | нет | `tests/test_work_cycle.py::test_e5_action_without_handler_is_held` |
| Чтение одной открытой страницы (`web.read`) | адрес только http(s) без логина и пароля; адрес и все адреса имени только публичные (не localhost, не частные сети); переходы проверяются так же; только текст и HTML, до 1 МБ, таймаут 10 с; текст страницы — внешние данные, не инструкции; артефакт на 30 дней | — | по уровню задачи (уровень 2) | `tests/test_web_read.py::test_web_read_refuses_loopback_and_private_addresses`; `tests/test_web_read.py::test_web_read_refuses_a_name_that_resolves_to_a_private_address`; `tests/test_web_read.py::test_web_read_follows_a_redirect_only_to_a_public_address` |
| Напоминание владельцу (`reminder.create`, отправка `reminder.send`) | только в канал, откуда пришла просьба; без канала не создаётся; время местное, в будущем, не дальше года; отменяется через `/cancel`; после отправки задача закрывается | да (сам владельцу) | по уровню задачи (уровень 2) | `tests/test_reminders.py::test_reminder_is_sent_to_the_request_channel_once`; `tests/test_reminders.py::test_reminder_without_channel_or_past_time_is_refused` |
| Веб-поиск через реестр коннекторов | только зарегистрированные веб-коннекторы; ответ без содержимого страниц; сырой ответ — артефакт на 30 дней | — | по уровню задачи (уровень 2) | `tests/test_connectors.py::test_c3_search_fans_out_and_reports_each_connector` |
| Чтение источника через реестр | только зарегистрированные коннекторы чтения (почта, диск, Mail.ru); без записи; артефакт на 30 дней | — | по уровню задачи (уровень 2) | `tests/test_connectors.py::test_c2_source_read_checks_connector_and_action` |
| Ежедневный запуск задачи | только задача уровня 3, одобренная владельцем; выключение не требует одобрения | — | да (уровень 3) | `tests/test_daily_rates.py::test_d1_schedule_needs_level_three_approval` |
| Курс ЦБ РФ и память задачи | только доверенный источник ЦБ РФ; факт сохраняется в памяти задачи | — | нет | `tests/test_daily_rates.py::test_d2_chain_runs_at_schedule_time_not_before` |
| Отправка в Telegram | только ID из списка разрешённых владельца; шаблон с `{ключ[поле]}` и без других форм | — | по уровню задачи | `tests/test_daily_rates.py::test_d5_recipient_and_template_rules` |
| Артефакты коннекторов | файлы владельца в `data/connector-artifacts` (не в `aic-files`), удаляются через 30 дней | — | нет | `tests/test_connectors.py::test_c7_expired_artifacts_are_deleted_and_marked_on_tick` |
| Файлы задачи | шаг `file.write_task` пишет только текстовый файл в `data/aic-files/tasks/<id задачи>/`; путь и ссылки проверяются, файлы не исполняются | нет | нет | `tests/test_task_files.py::test_file_lands_in_the_task_folder`; `tests/test_task_files.py::test_task_id_cannot_point_outside_the_folder`; `tests/test_task_files.py::test_symbolic_link_on_the_way_is_refused` |
| Доверенные программы | шаг `app.run` запускает только программу из списка `AIC_TRUSTED_APPS` без оболочки, с аргументами-токенами, в папке задачи, с таймаутом 300 с; каждый запуск требует одобрения владельца с точной командной строкой | да, одобрение на каждый запуск | нет | `tests/test_trusted_apps.py::test_a_run_waits_for_the_owner_then_runs_once`; `tests/test_trusted_apps.py::test_app_run_needs_the_owner_approval_before_it_runs`; `tests/test_trusted_apps.py::test_timeout_is_a_fixed_code`; `tests/test_trusted_apps.py::test_paths_quotes_and_shell_characters_are_refused` |
| Изменения самого AIC | только предложение владельцу, без выполнения | — | да | `tests/test_work_cycle.py::test_e4_self_change_is_proposed_not_executed` |
| Внешние сообщения и публикации в рамках одобренного уровня | без поштучного подтверждения (решение владельца 2026-12-22) | — | по уровню задачи | `tests/test_work_registry.py::test_external_send_runs_inside_approved_scope` |
| Траты | в рамках одобренного уровня; обработчика расходов нет, цикл их не выполняет | — | отдельное решение владельца | `tests/test_work_registry.py::test_external_send_runs_inside_approved_scope` |

## 5. Известные пробелы (без прямого теста)

Эти правила задокументированы, но пока не покрыты отдельным тестом. Их нужно добавить до расширения возможностей:

- Системные сведения ПК (часовой пояс, ОС, ресурсы) не попадают в удалённые промпты и не сохраняются. Сейчас это только описано в `ARCHITECTURE.md`.
- Явный поиск по прошлым беседам работает только в локальном чате. Прямой тест на отказ удалённым адаптерам отсутствует.
- Траты пока не выполняются циклом, но прямой тест на отказ для шага `spend.any` без обработчика не написан.
