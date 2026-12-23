import asyncio
import json
import os
import pty
import signal
import uuid
import fcntl
import termios
import struct
from typing import Optional
import re
from contextlib import asynccontextmanager
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
import logging
from logging.config import dictConfig
import shlex
import subprocess
import threading

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request, File, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.base import BaseHTTPMiddleware

from src.ai.providers.deepseek import DeepSeekProvider
from src.ai.providers.gemini import GeminiProvider
from src.database import (get_chat_provider, get_chat_usage, backfill_usage,
                            chat_context_chars, record_context,
                            add_handoff, handoff_parent, handoff_chain,
                            reply_count, recent_reply_chars)
from src.text.pricing import usage_for as _usage_for
from src.parser.commands import extract_commands, _make_entry
from src.skills import get_handler as _get_skill_handler
from src.skills import queue_runner as _queue_runner
from src.skills import kaggle as _kaggle
from src.skills import research as _research
from src.security import CommandGuard
from src.security.syntax import check_bash_syntax
from src.core.config import config
from src.text.optimize import optimize_output as _optimize_output
from src.text.output_limit import cap_fields as _cap_fields
from src.text import context_budget as _budget
from src.database import upsert_chat, add_message, get_chat_list, get_chat, get_chat_by_url, update_chat, delete_chat, update_chat_name, chat_exists

# =============================================================================
# Logging Configuration
# =============================================================================
LOG_CONFIG = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "default": {
            "format": "%(asctime)s - %(name)s - %(levelname)s - %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
        "detailed": {
            "format": "%(asctime)s - %(name)s - %(levelname)s - %(pathname)s:%(lineno)d - %(message)s",
            "datefmt": "%Y-%m-%d %H:%M:%S",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "level": "INFO",
            "formatter": "default",
            "stream": "ext://sys.stdout",
        },
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "level": "DEBUG",
            "formatter": "detailed",
            "filename": "logs/app.log",
            "maxBytes": 10_485_760,
            "backupCount": 5,
        },
    },
    "root": {
        "level": "DEBUG",
        "handlers": ["console", "file"],
    },
    "loggers": {
        "uvicorn": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "uvicorn.error": {"level": "INFO", "handlers": ["console"], "propagate": False},
        "uvicorn.access": {"level": "INFO", "handlers": ["console"], "propagate": False},
    },
}

Path("logs").mkdir(exist_ok=True)

dictConfig(LOG_CONFIG)
logger = logging.getLogger(__name__)

# =============================================================================
# Application Setup
# =============================================================================

_provider_executor = ThreadPoolExecutor(max_workers=1)

provider = None                      # the ACTIVE provider instance
_active_provider_name: str = "deepseek"
_provider_switch_lock = __import__("threading").Lock()
guard = CommandGuard()

# Chat id of the conversation the user is currently on. Set by /api/chat.
# Used by _on_dom_event to attribute DeepSeek title changes to the correct
# database row without a URL lookup.
_current_chat_id = None
_last_synced_title = {}

# Debounce state for title sync. DeepSeek's SPA churns the tab title during
# generation, so we only commit a title after it has been stable for
# DEBOUNCE_SECONDS. This prevents rapid oscillation writes.
_pending_titles = {}          # chat_id -> latest observed title
_pending_timers = {}          # chat_id -> threading.Timer
_pending_lock = threading.Lock()
DEBOUNCE_SECONDS = 2.5

# Titles DeepSeek shows transiently during page load. Never sync these;
# the real title always arrives later.
_PLACEHOLDER_TITLES = {
    "New chat",
    "DeepSeek",
    "DSeek",
    "DSeek - Into the Unknown",
    "Untitled",
}

BASE_DIR = Path(__file__).parent
LAST_URL_FILE = Path("data/last_url.json")
TEMPLATES_DIR = BASE_DIR / "templates"
STATIC_DIR = BASE_DIR / "static"

SUPPORTED_EXTENSIONS_PATH = STATIC_DIR / "supported-extensions.json"
try:
    _raw = json.loads(SUPPORTED_EXTENSIONS_PATH.read_text(encoding="utf-8"))
    SUPPORTED_EXTENSIONS = frozenset(str(e).lower().lstrip(".") for e in _raw)
    logger.info("Loaded %d supported file extensions", len(SUPPORTED_EXTENSIONS))
except Exception:
    logger.warning("Could not load %s; uploads will not be extension-validated",
                   SUPPORTED_EXTENSIONS_PATH)
    SUPPORTED_EXTENSIONS = frozenset()
INDEX_HTML = (TEMPLATES_DIR / "index.html").read_text(encoding="utf-8")

SYSTEM_PROMPT_PATH = Path("src/prompts/system.txt")
try:
    SYSTEM_PROMPT = SYSTEM_PROMPT_PATH.read_text(encoding="utf-8").strip()
    logger.info("System prompt loaded successfully")
except FileNotFoundError:
    SYSTEM_PROMPT = ""
    logger.warning("System prompt file not found at %s", SYSTEM_PROMPT_PATH)

MAX_WEBSOCKET_OUTPUT_BYTES = config.get("websocket", "max_output_bytes", default=150_000)
TERMINAL_COMMAND_TEMPLATE = config.get("terminal", "command", default=["konsole", "-e", "bash", "-c", "{command}; exec bash"])
FALLBACK_TERMINALS = config.get("terminal", "fallback_terminals", default=["gnome-terminal", "xterm"])
OUTPUT_FILE_THRESHOLD = 20 * 1024  # 20 KB: above this, a user prompt is attached
FILE_ATTACH_THRESHOLD = 3 * 1024   # 3 KB: above this, attach as a file (avoids page lag)

# Automatic handoff (see src/text/context_budget.py).
HANDOFF_ENABLED = config.get("handoff", "enabled", default=True)
HANDOFF_FORCE = config.get("handoff", "force_at_limit", default=True)
HANDOFF_LEVELS = {
    "notice": config.get("handoff", "notice_chars", default=_budget.NOTICE),
    "urge": config.get("handoff", "urge_chars", default=_budget.URGE),
    "limit": config.get("handoff", "limit_chars", default=_budget.LIMIT),
}
HANDOFF_DIR = Path("data/handoffs")
_TEXT_SUFFIXES = {".txt", ".md", ".log", ".py", ".js", ".ts", ".tsx", ".jsx",
                  ".json", ".html", ".css", ".sh", ".yml", ".yaml", ".toml",
                  ".csv", ".cpp", ".c", ".h", ".rs", ".go", ".java", ".sql"}

# ── Output cache ──
_output_cache = {}  # key: output_id, value: stdout string

# ── Temporary directory for large outputs ──
TMP_DIR = Path("data/tmp")
TMP_DIR.mkdir(parents=True, exist_ok=True)

# =============================================================================
# Lifespan & Middleware
# =============================================================================

def _flush_pending_title(chat_id):
    """Commit the pending title for a chat after the debounce window."""
    with _pending_lock:
        title = _pending_titles.pop(chat_id, None)
        _pending_timers.pop(chat_id, None)
    if not title:
        return
    try:
        chat = get_chat(chat_id)
        if not chat:
            return
        if chat.get("is_custom_name"):
            return
        if chat.get("name") == title:
            _last_synced_title[chat_id] = title
            return
        upsert_chat(chat_id, name=title)
        _last_synced_title[chat_id] = title
        logger.info("Synced chat title from tab (settled): %s -> %s", chat_id[:8], title)
    except Exception:
        logger.exception("Failed to flush pending title")


def _on_dom_event(event):
    """Handle a DOM mutation observed by the Playwright observer.

    Currently only reacts to DeepSeek chat-title changes: sync the new
    title to the database unless the user set a custom name for that chat.
    Runs on the Playwright thread; must be fast and non-blocking.
    """
    # Read the browser tab title. DeepSeek sets it to "<chat name> - DSeek",
    # which is the most reliable source of the current chat name. The suffix
    # is configurable via deepseek_selectors.json ("title_suffix").
    raw = (event.get("title") or "").strip()
    suffix = (provider.selectors.get("title_suffix") if provider else None) or " - DSeek"
    if raw.endswith(suffix):
        title = raw[:-len(suffix)].strip()
    else:
        title = raw

    # Ignore placeholder / brand-only titles.
    if not title or title in _PLACEHOLDER_TITLES or len(title) > 200:
        return

    # Attribute the title to the chat whose URL matches the current page.
    # Fall back to the last chat we messaged on if the URL has no match yet
    # (e.g. the row has not been written to the DB).
    path = event.get("path") or ""
    # DeepSeek chat URLs end in /a/chat/s/<uuid>; match on the uuid.
    uuid_part = ""
    if "/a/chat/s/" in path:
        uuid_part = path.rsplit("/a/chat/s/", 1)[-1].split("/")[0].split("?")[0]
    matched = get_chat_by_url(uuid_part) if uuid_part else None
    chat_id = matched["id"] if matched else _current_chat_id
    if not chat_id:
        return
    if _last_synced_title.get(chat_id) == title:
        return

    # Schedule the write after a stability window. If another title arrives
    # before the timer fires, this one is replaced.
    with _pending_lock:
        _pending_titles[chat_id] = title
        old = _pending_timers.pop(chat_id, None)
        if old:
            old.cancel()
        t = threading.Timer(DEBOUNCE_SECONDS, _flush_pending_title, args=(chat_id,))
        t.daemon = True
        _pending_timers[chat_id] = t
        t.start()


def _save_last_url():
    """Persist the browser's current URL so a restart can return to it."""
    try:
        if provider and getattr(provider, "page", None):
            url = provider.page.url
            if url and url != "about:blank":
                LAST_URL_FILE.parent.mkdir(parents=True, exist_ok=True)
                LAST_URL_FILE.write_text(json.dumps({"url": url}))
    except Exception as e:
        logger.debug("save last url failed: %s", e)


def _restore_last_url():
    """Record the current chat id from the URL the browser is already on.

    Navigation to the last URL now happens inside provider.connect(), so
    startup goes straight there (no base_url -> last-chat double load).
    This only syncs in-memory state.
    """
    try:
        if not provider or not getattr(provider, "page", None):
            return
        url = provider.page.url or ""
        frag = url.rsplit("/", 1)[-1].split("?")[0]
        global _current_chat_id
        matched = get_chat_by_url(frag) if frag and frag != "about:blank" else None
        if matched:
            _current_chat_id = matched["id"]
            logger.info("Restored chat id: %s", _current_chat_id)
    except Exception as e:
        logger.debug("restore last url failed (ignored): %s", e)


