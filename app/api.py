from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
from datetime import datetime, timezone
import ipaddress
import json
import os
import re
from pathlib import Path
import sqlite3
from typing import Annotated, Any, Literal
from urllib.parse import quote
from uuid import UUID, uuid4

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .channels import Channel
from .database import SQLiteStore
from .image_command import image_text_reply
from .task_control import session_command_text, task_command_text
from .commands import CHANNEL_CHAT, KNOWN_CHANNELS, build_router
from .mailru_command import mail_search_reply
from .goal_service import decide_goal_plan, submit_goal
from .model_provider import ModelProvider
from .task_templates import DEFAULT_TEMPLATES_DIR, load_templates
from .startup_notice import StartupSnapshot, build_startup_notice, send_startup_notice
from .artifacts import ArtifactStore
from .task_policy import Decision, decide
from .connectors import (
    CallableConnector,
    ConnectorRegistry,
    LocalChatConnector,
    MailAllowlistConnector,
    TelegramOwnerConnector,
    cbr_rates_connector,
    search_provider_connector,
)
from .task_agent import run_chat_turn
from .work_cycle import WorkCycle, WorkCycleRunner
from .model_registry import ModelCatalogUnavailable, ModelRegistry, ModelRegistryError, ModelSelectionError
from .local_files import (
    LocalFileError,
    LocalFileReader,
    LocalFilesUnavailable,
    pick_windows_folder,
)
from .ollama_client import OllamaClient, OllamaUnavailable
from .scheduler import InteractiveModel
from .orchestrator import Orchestrator
from .portable_import import PortableBundleError, PreparedPortableImport, prepare_portable_import
from .preview_tokens import PreviewTokens
from .remote_channels import RemoteChannelService
from .research import PageFetcher, WebResearchWorkflow
from .retention import RetentionPlan
from .search_provider import SearchProvider, SearXNGSearchProvider
from .settings import Settings
from .skills import SkillError, SkillStore
from .task_files import TaskFileError, task_folder
from .status import public_status, ui_connector_visibility
from .task_runner import TaskRunner
from .web_fetch import SafeHTTPSFetcher
from .yandex_connectors import YandexConnectorError, YandexDataAccess


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    message: str = Field(min_length=1, max_length=20000)
    session_id: UUID | None = None


class PrimaryModelUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    model: str = Field(min_length=1, max_length=200)
    confirm: Literal[True]


class ChatSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number: int = Field(ge=1, le=20)
    title: str = Field(max_length=500)
    url: str | None = Field(default=None, max_length=2048)
    snippet: str = Field(max_length=2000)
    published_at: str | None = Field(default=None, max_length=100)
    fetch_status: Literal["fetched", "blocked", "failed", "not_fetched"]


class ChatHistorySource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    number: int = Field(ge=1, le=5)
    channel: Literal["local", "telegram", "mailru"]
    session_id: str = Field(min_length=1, max_length=128)
    created_at: str = Field(max_length=40)
    role: Literal["user", "assistant"]
    excerpt: str = Field(max_length=1200)


class ChatResponse(BaseModel):
    session_id: UUID
    channel: Literal["local"]
    reply: str
    search_status: Literal["disabled", "not_used", "asked", "completed", "no_results", "limit_reached", "query_blocked", "unavailable"] = "disabled"
    history_status: Literal["not_used", "found", "not_found"] = "not_used"
    history_sources: list[ChatHistorySource] = Field(default_factory=list, max_length=5)
    data_source: Literal["none", "yandex_mail", "yandex_disk"] = "none"
    sources: list[ChatSource] = Field(default_factory=list, max_length=20)


class HistoryDeletePlanRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: Literal["all", "session", "messages"]
    channel: Literal["local", "telegram", "mailru"] | None = None
    session_id: str | None = Field(default=None, min_length=1, max_length=128)
    message_ids: list[Annotated[int, Field(strict=True, ge=1, le=9_223_372_036_854_775_807)]] | None = Field(
        default=None, min_length=1, max_length=500
    )

    @model_validator(mode="after")
    def validate_target_fields(self) -> "HistoryDeletePlanRequest":
        if self.target == "all" and self.channel is None and self.session_id is None and self.message_ids is None:
            return self
        if self.target == "session" and self.channel is not None and self.session_id is not None and self.message_ids is None:
            return self
        if self.target == "messages" and self.channel is None and self.session_id is None and self.message_ids is not None:
            return self
        raise ValueError("Deletion target fields do not match the selected target.")

    def as_dict(self) -> dict[str, Any]:
        if self.target == "all":
            return {"target": "all"}
        if self.target == "session":
            return {"target": "session", "channel": self.channel, "session_id": self.session_id}
        return {"target": "messages", "message_ids": self.message_ids}


class HistoryDeletePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan: HistoryDeletePlanRequest
    purge_backups: StrictBool = False


class HistoryDeleteApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_id: str = Field(min_length=20, max_length=100)
    confirm_active: StrictBool
    confirm_backups: StrictBool = False


def _parse_yandex_chat_command(message: str) -> tuple[str, str | None] | None:
    """Recognize only explicit, bounded local read commands; never infer connector intent."""
    stripped = message.strip()
    parts = stripped.split(maxsplit=2)
    if parts and parts[0].casefold() == "/yandex-mail":
        query = stripped[len(parts[0]) :].strip() or None
        if query is not None and len(query) > 160:
            raise ValueError("Команда /yandex-mail принимает поисковую фразу не длиннее 160 символов.")
        return "mail", query
    if parts and parts[0].casefold() == "/yandex-disk":
        if len(parts) < 2 or parts[1].casefold() not in {"list", "read"}:
            raise ValueError("Используйте /yandex-disk list [путь] или /yandex-disk read <путь>.")
        operation = parts[1].casefold()
        path = parts[2].strip() if len(parts) > 2 else "/"
        if operation == "read" and (len(parts) < 3 or not path):
            raise ValueError("Для /yandex-disk read укажите путь к текстовому файлу.")
        if len(path) > 512:
            raise ValueError("Путь Яндекс Диска не должен превышать 512 символов.")
        return ("disk_list" if operation == "list" else "disk_read"), path
    if stripped.casefold().startswith("/yandex-"):
        raise ValueError("Поддерживаются только /yandex-mail и /yandex-disk list|read.")
    return None


ProfileText = Annotated[str, Field(min_length=1, max_length=500)]
ProfileKey = Annotated[str, Field(min_length=1, max_length=80)]
MemoryTag = Annotated[str, Field(min_length=1, max_length=80)]


class ProfileDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    goals: list[ProfileText] = Field(default_factory=list, max_length=40)
    constraints: list[ProfileText] = Field(default_factory=list, max_length=80)
    preferences: dict[ProfileKey, ProfileText] = Field(default_factory=dict, max_length=40)


class SkillWrite(BaseModel):
    description: str
    body: str


class MemoryCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: str = Field(min_length=1, max_length=50)
    content: str = Field(min_length=1, max_length=8000)
    provenance_type: Literal["owner_statement", "model_inference", "external_source"]
    source_ref: str | None = Field(default=None, max_length=1000)
    # Creation always produces a review candidate; confirmation is a separate
    # owner action through the update endpoint.
    status: Literal["candidate"] = "candidate"
    confidence: float = Field(default=0.5, ge=0.0, le=1.0)
    privacy_class: Literal["public", "private", "sensitive"] = "private"
    tags: list[MemoryTag] = Field(default_factory=list, max_length=32)
    verified: Literal[False] = False


class MemoryUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: str | None = Field(default=None, min_length=1, max_length=50)
    content: str | None = Field(default=None, min_length=1, max_length=8000)
    status: Literal["candidate", "confirmed", "stale", "revoked"] | None = None
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    privacy_class: Literal["public", "private", "sensitive"] | None = None
    tags: list[MemoryTag] | None = Field(default=None, max_length=32)
    source_ref: str | None = Field(default=None, max_length=1000)


class KnowledgeCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=12000)
    source_type: Literal["owner_note", "local_file", "primary_source", "external_search"] = "owner_note"
    source_ref: str | None = Field(default=None, max_length=1000)
    status: Literal["candidate"] = "candidate"
    storage_permission: Literal["allowed", "temporary", "unknown", "not_applicable"] = "not_applicable"
    verified: Literal[False] = False


class KnowledgeUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str | None = Field(default=None, min_length=1, max_length=200)
    content: str | None = Field(default=None, min_length=1, max_length=12000)
    source_ref: str | None = Field(default=None, max_length=1000)
    status: Literal["candidate", "verified", "stale", "revoked"] | None = None
    storage_permission: Literal["allowed", "temporary", "unknown", "not_applicable"] | None = None


class LocalFilePreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    relative_path: str = Field(min_length=1, max_length=512)
    root_id: str = Field(default="default", min_length=1, max_length=64)


class LocalFileImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_id: str = Field(min_length=20, max_length=100)
    confirm: Literal[True]


class MailruSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    query: str = Field(min_length=1, max_length=120)


class YandexMailSearchRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    query: str | None = Field(default=None, max_length=160)


class YandexDiskPathRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    path: str = Field(default="/", min_length=1, max_length=512)


class JournalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    event_type: str = Field(min_length=1, max_length=50)
    summary: str = Field(min_length=1, max_length=2000)
    source_ref: str | None = Field(default=None, max_length=1000)


class TaskCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    task_type: Literal["maintenance.rebuild_knowledge_index"]
    title: str = Field(min_length=1, max_length=300)
    priority: int = Field(default=0, ge=-100, le=100)


class WorkItemCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    origin: Literal["global", "aic", "user"]
    title: str = Field(min_length=1, max_length=120)
    goal: str = Field(min_length=1, max_length=1000)
    requested_level: int = Field(ge=1, le=3)
    step_budget: int = Field(default=10, ge=1, le=200)
    priority: int = Field(default=0, ge=0, le=9)
    parent_id: str | None = Field(default=None, max_length=64)
    money_budget: int = Field(default=0, ge=0, le=1_000_000)


class WorkStepCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=120)
    action_kind: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] | None = None


class GoalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    goal: str = Field(min_length=1, max_length=400)


class WorkScheduleSet(BaseModel):
    model_config = ConfigDict(extra="forbid")

    time: str | None = Field(default=None, max_length=5)
    weekdays: list[int] | None = Field(default=None, max_length=7)
    dates: list[str] | None = Field(default=None, max_length=60)