@asynccontextmanager
def _stt_port_listening(port: int) -> bool:
    """True only if the STT app actually answers HTTP.

    A bare TCP connect is not enough: a uvicorn shutting down keeps its
    listening socket briefly, so connect_ex() succeeds against a dead
    process and the caller skips starting a real one. An HTTP GET to the
    root proves the ASGI app is serving (any status counts).
    """
    import socket
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        if sock.connect_ex(("127.0.0.1", port)) != 0:
            return False
    try:
        import urllib.request
        urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=1.0)
        return True
    except urllib.error.HTTPError:
        return True          # answered with an HTTP status -> app is up
    except Exception:
        return False          # connected but no HTTP -> not really up


def _maybe_start_stt():
    """Start the STT service (:6012) if it is not already serving."""
    _start_stt_process(force=False)


PROVIDER_CLASSES = {"deepseek": DeepSeekProvider, "gemini": GeminiProvider}


def _new_provider(name: str):
    return PROVIDER_CLASSES.get(name, DeepSeekProvider)()


async def ensure_provider(name: str):
    """Make ``name`` the active provider, swapping if necessary.

    ONE browser profile means only one provider's browser can be live at
    a time: switching closes the old provider (its own BrowserManager
    releases the profile lock) and connects the new one. A switch only
    happens when a chat locked to the other provider is opened -- a
    conversation's provider never changes mid-chat.
    """
    global provider, _active_provider_name
    name = (name or "deepseek").lower()
    if name not in PROVIDER_CLASSES:
        name = "deepseek"
    if provider is not None and _active_provider_name == name:
        return provider

    def _swap():
        global provider, _active_provider_name
        with _provider_switch_lock:
            if provider is not None and _active_provider_name == name:
                return provider
            if provider is not None:
                logger.info("Provider switch: closing %s", _active_provider_name)
                try:
                    provider.close()
                except Exception:
                    logger.exception("Error closing provider %s", _active_provider_name)
            logger.info("Provider switch: connecting %s", name)
            new_p = _new_provider(name)
            new_p.connect()
            provider = new_p
            _active_provider_name = name
            # The title-sync observer lives on the provider; a swap must
            # re-subscribe the shared callback or title sync goes dark.
            try:
                if getattr(new_p, "observer", None):
                    new_p.observer.subscribe(_on_dom_event)
                    logger.info("Re-subscribed DOM observer after provider swap")
            except Exception:
                logger.exception("Observer re-subscribe after swap failed (non-fatal)")
            logger.info("Provider switch complete: %s", name)
            return provider

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_provider_executor, _swap)


async def lifespan(app: FastAPI):
    global provider
    logger.info("Starting application lifespan")
    loop = asyncio.get_running_loop()
    global _event_loop
    _event_loop = loop
    _queue_runner.set_on_complete(_on_queue_job_done)
    # Best-effort: bring up the local STT service so the mic works.
    try:
        _maybe_start_stt()
    except Exception:
        logger.exception("STT auto-start failed (non-fatal)")
    # Backfill token/cost usage for historical messages once per boot
    # (idempotent: only fills rows where cost_usd IS NULL).
    try:
        _n = await loop.run_in_executor(None, backfill_usage)
        if _n:
            logger.info("Backfilled usage for %d historical message(s)", _n)
    except Exception:
        logger.exception("Usage backfill failed (non-fatal)")

    _boot_name = (config.get("ai", "provider", default="deepseek") or "deepseek").lower()
    provider = _new_provider(_boot_name)
    # A failed DeepSeek connect must NOT kill the server. The browser is a
    # flaky dependency (ERR_NETWORK_CHANGED, a login wall, a slow DNS).
    # Before this, one transient failure raised out of lifespan, uvicorn
    # logged "Application startup failed. Exiting.", and the whole app --
    # including the local research engine and the command path -- went
    # down with it (2026-10-16). Now: retry the connect a few times, and
    # if it still fails, start in a degraded state so the UI and the
    # local skills stay reachable and the provider can reconnect later.
    _connected = False
    for attempt in range(1, 4):
        try:
            await loop.run_in_executor(_provider_executor, provider.connect)
            _connected = True
            break
        except Exception as e:
            logger.warning("%s connect attempt %d/3 failed: %s", _boot_name, attempt, e)
            if attempt < 3:
                await asyncio.sleep(2 * attempt)

    if _connected:
        _display = {"deepseek": "DeepSeek", "gemini": "Gemini"}.get(_boot_name, _boot_name)
        logger.info("%s provider connected", _display)
        try:
            await loop.run_in_executor(_provider_executor, _restore_last_url)
            _load_pending_restart_report()
            if provider.observer:
                provider.observer.subscribe(_on_dom_event)
                logger.info("Subscribed to DOM observer for title sync")
        except Exception:
            logger.exception("Post-connect setup failed (non-fatal)")
    else:
        logger.error("%s provider NOT connected after 3 attempts -- "
                     "starting in degraded state; UI + local skills stay up.", _boot_name)

    _host = os.environ.get("AUTONECT_HOST", "127.0.0.1")
    _port = os.environ.get("AUTONECT_PORT", "8000")
    _url = f"http://{_host}:{_port}"
    print("\n" + "=" * 60)
    if _connected:
        print("✅ AnyNect is ready!")
    else:
        print("⚠️  AnyNect started WITHOUT DeepSeek (degraded)")
    print(f"🌐 Open the UI at: \033]8;;{_url}\033\\{_url}\033]8;;\033\\")
    print("📝 Press Ctrl+C to stop the server")
    print("=" * 60 + "\n")
    yield
    logger.info("Shutting down application lifespan")
    await loop.run_in_executor(_provider_executor, _save_last_url)
    await loop.run_in_executor(_provider_executor, provider.close)
    _provider_executor.shutdown(wait=False)
    logger.info("Cleanup completed")


class LoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        logger.info("Request: %s %s", request.method, request.url.path)
        try:
            response = await call_next(request)
            logger.info("Response: %s %s - Status %d", request.method, request.url.path, response.status_code)
            return response
        except Exception as e:
            logger.exception("Unhandled exception during request: %s %s", request.method, request.url.path)
            raise


app = FastAPI(title="AutoNect Chat", lifespan=lifespan)
app.add_middleware(LoggingMiddleware)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# =============================================================================
# Pydantic Models
# =============================================================================

class ChatRequest(BaseModel):
    prompt: str
    session_id: Optional[str] = None
    load_context: bool = False
    provider: Optional[str] = None


class ChatResponse(BaseModel):
    thinking: str
    answer: str
    commands: list[dict] = []
    session_id: str
    usage: dict | None = None
    chat_usage: dict | None = None


class HandoffRequest(BaseModel):
    chat_id: str
    payload: str
    force: bool = False


class AIFeedbackRequest(BaseModel):
    commands: list[dict] = []
    files: list[str] = []
    command: str | None = None
    stdout: str | None = None
    stderr: str | None = None
    exit_code: int | None = None
    chat_id: str | None = None
    output_id: str | None = None


class AIFeedbackResponse(BaseModel):
    thinking: str
    answer: str
    commands: list[dict] = []
    usage: dict | None = None
    chat_usage: dict | None = None


class OpenTerminalRequest(BaseModel):
    command: str


class NavigateRequest(BaseModel):
    url: str


# =============================================================================
# Helper Functions
# =============================================================================

def _context_line(chat_id) -> str:
    """The [CONTEXT] line for the next message of this chat, or ''."""
    if not HANDOFF_ENABLED or not chat_id:
        return ""
    chars = chat_context_chars(chat_id)
    recent = recent_reply_chars(chat_id)
    ignored = bool(HANDOFF_FORCE and recent
                   and chars - recent >= HANDOFF_LEVELS["limit"])
    return _budget.context_line(chars, ignored, **HANDOFF_LEVELS)


def _with_line(message: str, chat_id) -> str:
    line = _context_line(chat_id)
    return f"{message}\n\n{line}" if line else message


def _record_files(chat_id, paths) -> None:
    """Count attached text files: the model keeps reading them."""
    for raw in paths:
        path = Path(raw)
        try:
            if path.suffix.lower() in _TEXT_SUFFIXES:
                record_context(chat_id, "attached_file",
                               path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass


def _write_temp(prefix: str, text: str) -> Path:
    path = TMP_DIR / f"{prefix}_{uuid.uuid4().hex[:8]}.txt"
    path.write_text(text, encoding="utf-8", errors="replace")
    return path


def _upload(paths) -> None:
    selector = provider.selectors.get("file_input", "input[type='file']")
    provider.page.wait_for_selector(selector, state="attached", timeout=10000)
    provider.page.set_input_files(selector, [str(p) for p in paths])


def _send_with_block(message: str, block: str, files=()) -> None:
    """Send ``message`` plus an optional large text block.

    A block over FILE_ATTACH_THRESHOLD goes as a file, so the page does
    not lag. ``files`` are uploaded in the same request.
    """
    uploads = list(files)
    temp = None
    try:
        if block and len(block) > FILE_ATTACH_THRESHOLD:
            temp = _write_temp("block", block)
            uploads.append(temp)
            message += "\n\nThe rest of this message is attached as a file. Read it."
        elif block:
            message += "\n\n" + block
        if uploads:
            try:
                _upload(uploads)
            except Exception:
                if temp is None:
                    raise
                logger.exception("Block attach failed; sending inline")
                message += "\n\n" + block
        provider.send_prompt(message)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def build_wrapped_command_output(command: str, exit_code: int, stdout: str, stderr: str) -> str:
    return (
        f"[SYSTEM_COMMAND_OUTPUT]\n"
        f"Command: {command}\n"
        f"Exit code: {exit_code}\n"
        f"stdout:\n{stdout}\n"
        f"stderr:\n{stderr}\n"
        f"[/SYSTEM_COMMAND_OUTPUT]"
    )


def build_wrapped_commands_output(commands: list[dict]) -> str:
    parts = []
    for cmd in commands:
        parts.append(
            f"[SYSTEM_COMMAND_OUTPUT]\n"
            f"Command: {cmd.get('command', '')}\n"
            f"Exit code: {cmd.get('exit_code', -1)}\n"
            f"stdout:\n{cmd.get('stdout', '')}\n"
            f"stderr:\n{cmd.get('stderr', '')}\n"
            f"[/SYSTEM_COMMAND_OUTPUT]"
        )
    return "\n\n".join(parts)


def _annotate_commands_with_safety(commands: list[dict], session_id: str = "default") -> list[dict]:
    annotated = []
    for cmd in commands:
        # Syntax gate first. A shell command that does not parse can
        # never run, whatever the guard would say about its danger. Only
        # the "command" skill is handed to bash as a script; attach and
        # kaggle carry payloads, not shell lines.
        if cmd.get("skill", "command") != "command":
            # Non-shell skills (attach, kaggle) carry DATA, not shell
            # lines.  The syntax gate and the shell command guard must
            # not judge them -- a kaggle payload is an argument list,
            # not a shell command, and running it through bash -n / the
            # guard produced spurious warn/invalid verdicts (2026-10-06).
            cmd["safety"] = "allow"
            cmd["safety_reason"] = ""
            annotated.append(cmd)
            continue
        syntax_err = check_bash_syntax(cmd["code"])
        if syntax_err:
            cmd["safety"] = "invalid"
            cmd["safety_reason"] = syntax_err
            annotated.append(cmd)
            continue
        decision, info = guard.evaluate(cmd["code"], session_id)
        if decision == "ask":
            safety = "warn"
        else:
            safety = decision
        cmd["safety"] = safety
        cmd["safety_reason"] = info.get("reason", "") if safety != "allow" else ""
        annotated.append(cmd)
    return annotated


def _queued_skill_command(skill: str, code: str):
    """Map a queued non-command skill to something queue_runner can run.

    Returns:
      - list[str]: run as argv, NO shell. Used for kaggle, whose
        contract is "args, not shell" (see the docstring in
        skills/kaggle.py). Doing this as a shell line broke that
        promise -- a payload like "list; rm -rf ~" chained -- and also
        died when the kaggle binary's path had a space (the App Tests
        copy). argv fixes both.
      - str: a shell line, for skills that genuinely need one.
      - None: no background form.
    """
    if skill == "kaggle":
        exe = _kaggle.kaggle_bin()
        if not exe:
            return None
        try:
            args = shlex.split(code)
        except ValueError as e:
            logger.warning("queued kaggle: bad args %r: %s", code, e)
            return None
        return [exe, *args]
    if skill == "research":
        exe = _research._research_bin()
        if not exe:
            return None
        try:
            args = _research._parse_payload(code)
        except Exception as e:
            logger.warning("queued research: bad payload %r: %s", code, e)
            return None
        if not args:
            return None
        return [exe, *args]
    return None


def _dispatch_skills(commands: list[dict], session_id: str) -> list[dict]:
    """Run non-command skills (attach, kaggle, ...) through their handlers.

    'command' is left untouched -- it runs through the PTY path in the
    frontend. Every other skill gets its payload handed to the handler
    and the result is stored under cmd['result']. Unknown skills drop.
    """
    out = []
    for cmd in commands:
        skill = cmd.get("skill", "command")
        if skill == "command":
            if cmd.get("queued"):
                # Background job: launch server-side, never the PTY.
                # Approval is deliberately skipped for v1 -- the
                # launch is still gated by the agent emitting the tag.
                try:
                    result = _queue_runner.launch(cmd["code"],
                                                  {"session_id": session_id})
                except Exception as e:
                    logger.exception("queue launch failed")
                    result = {"error": str(e)}
                entry = dict(cmd)
                entry["skill"] = "queue"
                entry["result"] = result
                out.append(entry)
                continue
            out.append(cmd); continue
        if cmd.get("queued"):
            # A queued non-command skill (queuekaggle, ...) runs in the
            # background too. For kaggle we wrap the CLI invocation as a
            # shell line so queue_runner (which spawns bash) can run it.
            target = _queued_skill_command(skill, cmd["code"])
            if target is None:
                logger.warning("queued skill %r has no runner -- dropping", skill)
                continue
            try:
                if isinstance(target, list):
                    # argv form -- no shell, so no injection, no
                    # path-splitting on spaces. See _queued_skill_command.
                    result = _queue_runner.launch(
                        "", {"session_id": session_id}, argv=target)
                else:
                    result = _queue_runner.launch(
                        target, {"session_id": session_id})
            except Exception as e:
                logger.exception("queued skill launch failed")
                result = {"error": str(e)}
            entry = dict(cmd)
            entry["skill"] = "queue"
            entry["result"] = result
            out.append(entry)
            continue
        if skill == "attach":
            # Resolution happens at FEEDBACK time (after commands ran),
            # so files a command creates exist by then. Store the raw
            # paths for the frontend to send back.
            cmd = dict(cmd)
            cmd["result"] = {"paths": [
                ln.strip() for ln in cmd["code"].splitlines()
                if ln.strip() and not ln.strip().startswith("#")
            ]}
            out.append(cmd)
            continue
        handler = _get_skill_handler(skill)
        if handler is None:
            logger.warning("Unknown skill %r -- dropping", skill); continue
        try:
            result = handler(cmd["code"], {"session_id": session_id})
        except Exception as e:
            logger.exception("Skill %r raised", skill)
            result = {"error": str(e)}
        cmd = dict(cmd); cmd["result"] = result
        out.append(cmd)
    return out


def _extract_response(response: dict, session_id: str = "default") -> tuple[str, str, list[dict]]:
    thinking = response.get("thinking", "")
    answer = response.get("answer", "")
    raw_commands = response.get("commands", [])

    # The browser extractor tags each captured code block with its
    # fence language. Resolve that language to a skill entry so
    # a research or attach fence works the same way a command fence
    # does. A block with no language (or an unrecognised one) defaults
    # to a shell command, matching the old behaviour.
    commands = []
    for c in raw_commands:
        lang = c.get("lang")
        entry = None
        if lang:
            entry = _make_entry(lang, c.get("code", ""), c.get("raw", ""))
        if entry is None:
            entry = {
                "skill": "command",
                "code": c.get("code", ""),
                "raw": c.get("raw", ""),
            }
        commands.append(entry)

    if not commands:
        commands = extract_commands(answer)

    # NOTE (2026-10-06): a former step dropped every answer command
    # whose code also appeared in the model thinking text.  That
    # silently deleted legitimate commands whenever the model
    # reasoned about the same command it then emitted (the common
    # case).  Duplicate suppression already happens inside
    # extract_commands, so the extra filter was redundant and harmful.
    commands = _annotate_commands_with_safety(commands, session_id)
    commands = _dispatch_skills(commands, session_id)
    return thinking, answer, commands

def clean_deepseek_markdown(text: str) -> str:
    if text.strip().startswith("```") and text.strip().endswith("```"):
        text = text.strip()[3:-3].strip()
    lines = text.splitlines()
    if lines and lines[0].strip().lower() in ["python", "javascript", "bash", "sh", "css", "html"]:
        lines = lines[1:]
    fence_count = sum(1 for line in lines if line.strip().startswith("```"))
    if fence_count % 2 == 1:
        lines.append("```")
    cleaned = "\n".join(lines)
    return cleaned


# =============================================================================
# HTTP Endpoints
# =============================================================================

@app.get("/", response_class=HTMLResponse)
async def index():
    logger.info("Serving index page")
    return HTMLResponse(
        content=INDEX_HTML,
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "Pragma": "no-cache",
            "Expires": "0",
        },
    )


# ── Root CA download (for the phone to trust the HTTPS cert) ──
# The :8000 instance serves HTTPS with an mkcert cert.  A phone must
# TRUST the mkcert root CA or the mic is blocked behind the cert
# warning.  Serving the CA CERTIFICATE (never the key) at a URL the
# phone can open makes that one step.  Path is configurable; 404 when
# absent so a non-HTTPS instance is unaffected.
_CA_CERT = os.environ.get(
    "AUTONECT_CA_CERT",
    os.path.expanduser("~/.local/share/mkcert/rootCA.pem"))

@app.get("/ca.crt")
async def root_ca():
    """Serve the mkcert root CA for phone trust.  Public cert only."""
    if not os.path.isfile(_CA_CERT):
        return JSONResponse(status_code=404,
                            content={"error": "no CA cert configured"})
    return FileResponse(
        _CA_CERT,
        media_type="application/x-x509-ca-cert",
        filename="autonect-rootCA.crt",
        headers={"Cache-Control": "no-store"})