class WorkCycleToggle(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


class WorkApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approve: bool


class PortableImportPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bundle: Any
    include_sensitive: StrictBool = False


class PortableImportApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_id: str = Field(min_length=20, max_length=100)
    confirm: Literal[True]


class RetentionPreviewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan: RetentionPlan


class RetentionApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preview_id: str = Field(min_length=20, max_length=100)
    confirm: Literal[True]


class BackupRollbackRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backup_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    confirm: Literal[True]


def _fetch_cbr_rates(url: str) -> bytes:
    response = httpx.get(url, timeout=10.0, follow_redirects=False)
    response.raise_for_status()
    return response.content


def _send_owner_telegram(token: str, chat_id: int, text: str) -> None:
    # Errors from httpx can contain the request URL, which holds the token; the registry drops them.
    response = httpx.post(
        f"https://api.telegram.org/bot{token}/sendMessage",
        json={"chat_id": chat_id, "text": text[:4000]},
        timeout=10.0,
    )
    response.raise_for_status()
    if response.json().get("ok") is not True:
        raise ValueError("Telegram did not accept the message.")


logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    store: SQLiteStore | None = None,
    model_provider: ModelProvider | None = None,
    *,
    search_provider: SearchProvider | None = None,
    page_fetcher: PageFetcher | None = None,
    yandex_access: YandexDataAccess | None = None,
    skill_store: SkillStore | None = None,
) -> FastAPI:
    settings = settings or Settings.from_env()
    store = store or SQLiteStore(settings.database_path)
    model_registry = ModelRegistry(settings, store)
    model_provider = model_provider or OllamaClient(settings)
    model_registry.attach(model_provider)
    if settings.search_provider_id == "searxng":
        search_provider = search_provider or SearXNGSearchProvider(
            settings.searxng_base_url,
            timeout_seconds=settings.search_timeout_seconds,
            safesearch=settings.searxng_safesearch,
        )
        if getattr(search_provider, "provider_id", None) != "searxng":
            raise ValueError("Configured search provider must match the owner-selected searxng provider.")
        page_fetcher = page_fetcher or SafeHTTPSFetcher(
            socket_timeout_seconds=min(5.0, float(settings.search_timeout_seconds)),
            total_timeout_seconds=15.0,
            max_text_chars=20_000,
        )
        research_workflow = WebResearchWorkflow(
            search_provider,
            page_fetcher,
            max_sources=settings.research_max_pages,
        )
    else:
        if search_provider is not None or page_fetcher is not None:
            raise ValueError("A search provider or fetcher cannot be injected while web search is disabled.")
        research_workflow = None
    orchestrator = Orchestrator(settings, store, model_provider, research_workflow=research_workflow, skill_store=skill_store)
    # Goal planning is an interactive request: it goes through the same gate as chat.
    interactive_model = InteractiveModel(model_provider, orchestrator.scheduler)
    chat_model = interactive_model  # chat planning calls are interactive too
    task_runner = TaskRunner(store, orchestrator.scheduler)
    image_search = None
    if search_provider is not None and getattr(search_provider, "provider_id", None) == "searxng":
        image_search = getattr(search_provider, "search_images", None)
    def goal_handler(goal: str) -> dict[str, Any]:
        return submit_goal(
            store,
            connector_registry,
            goal_templates,
            goal,
            model=interactive_model,
            gap_limit=settings.gap_proposal_daily_limit,
        )

    def decide_handler(prefix: str, approve: bool) -> str:
        return decide_goal_plan(store, prefix, approve)

    def image_handler(channel: str, query: str) -> str:
        return image_text_reply(store, settings, image_search, query, channel)

    def task_handler(name: str, args: str) -> str:
        return task_command_text(store, name, args)

    def session_handler(name: str, channel: str, args: str, session_id: str) -> str:
        return session_command_text(store, name, channel, args, session_id)

    def mail_handler(query: str) -> str:
        """Owner's read-only `/mailru` search (app/mailru_command.py)."""
        return mail_search_reply(query, remote_channels.search_mailru)

    command_router = build_router(
        goal_handler, decide_handler, image_handler, task_handler, session_handler, mail_handler=mail_handler
    )
    remote_channels = RemoteChannelService(
        settings, store, orchestrator, image_search=image_search, command_router=command_router
    )
    yandex_access = yandex_access if yandex_access is not None else YandexDataAccess(settings)
    # One read-only registry for every source. Adding a connector means registering it here.
    connector_registry = ConnectorRegistry()
    goal_templates = load_templates(DEFAULT_TEMPLATES_DIR)
    if search_provider is not None:
        connector_registry.register(search_provider_connector(search_provider))
    connector_registry.register(
        CallableConnector(
            "yandex-mail",
            "Яндекс Почта (только чтение)",
            "source",
            {"search": lambda params: yandex_access.search_mail(params.get("query"))},
            lambda: yandex_access.mail_enabled,
        )
    )
    connector_registry.register(
        CallableConnector(
            "yandex-disk",
            "Яндекс Диск (только просмотр)",
            "source",
            {
                "list": lambda params: yandex_access.list_disk(params.get("path", "/")),
                "read": lambda params: yandex_access.read_disk(params["path"]),
            },
            lambda: yandex_access.disk_enabled,
        )
    )
    connector_registry.register(cbr_rates_connector(_fetch_cbr_rates))
    if settings.telegram_bot_token:
        token = settings.telegram_bot_token
        connector_registry.register(
            TelegramOwnerConnector(
                lambda chat_id, text: _send_owner_telegram(token, chat_id, text),
                settings.telegram_owner_user_ids,
                lambda: bool(token),
                self_send_enabled=settings.telegram_self_send_enabled,
            )
        )
    connector_registry.register(
        CallableConnector(
            "mailru",
            "Почта Mail.ru (только поиск по разрешённым отправителям, только текст)",
            "source",
            {"search": lambda params: remote_channels.search_mailru(params["query"])},
            lambda: remote_channels.has_adapter("mailru"),
            param_hints={"search": {"query": "короткая фраза, которую нужно найти в недавних письмах разрешённых отправителей"}},
        )
    )
    connector_registry.register(
        MailAllowlistConnector(
            lambda recipient, subject, text: remote_channels.send_mailru(recipient, subject, text),
            settings.mailru_allowed_recipients,
            lambda: remote_channels.has_adapter("mailru"),
            owner_recipient=next(
                (item for item in sorted(settings.mailru_owner_addresses) if item in settings.mailru_allowed_recipients),
                None,
            ),
        )
    )
    connector_registry.register(LocalChatConnector(lambda session_id, text: store.add_assistant_message("local", session_id, text)))
    artifact_store = ArtifactStore(store)
    work_cycle = WorkCycle(
        store,
        model_provider,
        connectors=connector_registry,
        artifacts=artifact_store,
        task_files_root=settings.local_files_root,
        skill_store=SkillStore(),
        scheduler=orchestrator.scheduler,
    )
    connector_registry.trusted_apps = dict(settings.trusted_apps)  # roadmap 18: the owner's list only
    if settings.chat_agent_enabled:
        # Autonomy in chat: the model plans steps; each step goes through the same gate and cycle.
        orchestrator.task_loop = lambda text: run_chat_turn(store, connector_registry, chat_model, work_cycle, text)
    work_cycle_runner = WorkCycleRunner(
        work_cycle,
        settings.work_cycle_interval_seconds,
        is_busy=lambda: orchestrator.scheduler.interactive_waiting,
    )
    import_previews: PreviewTokens[PreparedPortableImport] = PreviewTokens(ttl_seconds=600, max_entries=10)
    retention_previews: PreviewTokens[dict[str, int | None]] = PreviewTokens(ttl_seconds=600, max_entries=20)
    history_deletion_previews: PreviewTokens[dict[str, Any]] = PreviewTokens(ttl_seconds=600, max_entries=20)
    local_file_reader = LocalFileReader(settings.local_files_root, root_label="data/aic-files")
    local_file_previews: PreviewTokens[dict[str, Any]] = PreviewTokens(ttl_seconds=600, max_entries=20)
    web_root = Path(__file__).resolve().parents[1] / "web"
    local_ui_path = web_root / "local-dashboard.html"
    avatar_path = web_root / "aic-terminal-avatar.png"
    favicon_path = web_root / "aic-favicon.png"
    status_preview_path = web_root / "status-dashboard.html"
    allowed_origins = {
        f"http://127.0.0.1:{settings.port}",
        f"http://localhost:{settings.port}",
    }

    def _collect_startup_snapshot() -> StartupSnapshot:
        try:
            model_name = model_provider.current_model()
            model_ready = bool(model_provider.model_available())
        except Exception:  # noqa: BLE001 - status only; never fail the notice
            model_name, model_ready = "неизвестна", False
        return StartupSnapshot(
            started_at=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            work_cycle_enabled=bool(store.work_cycle_enabled()),
            runner_running=bool(work_cycle_runner.is_running),
            interval_seconds=float(work_cycle_runner.interval_seconds),
            model_name=model_name,
            model_ready=model_ready,
            active_items=len(store.list_work_items(status="active", limit=200)),
            paused_items=len(store.list_work_items(status="paused", limit=200)),
            awaiting_items=len(store.list_work_items(status="awaiting_approval", limit=200)),
        )

    async def _send_startup_notice() -> None:
        try:
            snapshot = await asyncio.to_thread(_collect_startup_snapshot)
            await send_startup_notice(
                settings.telegram_bot_token or "",
                settings.telegram_owner_user_ids,
                build_startup_notice(snapshot),
            )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - best effort
            logger.warning("Startup notice failed; the server keeps running.")

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        store.initialize()
        # Steps interrupted by a previous stop are failed and their tasks paused; never re-run.
        store.recover_interrupted_work()
        local_file_reader.ensure_root()
        task_runner.start()
        work_cycle_runner.start()
        notice_task = None
        if settings.telegram_startup_notice_enabled and settings.telegram_bot_token and settings.telegram_allowed_user_ids:
            notice_task = asyncio.create_task(_send_startup_notice())
        await remote_channels.start()
        try:
            start_yandex = getattr(yandex_access, "start", None)
            if start_yandex is not None:
                await start_yandex()
            yield
        finally:
            if notice_task is not None:
                notice_task.cancel()
            await remote_channels.stop()
            close_yandex = getattr(yandex_access, "aclose", None)
            if close_yandex is not None:
                await close_yandex()
            else:
                stop_yandex = getattr(yandex_access, "stop", None)
                if stop_yandex is not None:
                    await stop_yandex()
                yandex_access.close()
            work_cycle_runner.stop()
            task_runner.stop()
            orchestrator.scheduler.close()
            model_provider.close()
            if search_provider is not None:
                search_provider.close()

    app = FastAPI(
        title="Local AIC Core",
        version="0.4.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])
    app.state.settings = settings
    app.state.store = store
    app.state.model_provider = model_provider
    app.state.model_registry = model_registry
    app.state.orchestrator = orchestrator
    app.state.task_runner = task_runner
    app.state.remote_channels = remote_channels
    app.state.work_cycle = work_cycle
    app.state.yandex_access = yandex_access
    app.state.search_provider = search_provider
    app.state.research_workflow = research_workflow

    def local_file_reader_for(root_id: str) -> LocalFileReader:
        if root_id == "default":
            return local_file_reader
        allowed_root = store.get_allowed_local_file_root(root_id)
        if allowed_root is None:
            raise HTTPException(status_code=404, detail="The selected folder is not in the allowed list.")
        try:
            path_value = allowed_root["path"]
            if not isinstance(path_value, str) or not Path(path_value).is_absolute():
                raise LocalFilesUnavailable("The stored folder path is invalid.")
            root = LocalFileReader.validate_selected_root(path_value)
        except LocalFilesUnavailable:
            raise HTTPException(
                status_code=503,
                detail="The selected folder is unavailable or no longer passes the safety checks.",
            ) from None
        return LocalFileReader(root, create_root=False, root_label=root.name or "selected folder")

    def local_file_root_entry(root_id: str, path: str, label: str, is_default: bool) -> dict[str, Any]:
        try:
            local_file_reader_for(root_id).ensure_root()
            available = True
        except (HTTPException, LocalFilesUnavailable):
            available = False
        return {
            "root_id": root_id,
            "label": label,
            "path": path,
            "is_default": is_default,
            "available": available,
        }

    @app.middleware("http")
    async def local_request_guard(request: Request, call_next):
        response: Response | None = None
        client_host = request.client.host if request.client else None
        try:
            client_address = ipaddress.ip_address(client_host) if client_host else None
            is_loopback = bool(
                client_address
                and (
                    client_address.is_loopback
                    or (getattr(client_address, "ipv4_mapped", None) is not None and client_address.ipv4_mapped.is_loopback)
                )
            )
        except ValueError:
            is_loopback = False
        origin = request.headers.get("origin")
        fetch_site = request.headers.get("sec-fetch-site")
        if not is_loopback:
            response = JSONResponse(status_code=403, content={"detail": "This service accepts loopback clients only."})
        elif origin and origin not in allowed_origins:
            response = JSONResponse(status_code=403, content={"detail": "Browser Origin is not allowed."})
        elif fetch_site == "cross-site":
            response = JSONResponse(status_code=403, content={"detail": "Cross-site browser requests are not allowed."})
        raw_size = request.headers.get("content-length")
        request_limit = 2_000_000 if request.url.path == "/v1/import/preview" else 256_000
        if response is None and request.method in {"POST", "PUT", "PATCH"} and raw_size is None:
            response = JSONResponse(status_code=411, content={"detail": "Content-Length is required for local API writes."})
        if response is None and raw_size is not None:
            try:
                if int(raw_size) < 0:
                    response = JSONResponse(status_code=400, content={"detail": "Invalid Content-Length."})
                elif int(raw_size) > request_limit:
                    response = JSONResponse(status_code=413, content={"detail": "Request body is too large."})
            except ValueError:
                response = JSONResponse(status_code=400, content={"detail": "Invalid Content-Length."})
        if response is None:
            response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; img-src 'self' data:; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
        )
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.get("/", response_class=HTMLResponse)
    def local_ui() -> HTMLResponse:
        if not local_ui_path.is_file():
            raise HTTPException(status_code=404, detail="Local dashboard is not installed.")
        return HTMLResponse(local_ui_path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})

    @app.get("/assets/aic-terminal-avatar.png")
    def local_terminal_avatar() -> FileResponse:
        if not avatar_path.is_file():
            raise HTTPException(status_code=404, detail="The local AIC avatar asset is not installed.")
        return FileResponse(avatar_path, media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/assets/aic-favicon.png")
    @app.get("/favicon.ico")
    def local_favicon() -> FileResponse:
        if not favicon_path.is_file():
            raise HTTPException(status_code=404, detail="The local AIC favicon asset is not installed.")
        return FileResponse(favicon_path, media_type="image/png", headers={"Cache-Control": "public, max-age=3600"})

    @app.get("/status-preview", response_class=HTMLResponse)
    def status_preview() -> HTMLResponse:
        if not status_preview_path.is_file():
            raise HTTPException(status_code=404, detail="Static status preview is not installed.")
        return HTMLResponse(status_preview_path.read_text(encoding="utf-8"))

    def search_status_snapshot() -> dict[str, Any]:
        if search_provider is None:
            return {
                "enabled": False,
                "provider": None,
                "connection": "disabled",
                "requests_today": 0,
                "daily_limit": settings.search_max_requests_per_day,
                "max_results": settings.search_max_results,
                "max_pages": settings.research_max_pages,
                "paid_provider": False,
            }
        probe = getattr(search_provider, "is_available", None)
        try:
            available = bool(probe()) if callable(probe) else True
        except Exception:
            available = False
        return {
            "enabled": True,
            "provider": "searxng",
            "connection": "online" if available else "offline",
            "requests_today": orchestrator.search_usage_today(),
            "daily_limit": settings.search_max_requests_per_day,
            "max_results": settings.search_max_results,
            "max_pages": settings.research_max_pages,
            "paid_provider": False,
        }

    @app.get("/v1/model")
    def primary_model_settings() -> dict[str, Any]:
        try:
            return model_registry.snapshot()
        except ModelRegistryError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None

    @app.put("/v1/model")
    def update_primary_model(body: PrimaryModelUpdate) -> dict[str, Any]:
        try:
            return model_registry.select(body.model)
        except ModelSelectionError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        except ModelCatalogUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        except ModelRegistryError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from None

    @app.get("/v1/status")
    def local_status() -> dict[str, Any]:
        try:
            model_ready = model_provider.model_available()
        except OllamaUnavailable:
            model_ready = False
        scheduler_active = orchestrator.scheduler.active_kind
        runtime = {
            **orchestrator.telemetry.snapshot(),
            "scheduler_active_kind": scheduler_active,
            "interactive_waiting": orchestrator.scheduler.interactive_waiting,
        }
        summary = store.status_summary()
        remote_status = remote_channels.snapshot()
        search_status = search_status_snapshot()
        yandex_status = yandex_access.snapshot()
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "service": {"status": "online"},
            "model": {
                "provider": "ollama-local",
                "status": "ready" if model_ready else "unavailable",
            },
            "activity": {"state": "busy" if scheduler_active or runtime["model_calls_in_flight"] else "idle"},
            "runtime": runtime,
            "tasks": summary["tasks"],
            "task_executor": task_runner.snapshot(),
            "storage": {
                "sessions": summary["sessions"],
                "messages": summary["messages"],
                "memory_entries": sum(summary["memory"].values()),
                "knowledge_entries": sum(summary["knowledge"].values()),
                "journal_entries": summary["journal_entries"],
            },
            "integrations": {
                "search": search_status,
                "telegram_web_search": {
                    "enabled": settings.telegram_web_search_enabled,
                    "available": bool(
                        settings.telegram_web_search_enabled
                        and remote_status["telegram"]["configured"]
                        and remote_status["telegram"]["running"]
                        and search_status["enabled"]
                        and search_status["connection"] == "online"
                    ),
                },
                "telegram": "configured" if remote_status["telegram"]["configured"] else "disabled",
                "mailru": "configured" if remote_status["mailru"]["configured"] else "disabled",
                "yandex": yandex_status,
                "external_services": sum(int(remote_status[name]["configured"]) for name in ("telegram", "mailru")),
                "tools": "disabled",
            },
            "ui_connectors": ui_connector_visibility(remote_status, search_status, yandex_status),
            "remote_channels": remote_status,
            "remote_monitoring": {"publication": "disabled", "safe_static_export": True},
        }

    @app.get("/v1/status/public")
    def status_for_static_monitor() -> dict[str, Any]:
        return public_status(local_status())

    @app.get("/health/live")
    def live() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/health/ready")
    def ready() -> dict[str, str]:
        try:
            available = model_provider.model_available()
        except OllamaUnavailable as exc:
            raise HTTPException(status_code=503, detail="Local Ollama API is unavailable.") from exc
        if not available:
            raise HTTPException(status_code=503, detail="Configured model is not present in Ollama.")
        return {"status": "ready"}

    @app.get("/v1/capabilities")
    def capabilities() -> dict[str, Any]:
        remote_status = remote_channels.snapshot()
        search_status = search_status_snapshot()
        yandex_status = yandex_access.snapshot()
        telegram_status = remote_status["telegram"]
        mailru_status = remote_status["mailru"]
        return {
            "chat": True,
            "model_provider": "ollama-local",
            "search": {
                **search_status,
                "automatic_in_local_chat": search_status["enabled"],
                "remote_channels_enabled": settings.telegram_web_search_enabled,
                "telegram_enabled": settings.telegram_web_search_enabled,
                "telegram_available": bool(
                    settings.telegram_web_search_enabled
                    and telegram_status["configured"]
                    and telegram_status["running"]
                    and search_status["enabled"]
                    and search_status["connection"] == "online"
                ),
                "mailru_enabled": False,
                "geolocation_enabled": False,
                "query_history_sent": False,
            },
            "local_files": {
                "enabled": True,
                "root_label": "data/aic-files",
                "additional_roots": True,
                "root_management": "owner_allowlist",
                "folder_picker": "windows_native_dialog",
                "read_only": True,
                "manual_scan": True,
                "confirmation_required_for_storage": True,
            },
            "portable_export": True,
            "portable_import": {"enabled": True, "mode": "merge_only", "preview_and_confirmation": True},
            "retention": {"enabled": True, "automatic": False, "preview_and_confirmation": True},
            "remote_channels": {
                "telegram": {
                    "configured": telegram_status["configured"],
                    "transport": "bot_api_long_polling",
                    "private_allowlisted_users_only": True,
                    "text_only": telegram_status["text_only"],
                    "voice_replies_enabled": telegram_status.get("voice_replies_enabled", False),
                    "voice_engine": telegram_status.get("voice_engine", "disabled"),
                    "attachments": False,
                    "local_files_and_tools": False,
                },
                "mailru": {
                    "configured": mailru_status["configured"],
                    "transport": "imap_ssl_smtp_ssl",
                    "allowlisted_senders_and_recipients_only": True,
                    "text_only": True,
                    "attachments": False,
                    "mailbox_mutations": False,
                    "automated_email_limit_per_24h": settings.mailru_max_automated_emails_per_day,
                    "local_files_and_general_tools": False,
                },
            },
            "yandex_data": {
                "mail": {
                    "configured": yandex_status["mail"]["configured"],
                    "transport": "imap_ssl_read_only",
                    "on_demand_only": False,
                    "content_on_demand_only": True,
                    "connection_polling": yandex_status["mail"].get("automatic_polling", False),
                    "smtp": False,
                    "attachments": False,
                    "mailbox_mutations": False,
                },
                "disk": {
                    "configured": yandex_status["disk"]["configured"],
                    "transport": "webdav_https_read_only",
                    "on_demand_only": True,
                    "text_preview": True,
                    "explicit_download": True,
                    "upload_rename_delete_publish": False,
                    "yandex_360_plan_required": True,
                },
                "credentials_in_status": False,
                "automatic_polling": yandex_status["mail"].get("automatic_polling", False),
                "automatic_polling_scope": "mail_connection_preflight",
                "disk_automatic_polling": False,
            },
            "tools_enabled": False,
            "general_tools_enabled": False,
            "connected_services": (
                ["searxng"]
                if search_status["enabled"] and search_status["connection"] == "online"
                else []
            ),
            "configured_remote_channels": [
                name for name, status in remote_status.items() if name in {"telegram", "mailru"} and status["configured"]
            ],
            "tool_policy": "deny-by-default",
        }

    def yandex_http_exception(error: YandexConnectorError) -> HTTPException:
        if error.code in {"mail_query_invalid", "disk_path_invalid"}:
            status_code = 422
        elif error.code == "disk_not_found":
            status_code = 404
        elif error.code == "disk_file_too_large":
            status_code = 413
        elif error.code == "disk_unsupported_type":
            status_code = 415
        elif error.code == "disk_payment_required":
            status_code = 402
        else:
            status_code = 503
        return HTTPException(status_code=status_code, detail=error.user_message)

    @app.post("/v1/mailru/search")
    def search_mailru(body: MailruSearchRequest) -> dict[str, Any]:
        try:
            results = remote_channels.search_mailru(body.query)
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail="Поиск Mail.ru отклонён: укажите фразу от 1 до 120 символов.",
            ) from None
        except Exception:
            # Do not expose IMAP errors, mailbox addresses, credentials or paths.
            raise HTTPException(
                status_code=503,
                detail="Mail.ru временно недоступен или не настроен. Письма не изменялись.",
            ) from None
        if not isinstance(results, list):
            raise HTTPException(
                status_code=503,
                detail="Mail.ru вернул недопустимый ответ. Письма не изменялись.",
            )
        safe_results = []
        for item in results[:5]:
            if not isinstance(item, dict):
                continue
            safe_results.append(
                {
                    "date": item.get("date", "")[:80] if isinstance(item.get("date", ""), str) else "",
                    "subject": item.get("subject", "")[:180] if isinstance(item.get("subject", ""), str) else "",
                    "text": item.get("text", "")[:1000] if isinstance(item.get("text", ""), str) else "",
                }
            )
        return {"count": len(safe_results), "results": safe_results, "read_only": True}

    @app.post("/v1/yandex/mail/search")
    def search_yandex_mail(body: YandexMailSearchRequest) -> dict[str, Any]:
        try:
            results = yandex_access.search_mail(body.query)
        except YandexConnectorError as exc:
            raise yandex_http_exception(exc) from None
        return {"count": len(results), "results": results, "read_only": True}

    @app.post("/v1/yandex/disk/list")
    def list_yandex_disk(body: YandexDiskPathRequest) -> dict[str, Any]:
        try:
            return yandex_access.list_disk(body.path)
        except YandexConnectorError as exc:
            raise yandex_http_exception(exc) from None

    @app.post("/v1/yandex/disk/read")
    def read_yandex_disk_text(body: YandexDiskPathRequest) -> dict[str, Any]:
        try:
            return yandex_access.read_disk(body.path)
        except YandexConnectorError as exc:
            raise yandex_http_exception(exc) from None

    @app.post("/v1/yandex/disk/download")
    def download_yandex_disk_file(body: YandexDiskPathRequest) -> Response:
        try:
            result = yandex_access.download_disk(body.path)
        except YandexConnectorError as exc:
            raise yandex_http_exception(exc) from None
        filename = str(result["filename"])
        encoded_filename = quote(filename, safe="")
        headers = {
            "Content-Disposition": f"attachment; filename=\"yandex-file\"; filename*=UTF-8''{encoded_filename}",
            "Content-Length": str(len(result["content"])),
            "X-Content-Type-Options": "nosniff",
        }
        return Response(content=result["content"], media_type="application/octet-stream", headers=headers)

    @app.get("/v1/local-files/roots")
    def list_local_file_roots() -> dict[str, Any]:
        roots = [local_file_root_entry("default", "data/aic-files", "data/aic-files", True)]
        for item in store.list_allowed_local_file_roots():
            saved_path = str(item["path"])
            label = Path(saved_path).name or "selected folder"
            roots.append(local_file_root_entry(str(item["id"]), saved_path, label, False))
        return {"roots": roots}

    @app.get("/v1/task-folders")
    def list_task_folders() -> dict[str, Any]:
        """Task folders in the AIC folder. The list shows title and id; the disk path is only for the details."""

        folders = []
        for item in store.list_work_items(limit=200):
            try:
                folder = task_folder(settings.local_files_root, item["id"])
            except TaskFileError:
                continue
            if not folder.is_dir() or folder.is_symlink():
                continue
            names = sorted(
                p.name for p in folder.iterdir() if p.is_file() and not p.is_symlink() and not p.name.startswith(".")
            )
            folders.append(
                {
                    "work_item_id": item["id"],
                    "short_id": item["id"][:8],
                    "title": item["title"],
                    "files": names,
                    "path": f"data/aic-files/tasks/{item['id']}",
                }
            )
        return {"folders": folders}

    @app.post("/v1/local-files/roots/pick")
    def pick_local_file_root() -> dict[str, Any]:
        """Open the native Windows folder chooser; never accept a browser-supplied path."""
        try:
            selected = pick_windows_folder()
        except LocalFilesUnavailable as exc:
            is_unsupported = "only on Windows" in str(exc)
            raise HTTPException(
                status_code=501 if is_unsupported else 503,
                detail=(
                    "Native folder selection is available only when AIC runs on Windows."
                    if is_unsupported
                    else "The Windows folder chooser could not be opened."
                ),
            ) from None
        if selected is None:
            return {"status": "cancelled"}

        try:
            selected_root = LocalFileReader.validate_selected_root(selected)
            default_root = LocalFileReader.validate_selected_root(local_file_reader.root)
        except LocalFilesUnavailable:
            raise HTTPException(
                status_code=422,
                detail="Choose an existing local folder without symbolic links or other reparse points.",
            ) from None

        selected_key = os.path.normcase(str(selected_root))
        default_key = os.path.normcase(str(default_root))
        if selected_key == default_key:
            return {
                "status": "already_allowed",
                "root": local_file_root_entry("default", "data/aic-files", "data/aic-files", True),
            }

        existing = next(
            (
                item
                for item in store.list_allowed_local_file_roots()
                if os.path.normcase(str(item["path"])) == selected_key
            ),
            None,
        )
        if existing is not None:
            root_id = str(existing["id"])
            status = "already_allowed"
        else:
            try:
                item = store.add_allowed_local_file_root(str(selected_root))
            except Exception:
                raise HTTPException(status_code=503, detail="The selected folder could not be added to the allowlist.") from None
            root_id = str(item["id"])
            status = "added"
        root = local_file_root_entry(root_id, str(selected_root), selected_root.name or "selected folder", False)
        return {"status": status, "root": root}

    @app.delete("/v1/local-files/roots/{root_id}")
    def remove_local_file_root(root_id: str) -> dict[str, Any]:
        if root_id == "default":
            raise HTTPException(status_code=409, detail="The standard data/aic-files folder cannot be removed.")
        if store.get_allowed_local_file_root(root_id) is None:
            raise HTTPException(status_code=404, detail="The selected folder is not in the allowed list.")
        if not store.delete_allowed_local_file_root(root_id):
            raise HTTPException(status_code=404, detail="The selected folder is not in the allowed list.")
        revoked = local_file_previews.discard_where(lambda item: item.get("root_id") == root_id)
        return {"status": "removed", "root_id": root_id, "pending_previews_revoked": revoked}

    @app.get("/v1/local-files")
    def scan_local_files(root_id: str = Query(default="default", min_length=1, max_length=64)) -> dict[str, Any]:
        """Manually list metadata for eligible files under one allowlisted root."""
        reader = local_file_reader_for(root_id)
        try:
            result = reader.scan()
            return {"root_id": root_id, **result}
        except LocalFilesUnavailable:
            raise HTTPException(status_code=503, detail="The allowed local-files folder is unavailable.") from None
        except Exception:
            raise HTTPException(status_code=503, detail="The allowed local-files folder could not be scanned.") from None

    @app.post("/v1/local-files/preview")
    def preview_local_file(body: LocalFilePreviewRequest) -> dict[str, Any]:
        reader = local_file_reader_for(body.root_id)
        try:
            prepared = reader.preview(body.relative_path)
        except LocalFileError as exc:
            if exc.code == "file_too_large":
                status_code, detail = 413, "The selected file exceeds the 1 MiB limit."
            elif exc.code == "unsupported_type":
                status_code, detail = 415, "Only TXT, Markdown, CSV and JSON files are allowed."
            elif exc.code in {"invalid_path", "path_not_allowed", "not_found", "not_a_regular_file"}:
                status_code, detail = 404, "The selected file is not available in the allowed folder."
            else:
                status_code, detail = 422, "The selected file could not be safely previewed."
            raise HTTPException(status_code=status_code, detail=detail) from None
        except LocalFilesUnavailable:
            raise HTTPException(status_code=503, detail="The allowed local-files folder is unavailable.") from None
        except Exception:
            raise HTTPException(status_code=422, detail="The selected file could not be safely previewed.") from None

        prepared["root_id"] = body.root_id
        prepared["root_label"] = reader.root_label
        preview_id = local_file_previews.issue(prepared)
        return {
            "preview_id": preview_id,
            "expires_in_seconds": 600,
            "root_id": body.root_id,
            "root_label": reader.root_label,
            "relative_path": prepared["relative_path"],
            "size_bytes": prepared["size_bytes"],
            "content_sha256": prepared["content_sha256"],
            "character_count": prepared["character_count"],
            "redactions": prepared["redactions"],
            "chunk_count": prepared["chunk_count"],
            "preview_text": prepared["preview_text"],
            "trust": "untrusted_local_file",
            "persistent_write_performed": False,
        }

    @app.post("/v1/local-files/import")
    def import_local_file_candidates(body: LocalFileImportRequest) -> dict[str, Any]:
        prepared = local_file_previews.take(body.preview_id)
        if prepared is None:
            raise HTTPException(status_code=410, detail="File preview expired or was already used; preview the file again.")
        root_id = str(prepared.get("root_id", "default"))
        if root_id != "default":
            if store.get_allowed_local_file_root(root_id) is None:
                raise HTTPException(status_code=410, detail="The folder was removed from the allowlist; preview it again.")
            # Re-check in case the selected folder was replaced with a reparse point
            # after preview; importing does not re-read the source file.
            local_file_reader_for(root_id)
        relative_path = prepared["relative_path"]
        root_label = str(prepared.get("root_label", "data/aic-files"))
        total_chunks = len(prepared["chunks"])
        source_ref = relative_path if root_id == "default" else f"approved-{root_id}/{relative_path}"
        title_base = relative_path if root_id == "default" else f"{root_label}/{relative_path}"
        chunks = []
        for index, content in enumerate(prepared["chunks"]):
            part_label = f" (часть {index + 1}/{total_chunks})"
            title = f"{title_base}{part_label}"
            if len(title) > 200:
                title = f"{title_base[:199 - len(part_label)]}…{part_label}"
            chunks.append((title, content, source_ref))
        try:
            saved = orchestrator.scheduler.run_interactive(lambda: store.add_local_file_candidates(chunks))
        except Exception:
            raise HTTPException(
                status_code=409,
                detail="The local-file candidates were not saved; the database transaction was rolled back.",
            ) from None
        return {
            "status": "saved_as_candidates",
            "root_id": root_id,
            "root_label": root_label,
            "relative_path": relative_path,
            "candidate_entries_created": len(saved),
            "content_sha256": prepared["content_sha256"],
            "redactions": prepared["redactions"],
            "storage_permission": "unknown",
            "trust": "untrusted_local_file",
        }

    @app.get("/v1/work-cycle")
    def get_work_cycle() -> dict[str, Any]:
        return {
            "enabled": store.work_cycle_enabled(),
            "runner_running": work_cycle_runner.is_running,
            "interval_seconds": int(work_cycle_runner.interval_seconds),
        }

    @app.put("/v1/work-cycle")
    def set_work_cycle(body: WorkCycleToggle) -> dict[str, Any]:
        return {"enabled": store.set_work_cycle_enabled(body.enabled)}

    @app.post("/v1/work-cycle/tick")
    def tick_work_cycle(max_steps: int = Query(default=1, ge=1, le=5)) -> dict[str, Any]:
        return work_cycle.tick(max_steps)

    @app.post("/v1/work-cycle/kill-switch")
    def work_cycle_kill_switch() -> dict[str, Any]:
        result = store.kill_switch()
        store.add_journal_entry("work_cycle_kill_switch", f"Цикл остановлен; приостановлено задач: {result['paused_items']}.")
        return {"enabled": False, **result}

    @app.get("/v1/work-items")
    def list_work_items(
        origin: Literal["global", "aic", "user"] | None = None,
        status: Literal["draft", "awaiting_approval", "active", "paused", "completed", "cancelled"] | None = None,
        limit: int = Query(default=50, ge=1, le=200),
    ) -> list[dict[str, Any]]:
        return store.list_work_items(origin=origin, status=status, limit=limit)

    @app.post("/v1/work-items", status_code=201)
    def create_work_item(body: WorkItemCreate) -> dict[str, Any]:
        try:
            return store.create_work_item(
                body.title,
                body.goal,
                origin=body.origin,
                requested_level=body.requested_level,
                step_budget=body.step_budget,
                parent_id=body.parent_id,
                priority=body.priority,
                money_budget=body.money_budget,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/v1/work-items/{work_item_id}")
    def get_work_item(work_item_id: str) -> dict[str, Any]:
        item = store.get_work_item(work_item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Work item not found.")
        return item

    @app.put("/v1/work-items/{work_item_id}/schedule")
    def set_work_schedule(work_item_id: str, body: WorkScheduleSet) -> dict[str, Any]:
        item = store.get_work_item(work_item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Work item not found.")
        if body.time is not None and not re.fullmatch(r"([01][0-9]|2[0-3]):[0-5][0-9]", body.time):
            raise HTTPException(status_code=422, detail="Время расписания: ЧЧ:ММ.")
        if body.time is not None and decide("automation.run_recurring", item["approved_level"]) is not Decision.ALLOW:
            raise HTTPException(status_code=409, detail="Ежедневный запуск требует одобрения уровня 3.")
        try:
            updated = store.set_work_schedule(work_item_id, body.time, body.weekdays, body.dates)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store.add_journal_entry("work_schedule", "Расписание выключено" if body.time is None else f"Расписание: {body.time}")
        return updated or {}

    @app.post("/v1/goals", status_code=201)
    def create_goal(body: GoalCreate) -> dict[str, Any]:
        try:
            return submit_goal(
                store,
                connector_registry,
                goal_templates,
                body.goal,
                model=interactive_model,
                gap_limit=settings.gap_proposal_daily_limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @app.get("/v1/connectors")
    def list_connectors() -> dict[str, Any]:
        return {"connectors": connector_registry.describe()}

    @app.get("/v1/work-step-kinds")
    def list_work_step_kinds() -> dict[str, Any]:
        return {"kinds": connector_registry.step_kind_catalog()}

    @app.post("/v1/work-items/{work_item_id}/steps", status_code=201)
    def add_work_step(work_item_id: str, body: WorkStepCreate) -> dict[str, Any]:
        try:
            canonical = connector_registry.check_step(body.action_kind, body.params)
            params_json = json.dumps(canonical, ensure_ascii=False) if canonical is not None else None
            item = store.add_work_step(work_item_id, body.title, body.action_kind, params_json)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="Work item not found.")
        return item

    @app.post("/v1/work-items/{work_item_id}/scope-request")
    def request_work_scope(work_item_id: str) -> dict[str, Any]:
        try:
            item = store.request_work_item_scope(work_item_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=404, detail="Work item not found.")
        return item

    @app.post("/v1/work-items/{work_item_id}/{action}")
    def work_item_action(work_item_id: str, action: Literal["pause", "resume", "complete", "cancel"]) -> dict[str, Any]:
        try:
            item = store.set_work_item_status(work_item_id, action)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if item is None:
            raise HTTPException(status_code=409, detail="Work item cannot make this transition.")
        return item

    @app.delete("/v1/work-items/{work_item_id}")
    def delete_work_item(work_item_id: str) -> dict[str, Any]:
        try:
            files = store.delete_work_item(work_item_id)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if files is None:
            raise HTTPException(status_code=404, detail="Work item not found.")
        artifact_store.remove_files(files)
        return {"deleted": True, "work_item_id": work_item_id}

    @app.post("/v1/work-items/{work_item_id}/steps/{step_id}/authorize")
    def authorize_work_step(work_item_id: str, step_id: str) -> dict[str, Any]:
        result = store.authorize_step(
            work_item_id, step_id, self_send_enabled=connector_registry.self_send_enabled
        )
        if result is None:
            raise HTTPException(status_code=404, detail="Work step not found.")
        return result

    @app.post("/v1/work-approvals/{approval_id}/decision")
    def decide_work_approval(approval_id: str, body: WorkApprovalDecision) -> dict[str, Any]:
        result = store.decide_owner_approval(approval_id, body.approve)
        if result is None:
            raise HTTPException(status_code=404, detail="Pending approval not found.")
        return result

    @app.get("/v1/history/sessions")
    def list_history_sessions(
        channel: Literal["local", "telegram", "mailru"] | None = None,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        try:
            sessions = store.list_history_sessions(channel=channel, limit=limit)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"sessions": sessions, "channels": ["local", "telegram", "mailru"]}

    @app.get("/v1/history/messages")
    def list_history_messages(
        channel: Literal["local", "telegram", "mailru"],
        session_id: str = Query(min_length=1, max_length=128),
        before_id: int | None = Query(default=None, ge=1),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> dict[str, Any]:
        try:
            result = store.list_history_messages(channel, session_id, before_id=before_id, limit=limit)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {"channel": channel, "session_id": session_id, **result}

    @app.get("/v1/history/search")
    def search_history(
        q: str = Query(min_length=1, max_length=500),
        channel: Literal["local", "telegram", "mailru"] | None = None,
        limit: int = Query(default=10, ge=1, le=20),
    ) -> dict[str, Any]:
        try:
            hits = store.search_history(q, channel=channel, limit=limit)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return {
            "hits": [
                {
                    "id": item["id"],
                    "channel": item["channel"],
                    "session_id": item["session_id"],
                    "role": item["role"],
                    "created_at": item["created_at"],
                    "excerpt": item["excerpt"],
                }
                for item in hits
            ]
        }

    @app.post("/v1/history/deletion/preview")
    def preview_history_deletion(body: HistoryDeletePreviewRequest) -> dict[str, Any]:
        plan = body.plan.as_dict()
        try:
            counts = store.preview_history_deletion(plan)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        preview_id = history_deletion_previews.issue({"plan": plan, "purge_backups": body.purge_backups})
        warnings = [
            "Удаление касается только локальных записей AIC и не удаляет/редактирует сообщения в исходных аккаунтах Telegram или Mail.ru.",
            "Удаление из активной базы не означает удаления из резервных копий.",
            "Незавершённые/ожидающие ответы в локальном remote-дедупе для затронутых сессий закрываются, а сохранённый там reply_text очищается; уже начавшуюся сетевую отправку это не отменит. Исходные сообщения Telegram/Mail.ru не меняются.",
            "Физическое стирание с носителя, SSD, журналов или копий ОС не гарантируется.",
        ]
        if body.purge_backups:
            warnings.append("В этом preview отдельно выбрано необратимое удаление совпадающих записей из AIC-backup файлов.")
        if counts["backups_unreadable"]:
            warnings.append("Часть backup-файлов не удалось проверить; их очистка не может быть подтверждена этим preview.")
        return {
            "preview_id": preview_id,
            "expires_in_seconds": 600,
            "plan": plan,
            "purge_backups": body.purge_backups,
            "would_delete": counts,
            "warnings": warnings,
        }

    @app.post("/v1/history/deletion/apply")
    def apply_history_deletion(body: HistoryDeleteApplyRequest) -> dict[str, Any]:
        preview = history_deletion_previews.take(body.preview_id)
        if preview is None:
            raise HTTPException(status_code=410, detail="History deletion preview expired or was already used; preview again.")
        if not body.confirm_active:
            raise HTTPException(status_code=422, detail="Explicit confirmation of active-database deletion is required.")
        purge_backups = preview.get("purge_backups") is True
        if purge_backups and not body.confirm_backups:
            raise HTTPException(status_code=422, detail="Separate explicit confirmation of AIC-backup deletion is required.")
        if not purge_backups and body.confirm_backups:
            raise HTTPException(status_code=422, detail="Backup deletion was not part of this preview; create a new preview first.")
        plan = preview.get("plan")
        try:
            result = orchestrator.scheduler.run_interactive(
                lambda: store.apply_history_deletion(plan, purge_backups=purge_backups)
            )
        except (ValueError, RuntimeError, OSError, sqlite3.DatabaseError) as exc:
            raise HTTPException(status_code=409, detail="History deletion failed; the active database transaction was rolled back where possible.") from exc
        return {
            "status": "applied",
            **result,
            "warning": "AIC originals in Telegram/Mail.ru were not changed. Secure physical erasure from SSD/media is not guaranteed.",
        }

    @app.post("/v1/chat", response_model=ChatResponse)
    def chat(body: ChatRequest) -> ChatResponse:
        session_id = body.session_id or uuid4()
        command_reply = command_router.execute(body.message, CHANNEL_CHAT, str(session_id), is_owner=True)
        if command_reply is not None:
            return ChatResponse(session_id=session_id, channel="local", reply=command_reply)
        data_source: Literal["none", "yandex_mail", "yandex_disk"] = "none"
        try:
            command = _parse_yandex_chat_command(body.message)
            if command is None:
                result = orchestrator.reply_with_details(Channel.LOCAL, session_id, body.message)
            else:
                operation, argument = command
                if operation == "mail":
                    mail_results = yandex_access.search_mail(argument)
                    yandex_context = {
                        "source": "yandex_mail",
                        "data": {"query": argument or "latest messages", "results": mail_results},
                    }
                    data_source = "yandex_mail"
                elif operation == "disk_list":
                    listing = yandex_access.list_disk(argument or "/")
                    entries = listing.get("entries", [])
                    if not isinstance(entries, list):
                        raise YandexConnectorError("disk_response_invalid")
                    compact_entries = [
                        {
                            "name": item.get("name", "")[:255] if isinstance(item, dict) and isinstance(item.get("name"), str) else "",
                            "is_directory": item.get("is_directory") is True if isinstance(item, dict) else False,
                            "size_bytes": item.get("size_bytes") if isinstance(item, dict) and isinstance(item.get("size_bytes"), int) else None,
                        }
                        for item in entries[:20]
                    ]
                    yandex_context = {
                        "source": "yandex_disk_listing",
                        "data": {
                            "path": str(listing.get("path", argument or "/"))[:512],
                            "entries": compact_entries,
                            "truncated": listing.get("truncated") is True or len(entries) > 20,
                        },
                    }
                    data_source = "yandex_disk"
                else:
                    preview = yandex_access.read_disk(argument or "")
                    content = preview.get("text", "")
                    if not isinstance(content, str):
                        raise YandexConnectorError("disk_response_invalid")
                    yandex_context = {
                        "source": "yandex_disk_text",
                        "data": {
                            "path": str(preview.get("path", argument or ""))[:512],
                            "text": content[:6500],
                            "redactions": preview.get("redactions", 0),
                            "truncated": preview.get("truncated") is True or len(content) > 6500,
                        },
                    }
                    data_source = "yandex_disk"
                result = orchestrator.reply_with_yandex_context(session_id, body.message, yandex_context)
        except YandexConnectorError as exc:
            raise yandex_http_exception(exc) from None
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except OllamaUnavailable as exc:
            raise HTTPException(
                status_code=503,
                detail="Local Ollama model is unavailable; check Ollama and the configured model.",
            ) from exc
        return ChatResponse(
            session_id=session_id,
            channel="local",
            reply=result.reply,
            search_status=result.search_status,
            history_status=result.history_status,
            history_sources=[ChatHistorySource.model_validate(source) for source in result.history_sources],
            data_source=data_source,
            sources=[ChatSource.model_validate(source) for source in result.sources],
        )

    @app.get("/v1/profile")
    def get_profile() -> dict[str, Any]:
        return store.get_profile()

    @app.put("/v1/profile", response_model=ProfileDocument)
    def set_profile(body: ProfileDocument) -> ProfileDocument:
        profile = store.set_profile(body.model_dump())
        store.add_journal_entry("profile_updated", "Профиль владельца обновлён локально.")
        return ProfileDocument.model_validate(profile)

    @app.get("/v1/export")
    def export_portable(include_sensitive: bool = False) -> Response:
        bundle = store.export_portable_bundle(include_sensitive=include_sensitive)
        store.add_journal_entry(
            "portable_export_created",
            "Создан экспорт профиля, очищенной памяти и заметок с учётом ограничений хранения.",
        )
        payload = json.dumps(bundle, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")
        return Response(
            content=payload,
            media_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="aic-portable-v1.json"'},
        )

    @app.post("/v1/import/preview")
    def preview_portable_import(body: PortableImportPreviewRequest) -> dict[str, Any]:
        try:
            prepared = prepare_portable_import(body.bundle, include_sensitive=body.include_sensitive)
        except PortableBundleError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        payload = prepared.store_payload()
        expected = store.preview_portable_import(payload)
        preview_id = import_previews.issue(prepared)
        warnings = [
            "Это слияние: существующие поля профиля не перезаписываются; конфликтующие значения пропускаются.",
            "Импортированные записи памяти и знаний станут кандидатами и не будут считаться подтверждёнными.",
            "Перед изменением базы создаётся локальный полный backup, содержащий также историю чатов.",
        ]
        if prepared.excluded_sensitive_memory:
            warnings.append("Чувствительные записи памяти исключены; для их включения нужен отдельный флажок и новый preview.")
        if prepared.excluded_restricted_knowledge:
            warnings.append("Записи с ограниченными или неизвестными правами хранения исключены.")
        if prepared.recognized_redactions or prepared.redacted_source_references:
            warnings.append("В импортируемом содержимом распознаны и очищены некоторые token-like значения, пути или ссылки.")
        return {
            "preview_id": preview_id,
            "expires_in_seconds": 600,
            "incoming": prepared.preview_summary(),
            "expected_merge": expected,
            "warnings": warnings,
        }

    @app.post("/v1/import/restore")
    def apply_portable_import(body: PortableImportApplyRequest) -> dict[str, Any]:
        prepared = import_previews.take(body.preview_id)
        if prepared is None:
            raise HTTPException(status_code=410, detail="Import preview expired or was already used; preview the file again.")
        try:
            result = orchestrator.scheduler.run_interactive(
                lambda: store.import_portable_payload(prepared.store_payload())
            )
        except Exception as exc:
            raise HTTPException(
                status_code=409,
                detail="Import was not applied. The database transaction was rolled back; a pre-import backup may be present.",
            ) from exc
        backup_id = result.pop("backup_id", None)
        return {
            "status": "imported",
            "backup_id": backup_id,
            "result": result,
            "excluded": {
                "sensitive_memory": prepared.excluded_sensitive_memory,
                "restricted_knowledge": prepared.excluded_restricted_knowledge,
                "recognized_redactions": prepared.recognized_redactions,
                "sanitized_source_references": prepared.redacted_source_references,
            },
        }

    @app.post("/v1/retention/preview")
    def preview_retention(body: RetentionPreviewRequest) -> dict[str, Any]:
        plan = body.plan.as_dict()
        counts = store.preview_retention(plan)
        preview_id = retention_previews.issue(plan)
        return {
            "preview_id": preview_id,
            "expires_in_seconds": 600,
            "plan": plan,
            "would_delete": counts,
            "automatic_cleanup": "disabled",
            "note": "Only the selected categories are affected; when old chat is selected, linked pending Telegram/Mail.ru reply events are closed and duplicate local reply_text is cleared (an already-started network send may complete). Memory, knowledge and backup files are not automatically removed.",
        }

    @app.post("/v1/retention/apply")
    def apply_retention(body: RetentionApplyRequest) -> dict[str, Any]:
        plan = retention_previews.take(body.preview_id)
        if plan is None:
            raise HTTPException(status_code=410, detail="Retention preview expired or was already used; create a new preview.")
        try:
            result = orchestrator.scheduler.run_interactive(lambda: store.apply_retention(plan))
        except Exception as exc:
            raise HTTPException(status_code=409, detail="Retention cleanup failed and the database transaction was rolled back.") from exc
        return {"status": "applied", **result}

    @app.post("/v1/backups/rollback")
    def rollback_backup(body: BackupRollbackRequest) -> dict[str, Any]:
        try:
            recovery_id = orchestrator.scheduler.run_interactive(
                lambda: store.rollback_to_backup(body.backup_id)
            )
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail="Backup snapshot was not found.") from exc
        except Exception as exc:
            raise HTTPException(status_code=409, detail="Backup could not be restored; a recovery snapshot was kept if possible.") from exc
        return {
            "status": "rolled_back",
            "restored_backup_id": body.backup_id,
            "recovery_backup_id": recovery_id,
            "warning": "The active database was replaced with the selected snapshot; changes made after that snapshot are no longer active.",
        }

    @app.get("/v1/memory")
    def list_memory(status: str | None = None, limit: int = Query(default=50, ge=1, le=200)) -> list[dict[str, Any]]:
        allowed = {"candidate", "confirmed", "stale", "revoked"}
        if status is not None and status not in allowed:
            raise HTTPException(status_code=422, detail="Unsupported memory status.")
        return store.list_memory(status, limit)

    @app.post("/v1/memory", status_code=201)
    def add_memory(body: MemoryCreate) -> dict[str, Any]:
        item = store.add_memory(**body.model_dump())
        store.add_journal_entry("memory_created", "Добавлена запись очищенной памяти.")
        return item

    @app.put("/v1/memory/{entry_id}")
    def update_memory(entry_id: str, body: MemoryUpdate) -> dict[str, Any]:
        item = store.update_memory(entry_id, body.model_dump(exclude_unset=True, exclude_none=True))
        if item is None:
            raise HTTPException(status_code=404, detail="Memory entry not found.")
        store.add_journal_entry("memory_updated", "Обновлена запись очищенной памяти.")
        return item

    @app.delete("/v1/memory/{entry_id}", status_code=204)
    def delete_memory(entry_id: str) -> Response:
        if not store.delete_memory(entry_id):
            raise HTTPException(status_code=404, detail="Memory entry not found.")
        store.add_journal_entry("memory_deleted", "Удалена запись памяти.")
        return Response(status_code=204)

    skill_store = SkillStore()

    @app.get("/v1/commands")
    def list_commands(channel: str = Query(default=CHANNEL_CHAT)) -> list[dict[str, Any]]:
        # The dashboard is the owner's loopback interface, so it sees every command of the channel.
        if channel not in KNOWN_CHANNELS:
            raise HTTPException(status_code=422, detail="Unknown channel.")
        return command_router.describe(channel, is_owner=True)

    @app.get("/v1/skills")
    def list_skills() -> list[dict[str, str]]:
        return skill_store.list()

    @app.get("/v1/skills/{name}")
    def get_skill(name: str) -> dict[str, str]:
        try:
            skill = skill_store.get(name)
        except SkillError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        if skill is None:
            raise HTTPException(status_code=404, detail="Skill not found.")
        return skill.full()

    @app.put("/v1/skills/{name}")
    def save_skill(name: str, body: SkillWrite) -> dict[str, str]:
        try:
            existed = skill_store.get(name) is not None
            skill = skill_store.save(name, body.description, body.body)
        except SkillError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        store.add_journal_entry("skill_updated" if existed else "skill_created", f"Скилл «{name}» сохранён владельцем.")
        return skill.full()

    @app.delete("/v1/skills/{name}", status_code=204)
    def delete_skill(name: str) -> Response:
        try:
            removed = skill_store.delete(name)
        except SkillError as error:
            raise HTTPException(status_code=422, detail=str(error)) from None
        if not removed:
            raise HTTPException(status_code=404, detail="Skill not found.")
        store.add_journal_entry("skill_deleted", f"Скилл «{name}» удалён владельцем.")
        return Response(status_code=204)

    @app.get("/v1/knowledge")
    def list_knowledge(status: str | None = None, limit: int = Query(default=50, ge=1, le=200)) -> list[dict[str, Any]]:
        allowed = {"candidate", "verified", "stale", "revoked"}
        if status is not None and status not in allowed:
            raise HTTPException(status_code=422, detail="Unsupported knowledge status.")
        return store.list_knowledge(status, limit)

    @app.get("/v1/knowledge/search")
    def search_knowledge(query: str = Query(min_length=1, max_length=200), limit: int = Query(default=20, ge=1, le=100)) -> list[dict[str, Any]]:
        return store.search_knowledge(query, limit)

    @app.post("/v1/knowledge", status_code=201)
    def add_knowledge(body: KnowledgeCreate) -> dict[str, Any]:
        try:
            entry = store.add_knowledge(**body.model_dump())
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        store.add_journal_entry("knowledge_created", "Добавлена запись в локальную базу знаний.")
        return entry

    @app.put("/v1/knowledge/{entry_id}")
    def update_knowledge(entry_id: int, body: KnowledgeUpdate) -> dict[str, Any]:
        try:
            entry = store.update_knowledge(
                entry_id,
                body.model_dump(exclude_unset=True, exclude_none=True),
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if entry is None:
            raise HTTPException(status_code=404, detail="Knowledge entry not found.")
        store.add_journal_entry("knowledge_updated", "Обновлена запись локальной базы знаний.")
        return entry

    @app.delete("/v1/knowledge/{entry_id}", status_code=204)
    def delete_knowledge(entry_id: int) -> Response:
        if not store.delete_knowledge(entry_id):
            raise HTTPException(status_code=404, detail="Knowledge entry not found.")
        store.add_journal_entry("knowledge_deleted", "Удалена запись базы знаний.")
        return Response(status_code=204)

    @app.get("/v1/journal")
    def list_journal(limit: int = Query(default=50, ge=1, le=200)) -> list[dict[str, Any]]:
        return store.list_journal(limit)

    @app.post("/v1/journal", status_code=201)
    def add_journal(body: JournalCreate) -> dict[str, Any]:
        return store.add_journal_entry(body.event_type, body.summary, body.source_ref)

    @app.get("/v1/tasks")
    def list_tasks(status: str | None = None, limit: int = Query(default=50, ge=1, le=200)) -> list[dict[str, Any]]:
        allowed = {"queued", "running", "paused", "completed", "failed", "cancelled"}
        if status is not None and status not in allowed:
            raise HTTPException(status_code=422, detail="Unsupported task status.")
        return store.list_tasks(status, limit)

    @app.post("/v1/tasks", status_code=201)
    def create_task(body: TaskCreate) -> dict[str, Any]:
        task = store.create_task(body.task_type, body.title, body.priority)
        store.add_journal_entry("task_queued", "В локальную очередь добавлена задача.")
        return task

    @app.post("/v1/tasks/{task_id}/{action}")
    def task_action(task_id: str, action: Literal["pause", "resume", "cancel"]) -> dict[str, Any]:
        try:
            task = store.set_task_status(task_id, action)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if task is None:
            raise HTTPException(status_code=409, detail="Task does not exist or cannot make that transition.")
        store.add_journal_entry("task_state_changed", "Изменено состояние локальной задачи.")
        return task

    return app


# The running application enables skills in chat; tests create apps without automatic skill choice.
app = create_app(skill_store=SkillStore())