@app.post("/api/chat", response_model=ChatResponse)
async def chat(request: ChatRequest):
    logger.info("Chat request received, session_id=%s", request.session_id)
    if not provider:
        logger.error("Provider not initialized")
        return JSONResponse(status_code=500, content={"error": "Provider not initialized"})

    loop = asyncio.get_running_loop()

    # Decide new-vs-existing from the database, not from in-memory state.
    # An in-memory flag resets on every server restart, which caused
    # existing chats to be renamed to the last prompt on the next message.
    is_new_chat = (request.session_id is None) or (not chat_exists(request.session_id))
    if request.session_id is None:
        request.session_id = str(uuid.uuid4())

    # Resolve the provider: an existing chat is LOCKED to the provider it
    # was created with; a new chat takes the request's pick (or deepseek).
    if is_new_chat:
        chat_provider = (request.provider or "deepseek").lower()
    else:
        chat_provider = get_chat_provider(request.session_id)
    try:
        await ensure_provider(chat_provider)
    except Exception as e:
        logger.exception("Provider swap to %s failed", chat_provider)
        return JSONResponse(status_code=503, content={
            "error": f"Could not switch to provider '{chat_provider}': {e}"})
    logger.info("Chat provider resolved: %s (new=%s)", chat_provider, is_new_chat)

    if is_new_chat:
        logger.info("New session created: %s", request.session_id)
        full_prompt = f"{SYSTEM_PROMPT}\n\n{request.prompt}" if SYSTEM_PROMPT else request.prompt
    else:
        full_prompt = request.prompt
        logger.debug("Existing session: %s", request.session_id)

    # Append any finished background-job blocks to the outbound prompt.
    # Appended, not prepended -- the block rides the tail of whatever
    # message is next (user, feedback, or skill output).
    injected = _queue_runner.drain_injections()
    if injected:
        logger.info("Injected %d bytes of background-job output", len(injected))
    context_line = "" if is_new_chat else _context_line(request.session_id)
    if context_line:
        full_prompt = f"{full_prompt}\n\n{context_line}"
    loaded_files = []

    def send_and_get():
        # Load Context: attach the read-order files DIRECTLY to DeepSeek
        # and send a short instruction, instead of making the model run
        # the read-order fetch loop. 2026-10-07.
        if request.load_context:
            paths = _resolve_context_files()
            logger.info("Load Context: attaching %d file(s)", len(paths))
            if paths:
                selector = provider.selectors.get("file_input", "input[type='file']")
                provider.page.wait_for_selector(selector, state="attached", timeout=10000)
                provider.page.set_input_files(selector, paths)
                loaded_files.extend(paths)
            instruction = (
                "The session-start context files are attached. Read them, then "
                "follow the session-start protocol in FOR_AI.md: run the "
                "session-start protocol (prayer-now + date), read the newest row "
                "of personal/quran_progress.md, and open with the daily check-in. "
                "Do not re-fetch these files; they are attached."
            )
            # New chats get the system prompt prepended, as in the normal
            # path. Keep that behaviour so load_context does not silently
            # drop the system prompt on a fresh session.
            if is_new_chat and SYSTEM_PROMPT:
                instruction = SYSTEM_PROMPT + "\n\n" + instruction
            _send_with_block(instruction, injected)
            return provider.get_response()

        # If the assembled prompt exceeds the output-file threshold, attach
        # it as a file (mirroring the large-command-output path) instead of
        # filling the textarea, so nothing is truncated.
        outbound = f"{full_prompt}\n\n{injected}" if injected else full_prompt
        if injected and len(outbound) <= OUTPUT_FILE_THRESHOLD:
            _send_with_block(full_prompt, injected)
        elif len(outbound) > OUTPUT_FILE_THRESHOLD:
            temp_file = TMP_DIR / f"prompt_{uuid.uuid4().hex[:8]}.txt"
            try:
                with open(temp_file, "w", encoding="utf-8") as f:
                    f.write(outbound)
                logger.info(
                    "Large prompt saved to %s (%s bytes)",
                    temp_file, temp_file.stat().st_size,
                )
                selector = provider.selectors.get("file_input", "input[type='file']")
                provider.page.wait_for_selector(selector, state="attached", timeout=10000)
                provider.page.set_input_files(selector, str(temp_file))
                logger.info("Large prompt attached to DeepSeek: %s", temp_file.name)
                provider.send_prompt(
                    "[USER_PROMPT]\n"
                    "The user's full message is attached as a file. "
                    "Read it and respond to it.\n"
                    "[/USER_PROMPT]"
                )
            except Exception as e:
                logger.error("Large-prompt file attach failed; sending inline: %s", e)
                provider.send_prompt(outbound)
            finally:
                try:
                    if temp_file.exists():
                        temp_file.unlink()
                except Exception:
                    pass
        else:
            provider.send_prompt(outbound)
        return provider.get_response()

    try:
        response = await loop.run_in_executor(_provider_executor, send_and_get)
        thinking, answer, commands = _extract_response(response, request.session_id)

        global _current_chat_id
        _current_chat_id = request.session_id

        def _grab_url():
            try:
                if provider and getattr(provider, "page", None):
                    return provider.page.url
            except Exception:
                pass
            return None

        deepseek_url = await loop.run_in_executor(_provider_executor, _grab_url)
        await loop.run_in_executor(_provider_executor, _save_last_url)
        chat_name = request.prompt[:50] if is_new_chat else None
        upsert_chat(request.session_id, deepseek_url, chat_name,
                    provider=chat_provider if is_new_chat else None)
        # After upsert: the rows reference the chat.
        if is_new_chat:
            record_context(request.session_id, "system_prompt", SYSTEM_PROMPT)
        if injected:
            record_context(request.session_id, "queue_injection", injected)
        _record_files(request.session_id, loaded_files)

        _prior = chat_context_chars(request.session_id)
        usage = _usage_for(request.prompt, answer, thinking or "", chat_provider,
                           prior_chars=_prior)
        add_message(request.session_id, "user", request.prompt)
        add_message(request.session_id, "assistant", answer, thinking, commands, usage=usage)
        chat_usage = get_chat_usage(request.session_id)

        logger.info("Chat completed for session %s, commands=%d, tokens=%d/%d",
                    request.session_id, len(commands),
                    usage["tokens_input"], usage["tokens_output"])
        return ChatResponse(
            thinking=thinking,
            answer=answer,
            commands=commands,
            session_id=request.session_id,
            usage=usage,
            chat_usage=chat_usage,
        )
    except Exception as e:
        logger.exception("Error during chat processing for session %s", request.session_id)
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/api/ai-feedback", response_model=AIFeedbackResponse)
async def ai_feedback(request: AIFeedbackRequest):
    logger.info("AI feedback request received")

    stdout = request.stdout or ""
    # HARDENING (2026-10-02): when a BATCH of commands is present, do
    # NOT populate stdout from the output_id cache. output_id names ONE
    # command's output, and setting stdout_content from it makes the
    # is_multi gate below False -- the server then sends only that one
    # command's output and silently drops the rest of the batch. A
    # stale (cached) client could still send both fields, so the
    # server refuses to trust the single-output hint.
    if not stdout and request.output_id and not request.commands:
        cached = _output_cache.pop(request.output_id, None)
        if cached:
            stdout = cached
            logger.info("Retrieved stdout from cache using output_id %s (length: %s)", request.output_id, len(stdout))

    stdout_len = len(stdout) if stdout else 0
    logger.info("stdout length: %s bytes (threshold: %s)", stdout_len, OUTPUT_FILE_THRESHOLD)

    if not provider:
        logger.error("Provider not initialized")
        return JSONResponse(status_code=500, content={"error": "Provider not initialized"})

    loop = asyncio.get_running_loop()

    def send_wrapped_and_get():
        # A finished background job rides this feedback turn too.
        queued_block = _queue_runner.drain_injections()
        if queued_block:
            logger.info("Feedback: injecting %d bytes of background-job output",
                        len(queued_block))
        # Resolve <attach> files at FEEDBACK time -- after the commands
        # ran, so files a command just created now exist. Re-validate
        # through the attach handler so the allowlist still applies.
        # Files ride the SAME prompt as the command output.
        attach_paths = []
        for raw in (request.files or []):
            try:
                res = _get_skill_handler("attach")(raw, {})
                attach_paths.extend(f["path"] for f in res.get("files", []))
            except Exception as e:
                logger.warning("attach resolve failed for %r: %s", raw, e)

        has_cmd_work = bool(stdout) or bool(request.commands) or bool(request.command)
        attached_note = (
            "[ATTACHED FILES]\n"
            "The files you requested are attached. "
            "Read them and continue with the task.\n"
            "[/ATTACHED FILES]"
        )

        # Attach-only turn: deliver the files, no command text.
        if not has_cmd_work:
            _record_files(request.chat_id, attach_paths)
            record_context(request.chat_id, "queue_injection", queued_block)
            _send_with_block(_with_line(attached_note, request.chat_id),
                             queued_block, attach_paths)
            return provider.get_response()

        def _opt_field(txt):
            # Losslessly strip ANSI and collapse runs before any cut.
            if not txt:
                return txt or ""
            try:
                return _optimize_output(txt)
            except Exception:
                return txt

        cmds = request.commands or []
        is_multi = bool(cmds) and not stdout
        if is_multi:
            fields = []
            for c in cmds:
                fields += [_opt_field(c.get("stdout", "")),
                           _opt_field(c.get("stderr", ""))]
            fields = _cap_fields(fields)
            cmds = [{**c, "stdout": fields[2 * i], "stderr": fields[2 * i + 1]}
                    for i, c in enumerate(cmds)]
            wrapped = build_wrapped_commands_output(cmds)
            command_display = " ; ".join(c.get("command", "") for c in cmds)
        else:
            out, err = _cap_fields([_opt_field(stdout), _opt_field(request.stderr)])
            wrapped = build_wrapped_command_output(
                request.command, request.exit_code, out, err)
            command_display = request.command or ""

        record_context(request.chat_id, "command_output", wrapped)
        record_context(request.chat_id, "queue_injection", queued_block)
        _record_files(request.chat_id, attach_paths)

        uploads = list(attach_paths)
        temp_file = None
        message = wrapped
        note = "\n\n" + attached_note if attach_paths else ""
        try:
            if len(wrapped) > FILE_ATTACH_THRESHOLD:
                temp_file = _write_temp("output", wrapped)
                uploads.append(temp_file)
                header = command_display or "unknown"
                if len(header) > 300:
                    header = header[:300] + "..."
                message = (f"[SYSTEM_COMMAND_OUTPUT]\nCommand: {header}\n"
                           "The output is attached as a file.\n"
                           "[/SYSTEM_COMMAND_OUTPUT]")
            message = _with_line(message + note, request.chat_id)
            try:
                _send_with_block(message, queued_block, uploads)
            except Exception as e:
                if temp_file is None:
                    raise
                logger.error("Failed to upload output file: %s", e)
                short = wrapped[:1000] + "...\n[Output truncated, upload failed]"
                _send_with_block(_with_line(short + note, request.chat_id),
                                 queued_block, attach_paths)
        finally:
            if temp_file is not None:
                temp_file.unlink(missing_ok=True)
        return provider.get_response()

    try:
        ai_response = await loop.run_in_executor(_provider_executor, send_wrapped_and_get)
        thinking, answer, commands = _extract_response(ai_response)

        _fb_provider = "deepseek"
        try:
            if request.chat_id:
                _fb_provider = get_chat_provider(request.chat_id)
        except Exception:
            pass
        _prior = chat_context_chars(request.chat_id) if request.chat_id else 0
        usage = _usage_for(request.command or "", answer, thinking or "", _fb_provider,
                           prior_chars=_prior)
        chat_usage = None
        if request.chat_id:
            add_message(request.chat_id, "assistant", answer, thinking, commands, usage=usage)
            chat_usage = get_chat_usage(request.chat_id)
            logger.info("Stored feedback response for chat %s (tokens %d/%d)",
                        request.chat_id, usage["tokens_input"], usage["tokens_output"])

        logger.info("AI feedback processed, commands=%d", len(commands))
        return AIFeedbackResponse(
            thinking=thinking,
            answer=answer,
            commands=commands,
            usage=usage,
            chat_usage=chat_usage,
        )
    except Exception as e:
        logger.exception("Error during AI feedback processing")
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/api/queue-flush")
async def queue_flush(request: Request):
    """Fire a turn whose ONLY payload is pending background-job output.

    The UI calls this when it goes idle and a queue* job has finished
    but no message is coming to carry the block. Server-side:
    if nothing is pending, no-op; otherwise drain, send a minimal
    prompt + the block, and return the reply so the UI renders it
    like any other assistant turn. On failure the block is requeued.
    """
    try:
        body = await request.json()
    except Exception:
        body = {}
    chat_id = (body or {}).get("chat_id") or _current_chat_id
    logger.info("queue-flush: chat_id=%s (body=%s, current=%s)",
                chat_id, (body or {}).get("chat_id"), _current_chat_id)

    if _queue_runner.pending_count() == 0:
        return {"flushed": False}
    if not provider:
        return JSONResponse(status_code=500, content={"error": "Provider not initialized"})

    block = _queue_runner.drain_injections()
    if not block:
        return {"flushed": False}

    loop = asyncio.get_running_loop()

    def send_and_get():
        _send_with_block(_with_line(
            "A background job you launched has finished. "
            "React to its output as you normally would.", chat_id), block)
        return provider.get_response()

    try:
        ai_response = await loop.run_in_executor(_provider_executor, send_and_get)
        thinking, answer, commands = _extract_response(ai_response)
        logger.info("Queue flush turn complete, commands=%d, answer_len=%d",
                    len(commands), len(answer or ""))
        chat_usage = None
        if chat_id:
            record_context(chat_id, "queue_injection", block)
            usage = _usage_for("", answer, thinking or "",
                               get_chat_provider(chat_id),
                               prior_chars=chat_context_chars(chat_id))
            add_message(chat_id, "assistant", answer, thinking, commands, usage=usage)
            chat_usage = get_chat_usage(chat_id)
            logger.info("Stored flush response for chat %s", chat_id)
        return {"flushed": True, "thinking": thinking, "answer": answer,
                "commands": commands, "chat_usage": chat_usage}
    except Exception as e:
        logger.exception("Queue flush failed; requeueing block")
        _queue_runner.requeue_injections(block)
        return JSONResponse(status_code=500, content={"error": str(e)})


@app.post("/api/handoff")
async def handoff(request: HandoffRequest):
    """Continue a chat in a new one, seeded with the AI's handoff notes."""
    def _refuse(reason: str, can_force: bool = True):
        logger.info("Handoff not done for %s: %s", request.chat_id, reason)
        return {"switched": False, "reason": reason, "can_force": can_force}

    old_id, notes = request.chat_id, request.payload.strip()
    if not HANDOFF_ENABLED:
        return _refuse("automatic handoff is turned off", False)
    if not notes or not chat_exists(old_id):
        return _refuse("nothing to hand off", False)
    if not request.force:
        too_new = reply_count(old_id) <= _budget.MIN_REPLIES
        if too_new and not _context_line(old_id):
            return _refuse("this chat has only just started")
        if handoff_chain(old_id) >= _budget.MAX_CHAIN:
            return _refuse(f"{_budget.MAX_CHAIN} handoffs in a row without a "
                           "message from you")
    if not provider:
        return JSONResponse(status_code=500, content={"error": "Provider not initialized"})

    # Save the notes first, so a failed switch loses nothing.
    HANDOFF_DIR.mkdir(parents=True, exist_ok=True)
    safe_id = re.sub(r"[^A-Za-z0-9-]", "_", old_id)
    notes_file = HANDOFF_DIR / f"{safe_id}.md"
    notes_file.write_text(notes, encoding="utf-8")

    old_chat = get_chat(old_id)
    chat_provider = get_chat_provider(old_id)
    new_id = str(uuid.uuid4())
    loop = asyncio.get_running_loop()
    try:
        await ensure_provider(chat_provider)
    except Exception as e:
        return JSONResponse(status_code=503, content={"error": str(e)})

    intro = (
        "This chat continues an earlier one. Read the handoff notes below, "
        "read any handoff files they list, and carry on with the next step."
    )
    message = f"{SYSTEM_PROMPT}\n\n{intro}" if SYSTEM_PROMPT else intro
    jobs = {"block": ""}

    def switch_and_send():
        home = ("https://gemini.google.com/app" if chat_provider == "gemini"
                else "https://chat.deepseek.com/")
        provider.page.goto(home, timeout=45000, wait_until="domcontentloaded")
        click_retry = getattr(provider, "_click_retry_loading", None)
        if callable(click_retry):
            click_retry(attempts=5, delay=1.0)
        jobs["block"] = _queue_runner.drain_injections()
        block = f"[HANDOFF NOTES]\n{notes}\n[/HANDOFF NOTES]"
        if jobs["block"]:
            block += "\n\n" + jobs["block"]
        _send_with_block(message, block)
        response = provider.get_response()
        return response, provider.page.url

    try:
        response, url = await loop.run_in_executor(_provider_executor, switch_and_send)
        thinking, answer, commands = _extract_response(response, new_id)
    except Exception as e:
        logger.exception("Handoff failed; staying in chat %s", old_id)
        _queue_runner.requeue_injections(jobs["block"])
        old_url = (old_chat or {}).get("deepseek_url")
        if old_url:
            try:
                await loop.run_in_executor(
                    _provider_executor,
                    lambda: provider.page.goto(old_url, wait_until="domcontentloaded"))
            except Exception:
                logger.exception("Could not return to the old chat")
        return JSONResponse(status_code=500, content={"error": str(e)})

    global _current_chat_id
    _current_chat_id = new_id
    await loop.run_in_executor(_provider_executor, _save_last_url)
    old_name = (old_chat or {}).get("name") or "chat"
    upsert_chat(new_id, url, f"{old_name[:40]} (continued)", provider=chat_provider)
    add_handoff(old_id, new_id)
    record_context(new_id, "system_prompt", SYSTEM_PROMPT)
    record_context(new_id, "handoff", notes)
    record_context(new_id, "queue_injection", jobs["block"])
    usage = _usage_for("", answer, thinking or "", chat_provider,
                       prior_chars=chat_context_chars(new_id))
    add_message(new_id, "assistant", answer, thinking, commands, usage=usage)
    return {"switched": True, "session_id": new_id, "parent_id": old_id,
            "thinking": thinking, "answer": answer, "commands": commands,
            "chat_usage": get_chat_usage(new_id)}


@app.post("/api/open-terminal")
async def open_terminal(request: OpenTerminalRequest):
    command = request.command
    logger.info("Opening native terminal for command: %s", command[:100])

    full_cmd = []
    for arg in TERMINAL_COMMAND_TEMPLATE:
        if isinstance(arg, str):
            full_cmd.append(arg.format(command=command))
        else:
            full_cmd.append(arg)

    try:
        subprocess.Popen(full_cmd, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        logger.info("Terminal launched successfully")
        return JSONResponse(content={"status": "success", "message": "Terminal opened"})
    except FileNotFoundError:
        logger.warning("Primary terminal not found, trying fallbacks...")
        for fallback in FALLBACK_TERMINALS:
            try:
                fallback_cmd = [fallback, "-e", "bash", "-c", f"{command}; exec bash"]
                subprocess.Popen(fallback_cmd, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                logger.info("Fallback terminal %s launched successfully", fallback)
                return JSONResponse(content={"status": "success", "message": f"Terminal opened with {fallback}"})
            except FileNotFoundError:
                continue
        logger.error("No terminal emulator found.")
        return JSONResponse(
            status_code=500,
            content={"error": "No terminal emulator found. Please install konsole, gnome-terminal, or xterm."}
        )
    except Exception as e:
        logger.exception("Failed to launch terminal")
        return JSONResponse(status_code=500, content={"error": f"Failed to launch terminal: {str(e)}"})


# ── Chat history endpoints ──

@app.get("/api/chats")
async def list_chats():
    chats = get_chat_list()
    return JSONResponse(content=chats)


@app.get("/api/current-chat")
async def current_chat():
    """Chat id matching the browser's current URL, for auto-open on load."""
    chat_id = _current_chat_id
    try:
        if provider and getattr(provider, "page", None):
            url = provider.page.url or ""
            frag = url.rsplit("/", 1)[-1].split("?")[0]
            matched = get_chat_by_url(frag) if frag and frag != "about:blank" else None
            if matched:
                chat_id = matched["id"]
    except Exception as e:
        logger.debug("current-chat lookup failed: %s", e)
    return JSONResponse(content={"chat_id": chat_id})


CONTEXT_FILE_PATH = Path("User/FOR_AI.md")

# Read-order files for the 'Load Context' flow. Attached DIRECTLY to
# DeepSeek (no fetch loop). Paths relative to the server cwd, which is
# the AutoNect project root. Missing files are skipped. 2026-10-07.
CONTEXT_READ_ORDER = [
    "NEXT_SESSION.md",
    "projects/AutoNect/HANDOFF.md",
    "projects/AutoNect/AI_CONTEXT.md",
    "projects/AutoNect/DEEPSEEK.md",
    "projects/Raji'/HANDOFF.md",
    "projects/Raji'/INDEX.md",
    "projects/Raji'/training/README.md",
    "projects/Apprenticeship/INDEX.md",
    "handoff/SESSION_LOG_INDEX.md",
    "handoff/SESSION_LOG_" + __import__('datetime').date.today().isoformat() + ".md",
    "personal/quran_progress.md",
    "FOR_AI.md",
]

CONTEXT_ROOT = Path("User")

# Token optimisation (2026-12-08): the append-only session logs are
# newest-first and grow without bound; attaching them whole costs
# ~196 KB/turn. Files listed here are attached as a HEAD slice (their
# newest entries) materialised into a cache dir. The originals are
# never modified. Small reference files are attached whole.
CONTEXT_HEAD_LIMIT = {
    "NEXT_SESSION.md": 12_000,
    "projects/AutoNect/HANDOFF.md": 16_000,
    "projects/Raji'/HANDOFF.md": 12_000,
    # 2026-12-16: quran_progress.md (newest-first check-ins) and FOR_AI.md
    # were attached WHOLE -- 27.3K + 12.0K chars (~11.8K tok) every Load
    # Context. The newest check-ins and the read order are all in the head.
    "personal/quran_progress.md": 8_000,
    "FOR_AI.md": 6_000,
}
CONTEXT_CACHE_DIR = CONTEXT_ROOT / ".context_cache"


def _materialize(rel, src):
    """Return the path to attach for one read-order file.

    Files in CONTEXT_HEAD_LIMIT that exceed their cap are attached as a
    head slice (newest-first logs keep their newest entries). The
    original is never modified; a cached copy is written under
    User/.context_cache.
    """
    limit = CONTEXT_HEAD_LIMIT.get(rel)
    try:
        size = src.stat().st_size
    except OSError:
        return str(src.resolve())
    if not limit or size <= limit:
        return str(src.resolve())
    CONTEXT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    stem = rel[:-3] if rel.endswith(".md") else rel
    safe = stem.replace("/", "__").replace("'", "_").replace(" ", "_")
    cache = CONTEXT_CACHE_DIR / (safe + ".head.md")
    data = src.read_bytes()[:limit]
    cut = data.rfind(b"\n")
    if cut > 0:
        data = data[: cut + 1]
    marker = (
        b"\n<!-- context truncated: attached newest "
        + str(len(data)).encode()
        + b" of "
        + str(size).encode()
        + b" bytes to save tokens; full file on disk -->\n"
    )
    cache.write_bytes(data + marker)
    logger.info(
        "Context head-limit: %s %d -> %d bytes", rel, size, len(data) + len(marker)
    )
    return str(cache.resolve())


def _resolve_context_files():
    """Absolute paths of the read-order files that exist (head-limited)."""
    out = []
    total = 0
    for rel in CONTEXT_READ_ORDER:
        cand = CONTEXT_ROOT / rel
        if cand.exists():
            p = _materialize(rel, cand)
            try:
                total += Path(p).stat().st_size
            except OSError:
                pass
            out.append(p)
        else:
            logger.warning("context file missing, skipped: %s", cand)
    logger.info("Load Context: %d file(s), %d bytes total", len(out), total)
    return out


@app.get("/api/context/for-ai")
async def get_for_ai_context():
    """Return FOR_AI.md for the 'Load Context' button.

    The button sends this as the first message of a fresh chat; the
    server already prepends src/prompts/system.txt on new sessions, so
    this reproduces the manual 'paste FOR_AI.md' flow in one click.
    """
    try:
        content = CONTEXT_FILE_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.warning("Context file not found at %s", CONTEXT_FILE_PATH)
        return JSONResponse(status_code=404, content={"error": "FOR_AI.md not found"})
    logger.info("Served context file (%d bytes)", len(content))
    return JSONResponse(content={"content": content, "path": str(CONTEXT_FILE_PATH)})


@app.get("/api/restart-report")
async def get_restart_report():
    """Latest restart report written by scripts/restart.sh, if any.

    The frontend polls this after a command whose feedback needed a
    retry (i.e. the server was restarting) and forwards the report to
    the AI, so a self-restart's outcome reaches the AI with no human
    step.
    """
    f = Path(os.environ.get("AUTONECT_STATUS", "/tmp/autonect-restart-status.txt"))
    try:
        if f.exists():
            return JSONResponse(content={"content": f.read_text(encoding="utf-8"),
                                         "mtime": f.stat().st_mtime})
    except Exception as e:
        logger.debug("restart-report read failed: %s", e)
    return JSONResponse(content={"content": None})


@app.post("/api/restart-report/ack")
async def ack_restart_report():
    """Mark the restart report as consumed (clear memory + delete file)."""
    global _pending_restart_report
    _pending_restart_report = None
    f = Path(os.environ.get("AUTONECT_STATUS", "/tmp/autonect-restart-status.txt"))
    try:
        f.unlink()
    except Exception:
        pass
    return JSONResponse(content={"ok": True})


@app.get("/api/chats/{chat_id}")
async def get_chat_history(chat_id: str):
    chat = get_chat(chat_id)
    if not chat:
        return JSONResponse(status_code=404, content={"error": "Chat not found"})
    chat["usage"] = get_chat_usage(chat_id)
    chat["parent_id"] = handoff_parent(chat_id)
    return JSONResponse(content=chat)


@app.put("/api/chats/{chat_id}")
async def update_chat_metadata(chat_id: str, request: Request):
    data = await request.json()
    name = data.get("name")
    pinned = data.get("pinned")
    update_chat(chat_id, name, pinned)
    return JSONResponse(content={"status": "ok"})


@app.put("/api/chats/{chat_id}/name")
async def update_chat_name_endpoint(chat_id: str, request: Request):
    data = await request.json()
    name = data.get("name")
    if not name:
        return JSONResponse(status_code=400, content={"error": "Name is required"})
    update_chat_name(chat_id, name)
    return JSONResponse(content={"status": "ok"})


@app.delete("/api/chats/{chat_id}")
async def delete_chat_endpoint(chat_id: str):
    delete_chat(chat_id)
    return JSONResponse(content={"status": "ok"})


# ── Browser navigation ──

@app.post("/api/browser/navigate")
async def navigate_browser(request: NavigateRequest):
    if not provider or not provider.page:
        logger.error("Provider or page not available")
        return JSONResponse(status_code=500, content={"error": "Browser not available"})

    url = request.url
    logger.info("Navigating browser to: %s", url)

    def _navigate():
        try:
            # domcontentloaded, NOT networkidle: Gemini's SPA holds
            # long-lived connections and never reaches networkidle, so
            # the old networkidle wait burned the full 30s on every
            # Gemini navigation. domcontentloaded fires quickly for
            # both DeepSeek and Gemini.
            provider.page.goto(url, timeout=45000,
                               wait_until="domcontentloaded")
            logger.info("Navigation successful (domcontentloaded)")

            # DeepSeek's SPA can land on its "retry loading" button after a
            # cold navigation (see DeepSeekProvider._click_retry_loading).
            # connect() polls for it at startup, but a page refresh drives
            # THIS endpoint instead -- without the poll the tab spins on
            # "loading" until someone clicks the button by hand. Gemini has
            # no such button and no such method, hence the getattr guard.
            click_retry = getattr(provider, "_click_retry_loading", None)
            if callable(click_retry):
                if click_retry(attempts=5, delay=1.0):
                    logger.info("Clicked 'retry loading' after navigation")
        except Exception as e:
            logger.exception("Navigation failed: %s", e)
            raise

    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(_provider_executor, _navigate)
        await loop.run_in_executor(_provider_executor, _save_last_url)
        return JSONResponse(content={"status": "success", "url": url})
    except Exception as e:
        logger.exception("Navigation error")
        return JSONResponse(status_code=500, content={"error": f"Navigation failed: {str(e)}"})

@app.get("/api/selectors")
async def get_selectors():
    """Expose the current DeepSeek selector map to the frontend.

    The title-extraction logic in script.js uses a hardcoded fallback chain.
    This endpoint lets the frontend pull the authoritative chain from the
    provider config, so UI changes only require editing the JSON file.
    """
    if not provider:
        return JSONResponse(status_code=500, content={"error": "Provider not initialized"})
    return JSONResponse(content=provider.selectors)

@app.post("/api/browser/evaluate")
async def evaluate_browser(request: Request):
    if not provider or not provider.page:
        logger.error("Provider or page not available")
        return JSONResponse(status_code=500, content={"error": "Browser not available"})

    data = await request.json()
    script = data.get("script")
    if not script:
        return JSONResponse(status_code=400, content={"error": "Script is required"})

    logger.debug("Evaluating script in browser")

    def _evaluate():
        try:
            result = provider.page.evaluate(script)
            return result
        except Exception as e:
            logger.exception("Script evaluation failed: %s", e)
            raise

    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(_provider_executor, _evaluate)
        return JSONResponse(content={"result": result})
    except Exception as e:
        return JSONResponse(status_code=500, content={"error": str(e)})


# ── Supported extensions (single source of truth) ──

@app.get("/api/supported-extensions")
async def supported_extensions():
    return JSONResponse(content={"extensions": sorted(SUPPORTED_EXTENSIONS)})


# ── File upload ──

@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...)):
    if not provider or not provider.page:
        logger.error("Provider or page not available")
        return JSONResponse(status_code=500, content={"error": "Browser not available"})

    content = await file.read()
    file_name = file.filename
    mime_type = file.content_type or "application/octet-stream"

    ext = Path(file_name).suffix.lower().lstrip(".")
    if SUPPORTED_EXTENSIONS and ext not in SUPPORTED_EXTENSIONS:
        logger.warning("Rejected upload (unsupported extension): %s", file_name)
        return JSONResponse(
            status_code=400,
            content={"error": f"Unsupported file extension: .{ext or '(none)'}"},
        )

    selector = provider.selectors.get("file_input", "input[type='file']")

    loop = asyncio.get_running_loop()

    def _set_files():
        provider.page.wait_for_selector(selector, state="attached", timeout=10000)
        provider.page.set_input_files(selector, {
            "name": file_name,
            "mimeType": mime_type,
            "buffer": content
        })

    try:
        await loop.run_in_executor(_provider_executor, _set_files)
        logger.info("File uploaded to DeepSeek: %s (%s bytes)", file_name, len(content))
        return JSONResponse(content={"status": "success", "filename": file_name})
    except Exception as e:
        logger.exception("Failed to upload file")
        return JSONResponse(status_code=500, content={"error": str(e)})


# =============================================================================
# WebSocket Endpoint
# =============================================================================

@app.websocket("/ws/execute")
async def websocket_execute(websocket: WebSocket):
    # ── Accept the connection ──
    await websocket.accept()
    logger.info("WebSocket connection accepted")

    try:
        init_msg = await websocket.receive_text()
        logger.debug("WebSocket init message received: %s", init_msg[:200])
    except Exception as e:
        logger.error("Failed to receive init message: %s", e)
        await websocket.close(code=4000, reason="Init message missing")
        return

    try:
        cmd_data = json.loads(init_msg)
        command = cmd_data.get("command", "")
        session_id = cmd_data.get("session_id", "default")
    except json.JSONDecodeError as e:
        logger.error("Invalid JSON in init message: %s", e)
        await websocket.close(code=4000, reason="Invalid JSON")
        return

    if not command:
        logger.warning("WebSocket connection closed: no command provided")
        await websocket.close(code=4000, reason="No command provided")
        return

    logger.info("WebSocket command evaluation: session=%s, command=%s", session_id, command[:100])

    # ── Security evaluation ──
    decision, info = guard.evaluate(command, session_id)
    if decision in ("ask", "deny"):
        severity = "unsafe" if decision == "deny" else "unsure"
        logger.info("Command requires user approval: %s (severity=%s)", command[:50], severity)
        try:
            await websocket.send_text(json.dumps({
                "type": "ask",
                "command": command,
                "reason": info.get("reason", ""),
                "path": info.get("path", ""),
                "session_id": session_id,
                "severity": severity
            }))
        except (WebSocketDisconnect, RuntimeError):
            logger.warning("Client disconnected before approval could be sent")
            return

        try:
            approval = await websocket.receive_text()
            data = json.loads(approval)
            action = data.get("action")
            path = data.get("path", "")
            if action in ("allow_once", "allow_session"):
                guard.approve_once(command, path)
                if action == "allow_session":
                    guard.approve_session(command, path)
                logger.info("Command approved by user: action=%s", action)
            else:
                logger.warning("Command denied by user")
                try:
                    await websocket.send_text(json.dumps({"type": "denied", "reason": "User denied"}))
                except (WebSocketDisconnect, RuntimeError):
                    pass
                await websocket.close(code=4000, reason="Denied by user")
                return
        except Exception as e:
            logger.error("Approval error: %s", e)
            try:
                await websocket.send_text(json.dumps({"type": "denied", "reason": "Approval error"}))
            except (WebSocketDisconnect, RuntimeError):
                pass
            await websocket.close(code=4000, reason="Approval error")
            return

    # ── Fork PTY ──
    # Launch a plain interactive shell (argv does NOT contain the user command),
    # then feed the command via the PTY master. This prevents tools like
    # `pkill -f` from matching and SIGTERM-ing the shell's own command line.
    logger.info("Forking PTY for command: %s", command[:100])
    # Readiness pipe: the child clears terminal ECHO, then signals.
    # The parent MUST wait for that signal before writing the command,
    # or the write races ahead of tcsetattr and the line discipline
    # echoes the command back into the output.
    _ready_r, _ready_w = os.pipe()
    pid, master_fd = pty.fork()
    if pid == 0:
        # pty.fork() already called setsid() in the child.
        # Suppress interactive pagers. Tools like less, man, git log, and
        # systemctl read from the PTY's stdin while running; if a pager
        # consumes the exit that we write to the master, the shell never
        # sees it and the session hangs until the user types exit.
        os.environ["PAGER"] = "cat"
        os.environ["GIT_PAGER"] = "cat"
        os.environ["MANPAGER"] = "cat"
        os.environ["SYSTEMD_PAGER"] = "cat"
        os.environ["LESS"] = "-FRX"
        # Empty prompts: without this the shell prints a PS1
        # ("sh-5.3$ ") before every command and exit, which shows
        # up as noise in the output pane.
        os.environ["PS1"] = ""
        os.environ["PS2"] = ""
        # Disable terminal echo so the command fed via the master
        # (and the shell redraw of it) is not sent back to the UI.
        # Without this the PTY echoes the command twice: once by
        # the line discipline, once as the shell re-displays input.
        try:
            attrs = termios.tcgetattr(0)
            attrs[3] &= ~termios.ECHO
            attrs[3] &= ~termios.ECHOCTL
            termios.tcsetattr(0, termios.TCSANOW, attrs)
        except Exception:
            pass
        try:
            os.close(_ready_r)
            os.write(_ready_w, b"1")
            os.close(_ready_w)
        except Exception:
            pass
        os.execvp("/bin/sh", ["/bin/sh"])
        os._exit(1)

    logger.debug("Forked child PID: %d", pid)

    # Make PTY non-blocking
    flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
    fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

    # Wait for the child to clear ECHO before feeding the command.
    try:
        os.close(_ready_w)
        os.read(_ready_r, 1)
        os.close(_ready_r)
    except OSError:
        pass

    # Send the command to the shell via the PTY master.
    try:
        os.write(master_fd, (command + "\nexit\n").encode())
    except OSError as e:
        logger.error("Failed to write command to PTY: %s", e)

    loop = asyncio.get_running_loop()
    output_chunks = []
    exit_status = None
    signal_info = None

    reader_queue = asyncio.Queue()

    def pty_reader_callback():
        try:
            data = os.read(master_fd, 4096)
            if data:
                reader_queue.put_nowait(data)
            else:
                reader_queue.put_nowait(None)
        except (OSError, BlockingIOError):
            pass

    loop.add_reader(master_fd, pty_reader_callback)

    async def wait_for_exit(pid):
        nonlocal exit_status, signal_info
        pid_status = await loop.run_in_executor(None, os.waitpid, pid, 0)
        _, status = pid_status
        if os.WIFSIGNALED(status):
            signum = os.WTERMSIG(status)
            exit_status = -signum
            try:
                sig_name = signal.Signals(signum).name
            except (ValueError, AttributeError):
                sig_name = f"signal {signum}"
            signal_info = {
                "signum": signum,
                "name": sig_name
            }
            logger.info("Process %d terminated by signal %d (%s)", pid, signum, sig_name)
        else:
            exit_status = os.WEXITSTATUS(status)
            logger.info("Process %d exited with status %d", pid, exit_status)
        return exit_status

    async def read_pty():
        while True:
            try:
                data = await reader_queue.get()
            except asyncio.CancelledError:
                break
            if data is None:
                logger.debug("Reader received EOF")
                break
            output_chunks.append(data)
            try:
                await websocket.send_bytes(data)
            except (WebSocketDisconnect, RuntimeError):
                logger.warning("WebSocket closed during send_bytes, stopping read")
                break

    async def write_ws_to_pty():
        try:
            while True:
                try:
                    msg = await websocket.receive()
                except WebSocketDisconnect:
                    logger.info("WebSocket disconnected during receive")
                    break
                if "text" in msg:
                    try:
                        obj = json.loads(msg["text"])
                    except json.JSONDecodeError:
                        try:
                            os.write(master_fd, msg["text"].encode())
                        except OSError:
                            break
                        continue

                    if obj.get("type") == "resize":
                        cols = obj.get("cols", 80)
                        rows = obj.get("rows", 24)
                        try:
                            winsize = struct.pack("HHHH", rows, cols, 0, 0)
                            fcntl.ioctl(master_fd, termios.TIOCSWINSZ, winsize)
                        except OSError as e:
                            logger.error("Resize error: %s", e)
                    elif obj.get("type") == "signal":
                        sig = getattr(signal, obj.get("signal", ""), None)
                        if sig and pid > 0:
                            try:
                                os.killpg(pid, sig)
                            except OSError as e:
                                logger.error("Signal error: %s", e)
                    elif obj.get("type") == "stdin":
                        try:
                            os.write(master_fd, obj["data"].encode())
                        except OSError:
                            break
                elif "bytes" in msg:
                    try:
                        os.write(master_fd, msg["bytes"])
                    except OSError:
                        break
        except WebSocketDisconnect:
            logger.info("WebSocket disconnected during write")
        except Exception as e:
            logger.exception("Unexpected error in write_ws_to_pty: %s", e)
        finally:
            reader_task.cancel()

    reader_task = asyncio.create_task(read_pty())
    writer_task = asyncio.create_task(write_ws_to_pty())
    exit_task = asyncio.create_task(wait_for_exit(pid))

    # Wait for either the process to exit or the writer to stop (client disconnect).
    done, pending = await asyncio.wait(
        [exit_task, writer_task],
        return_when=asyncio.FIRST_COMPLETED
    )

    # ── Ensure the child is reaped so exit_status gets a real value ──
    # If the writer stopped first (client disconnected) but the process is
    # still running, do NOT cancel exit_task — that would leave exit_status
    # as None and cause "-1" to be reported for a successful command.
    # Instead, give the process a grace period, then escalate SIGTERM → SIGKILL.
    if exit_task in pending:
        logger.info("Writer stopped before process exit; waiting for PID %d to finish", pid)
        try:
            await asyncio.wait_for(asyncio.shield(exit_task), timeout=2.0)
        except asyncio.TimeoutError:
            logger.info("PID %d still alive, sending SIGTERM to process group", pid)
            try:
                os.killpg(pid, signal.SIGTERM)
            except OSError as e:
                logger.debug("killpg(SIGTERM) failed: %s", e)
            try:
                await asyncio.wait_for(asyncio.shield(exit_task), timeout=2.0)
            except asyncio.TimeoutError:
                logger.warning("PID %d ignored SIGTERM, sending SIGKILL", pid)
                try:
                    os.killpg(pid, signal.SIGKILL)
                except OSError as e:
                    logger.debug("killpg(SIGKILL) failed: %s", e)
                try:
                    await asyncio.wait_for(asyncio.shield(exit_task), timeout=2.0)
                except asyncio.TimeoutError:
                    logger.error("PID %d did not exit after SIGKILL", pid)

    # Cancel whatever is still pending (e.g. writer_task if the process exited first).
    for task in pending:
        if not task.done():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass

    # ── Flush any remaining data from PTY ──
    # After the process exits, there may still be buffered output in the PTY.
    # Read until no more data is available (up to 5 attempts with 50ms delay).
    flush_attempts = 5
    for _ in range(flush_attempts):
        try:
            data = os.read(master_fd, 4096)
            if data:
                output_chunks.append(data)
                try:
                    await websocket.send_bytes(data)
                except (WebSocketDisconnect, RuntimeError):
                    logger.warning("WebSocket closed during final flush")
                    break
            else:
                break
        except BlockingIOError:
            await asyncio.sleep(0.05)
        except OSError:
            break

    loop.remove_reader(master_fd)
    reader_queue.put_nowait(None)

    try:
        await asyncio.wait_for(reader_task, timeout=1)
    except (asyncio.CancelledError, asyncio.TimeoutError):
        pass

    final_output = b"".join(output_chunks).decode(errors="replace")
    # Strip the trailing "exit" sentinel the server writes to close
    # the shell. It is not part of the command output.
    _stripped = final_output.rstrip()
    if _stripped.endswith("exit"):
        _stripped = _stripped[:-4].rstrip("\r\n")
        final_output = _stripped + "\n" if _stripped else ""

    output_id = uuid.uuid4().hex
    _output_cache[output_id] = final_output
    logger.info("Cached stdout with output_id %s (length: %s)", output_id, len(final_output))

    exit_msg = {
        "type": "exit",
        "code": exit_status if exit_status is not None else -1,
        "output": final_output,
        "output_id": output_id
    }
    if signal_info:
        exit_msg["signal"] = signal_info["signum"]
        exit_msg["signal_name"] = signal_info["name"]
        exit_msg["message"] = f"Process terminated by signal {signal_info['signum']} ({signal_info['name']})"
    else:
        exit_msg["message"] = f"Process exited with code {exit_status}" if exit_status is not None else "Unknown exit"

    # ── Convey exit status via the WebSocket close frame ──
    # Text messages sent right before a close frame are unreliable across
    # ASGI transports and browsers. The close frame itself is guaranteed to
    # be delivered, so we encode the exit status in its code and reason.
    #
    # Close-code mapping (custom application range is 4000-4999):
    #   1000        → normal / exit 0
    #   4000 + N    → process exited with code N (N >= 1)
    #   4100 + N    → process killed by signal N
    #   4000        → unknown
    if exit_status is None:
        ws_code = 4000
        ws_reason = "exit:unknown"
    elif exit_status == 0:
        ws_code = 1000
        ws_reason = "exit:0"
    elif exit_status > 0:
        ws_code = 4000 + (exit_status % 1000)
        ws_reason = f"exit:{exit_status}"
    else:  # negative → killed by signal
        signum = -exit_status
        ws_code = 4100 + (signum % 100)
        ws_reason = f"signal:{signum}"

    logger.info("Sending exit message: %s (close code=%d)", exit_msg["message"], ws_code)

    # Best-effort text frame first, for clients that want the full payload.
    try:
        await websocket.send_text(json.dumps(exit_msg))
    except (WebSocketDisconnect, RuntimeError) as e:
        logger.warning("Could not send exit message: %s", e)

    try:
        await websocket.close(code=ws_code, reason=ws_reason)
    except (WebSocketDisconnect, RuntimeError):
        logger.debug("WebSocket already closed, skipping close call")

    try:
        os.close(master_fd)
    except OSError as e:
        logger.error("Error closing master fd: %s", e)


# =============================================================================
# STT proxy — expose the local STT service on AutoNect's own origin
# =============================================================================
# The STT service binds 127.0.0.1:6012, so a phone hitting AutoNect over
# LAN cannot reach it, and a plain-HTTP page cannot open a mic at all
# (secure-context rule).  Proxying /ws/stt through AutoNect means the
# browser talks to the SAME origin it loaded from -- works over HTTPS,
# no extra port, no UFW rule, no mixed content.
STT_UPSTREAM = os.environ.get("AUTONECT_STT_UPSTREAM", "ws://127.0.0.1:6012/ws/stt")


# =============================================================================
# Event bus — server pushes events to the UI (no polling)
# =============================================================================
# The UI holds a persistent /ws/events socket. The server pushes events
# (e.g. a restart report) the moment they happen, so the frontend never
# polls. A small pending buffer covers the window where the UI is
# reconnecting right after a restart.
_event_subscribers: set = set()
_pending_restart_report: Optional[str] = None

# The running event loop, captured in lifespan. The queue_runner
# completion callback fires from a plain thread and needs this to
# schedule an async broadcast.
_event_loop: Optional[asyncio.AbstractEventLoop] = None


def _on_queue_job_done(job: dict) -> None:
    """queue_runner completion callback (runs on the watcher thread).

    Push a queue-job-done event so the UI can decide, on its own, that
    it is idle and fire a turn to flush the block. The UI owns the
    idle predicate -- the PTY command state lives in the browser.
    """
    loop = _event_loop
    subs = len(_event_subscribers)
    logger.info("queue-job-done callback: job=%s subs=%d loop=%s",
                job.get("job_id"), subs, "set" if loop else "None")
    if loop is None:
        return
    payload = {
        "type": "queue-job-done",
        "job_id": job.get("job_id"),
        "exit_code": job.get("exit_code"),
        "runtime_s": job.get("runtime_s"),
    }
    try:
        asyncio.run_coroutine_threadsafe(_broadcast_event(payload), loop)
    except Exception as e:
        logger.warning("queue-job-done broadcast failed: %s", e)


async def _broadcast_event(payload: dict):
    dead = []
    for ws in list(_event_subscribers):
        try:
            await ws.send_text(json.dumps(payload))
        except Exception:
            dead.append(ws)
    for ws in dead:
        _event_subscribers.discard(ws)


def _load_pending_restart_report():
    """On boot, hold any restart report the script already wrote."""
    global _pending_restart_report
    try:
        f = Path(os.environ.get("AUTONECT_STATUS", "/tmp/autonect-restart-status.txt"))
        if f.exists():
            _pending_restart_report = f.read_text(encoding="utf-8")
            logger.info("Loaded pending restart report (%d bytes)", len(_pending_restart_report))
    except Exception as e:
        logger.debug("pending restart report load failed: %s", e)


@app.websocket("/ws/events")
async def websocket_events(websocket: WebSocket):
    """Persistent event channel. The server pushes; the client listens."""
    await websocket.accept()
    _event_subscribers.add(websocket)
    logger.info("Event subscriber connected (%d total)", len(_event_subscribers))
    try:
        # Deliver anything already waiting (e.g. a report written while
        # the UI was reconnecting).
        if _pending_restart_report:
            await websocket.send_text(json.dumps(
                {"type": "restart-report", "content": _pending_restart_report}))
        while True:
            await websocket.receive_text()   # keep-alive / disconnect detect
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.debug("event socket closed: %s", e)
    finally:
        _event_subscribers.discard(websocket)
        logger.info("Event subscriber disconnected (%d left)", len(_event_subscribers))


@app.post("/api/restart-report/publish")
async def publish_restart_report(request: Request):
    """Called by scripts/restart.sh once the report is written.

    Stores it and PUSHES it to every connected UI, so delivery is an
    event, not a poll.
    """
    global _pending_restart_report
    try:
        data = await request.json()
    except Exception:
        data = {}
    content = data.get("content")
    if not content:
        try:
            f = Path(os.environ.get("AUTONECT_STATUS", "/tmp/autonect-restart-status.txt"))
            content = f.read_text(encoding="utf-8") if f.exists() else None
        except Exception:
            content = None
    if not content:
        return JSONResponse(status_code=400, content={"error": "no report content"})
    _pending_restart_report = content
    await _broadcast_event({"type": "restart-report", "content": content})
    logger.info("Published restart report to %d subscriber(s)", len(_event_subscribers))
    return JSONResponse(content={"ok": True, "subscribers": len(_event_subscribers)})


def _start_stt_process(force: bool = False) -> bool:
    """Spawn the STT service. With force=True, spawn regardless of the
    port state (uvicorn exits harmlessly if the port is taken), so a
    lingering socket from a dying instance cannot make us skip a start.
    Returns True if a process was spawned.
    """
    port = int(os.environ.get("AUTONECT_STT_PORT", "6012"))
    if not force and _stt_port_listening(port):
        logger.info("STT service already listening on :%d", port)
        return False
    project_root = BASE_DIR.parent.parent
    stt_dir = project_root / "stt-service"
    py = stt_dir / ".venv" / "bin" / "python"
    if not py.exists():
        logger.warning("STT service not found at %s", stt_dir)
        return False
    try:
        subprocess.Popen(
            [str(py), "-m", "uvicorn", "server:app",
             "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(stt_dir),
            stdout=open("/tmp/stt-6012.log", "a"),
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        )
        logger.info("Started STT service on :%d (force=%s)", port, force)
        return True
    except Exception:
        logger.exception("Failed to start STT service")
        return False


async def _connect_stt(upstream_url):
    """Connect to the STT upstream, starting the service if it is down.

    The service is also brought up at boot, but it can die mid-session
    (crash, OOM, manual kill). Reviving it here makes the mic self-heal:
    the browser opens /ws/stt, and if the service is not listening we
    start it and retry. Returns the open connection or raises.
    """
    import websockets
    for attempt in range(1, 4):
        try:
            return await websockets.connect(upstream_url, max_size=None)
        except Exception as e:
            logger.info("STT upstream not ready (attempt %d): %s", attempt, e)
            if attempt < 3:
                # force-start: a lingering socket must not make us skip
                try:
                    _start_stt_process(force=True)
                except Exception:
                    logger.exception("STT revive failed")
                await asyncio.sleep(2.0 * attempt)
    # last try, let the error propagate
    return await websockets.connect(upstream_url, max_size=None)


@app.websocket("/ws/stt")
async def websocket_stt_proxy(client_ws: WebSocket):
    import websockets
    await client_ws.accept()
    query = client_ws.url.query
    upstream_url = STT_UPSTREAM + (("?" + query) if query else "")
    try:
        async with await _connect_stt(upstream_url) as up:
            async def client_to_up():
                try:
                    while True:
                        msg = await client_ws.receive()
                        if msg.get("type") == "websocket.disconnect":
                            break
                        if msg.get("bytes") is not None:
                            await up.send(msg["bytes"])
                        elif msg.get("text") is not None:
                            await up.send(msg["text"])
                except (WebSocketDisconnect, RuntimeError):
                    pass
                finally:
                    try:
                        await up.close()
                    except Exception:
                        pass

            async def up_to_client():
                try:
                    async for message in up:
                        if isinstance(message, (bytes, bytearray)):
                            await client_ws.send_bytes(bytes(message))
                        else:
                            await client_ws.send_text(message)
                except Exception:
                    pass

            await asyncio.gather(client_to_up(), up_to_client())
    except Exception as e:
        logger.warning("STT proxy failed: %s", e)
    finally:
        try:
            await client_ws.close()
        except Exception:
            pass
