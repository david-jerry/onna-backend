"""
logging_config.py
─────────────────
Production-grade Loguru setup for FastAPI + Tortoise ORM + PostgreSQL.

Usage
-----
Initialise once in your lifespan handler:

    from app.core.logging_config import setup_app_logging
    setup_app_logging(debug=settings.DEBUG)

Then import the logger anywhere in the app:

    from app.core.logging_config import log

    log.info("Server started")
    log.debug("Query result: {}", result)
    log.warning("Cache miss for key={}", key)
    log.error("Payment failed", exc_info=True)
    log.bind(user_id=user.id, order_id=order.id).info("Order placed")
"""

from __future__ import annotations

import json
import logging
import sys
import traceback
from contextvars import ContextVar
from typing import TYPE_CHECKING

from loguru import logger

if TYPE_CHECKING:
    from loguru import Logger, Record

# ── Pygments (optional) — degrades gracefully if not installed ────────────────
try:
    from pygments import highlight
    from pygments.formatters import TerminalFormatter
    from pygments.lexers.sql import SqlLexer

    _SQL_LEXER = SqlLexer()
    _TERMINAL_FMT = TerminalFormatter()
    _PYGMENTS_AVAILABLE = True
except ImportError:
    _PYGMENTS_AVAILABLE = False

# ── Per-request correlation ID (populated by RequestIDMiddleware) ─────────────
REQUEST_ID_CTX: ContextVar[str] = ContextVar("request_id", default="-")

# ── Level → colour map (zinc / slate palette) ─────────────────────────────────
_LEVEL_COLORS: dict[str, str] = {
    "TRACE":    "#70acde",
    "DEBUG":    "#8598ea",
    "INFO":     "#9cbfdd",
    "SUCCESS":  "#3dd08d",
    "WARNING":  "#dcad5a",
    "ERROR":    "#e05c5c",
    "CRITICAL": "#ff4d4d",
}

_SQL_KEYWORDS = frozenset({"SELECT", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER"})


# ─────────────────────────────────────────────────────────────────────────────
# Stdlib → Loguru bridge
# ─────────────────────────────────────────────────────────────────────────────

class InterceptHandler(logging.Handler):
    """
    Redirects every stdlib logging record into Loguru so that Uvicorn,
    asyncpg, Tortoise, and any library using logging.getLogger() all share
    one unified output stream.
    """

    def emit(self, record: logging.LogRecord) -> None:
        try:
            level: str | int = logger.level(record.levelname).name
        except ValueError:
            level = record.levelno

        frame = logging.currentframe()
        depth = 2
        while frame and frame.f_code.co_filename == logging.__file__:
            frame = frame.f_back  # type: ignore[assignment]
            depth += 1

        logger.opt(depth=depth, exception=record.exc_info).log(
            level, record.getMessage()
        )


# ─────────────────────────────────────────────────────────────────────────────
# Console formatter
# ─────────────────────────────────────────────────────────────────────────────

def _console_formatter(record: "Record") -> str:
    lvl = record["level"].name
    lvl_color = _LEVEL_COLORS.get(lvl, "#b3cfe7")
    request_id = REQUEST_ID_CTX.get()

    base = (
        "<fg #70acde>{time:YYYY-MM-DD HH:mm:ss}</fg #70acde> | "
        f"<fg {lvl_color}><bold>{{level: <8}}</bold></fg {lvl_color}> | "
        f"<fg #4a9eca>[{request_id}]</fg #4a9eca> | "
        "<fg #666666>{name}:{function}:{line}</fg #666666> - "
        "<light-white>{message}</light-white>"
    )

    # SQL syntax highlighting for Tortoise db_client DEBUG records
    if (
        record["name"] == "tortoise.db_client"
        and lvl == "DEBUG"
        and _PYGMENTS_AVAILABLE
    ):
        msg: str = record["message"]
        if any(kw in msg for kw in _SQL_KEYWORDS):
            try:
                highlighted = highlight(msg, _SQL_LEXER, _TERMINAL_FMT).rstrip()  # type: ignore[arg-type]
                record["extra"]["_highlighted_sql"] = highlighted
                return base + "\n    {extra[_highlighted_sql]}\n"
            except Exception:
                pass

    # Boxed, path-truncated traceback
    if record["exception"] is not None:
        exc_type, exc_value, exc_tb = record["exception"]
        raw_lines = traceback.format_exception(exc_type, exc_value, exc_tb)
        all_lines: list[str] = []
        for chunk in raw_lines:
            all_lines.extend(chunk.splitlines())

        truncated: list[str] = []
        for line in all_lines:
            if 'File "' in line and '", line ' in line:
                path = line.split('File "')[1].split('", line')[0]
                short = "/".join(path.split("/")[-3:])
                if len(path) > len(short):
                    line = line.replace(path, "…/" + short)
            truncated.append(line)

        box_lines = "\n".join(
            f"<fg #ff5555>│</fg #ff5555>  {ln}" for ln in truncated
        )
        exc_block = (
            "\n"
            "<fg #ff5555>┌──────────────────────────────────────────────────────┐</fg #ff5555>\n"
            f"{box_lines}\n"
            "<fg #ff5555>└──────────────────────────────────────────────────────┘</fg #ff5555>"
        )
        return base + exc_block + "\n"

    return base + "\n"


# ─────────────────────────────────────────────────────────────────────────────
# JSON sink (structured logs for Loki / Datadog / CloudWatch)
# ─────────────────────────────────────────────────────────────────────────────

def _json_serialiser(record: "Record") -> str:
    exc = record["exception"]
    exc_text: str | None = None
    if exc is not None:
        exc_type, exc_value, exc_tb = exc
        exc_text = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))

    payload = {
        "ts":         record["time"].isoformat(),
        "level":      record["level"].name,
        "logger":     record["name"],
        "function":   record["function"],
        "line":       record["line"],
        "request_id": REQUEST_ID_CTX.get(),
        "message":    record["message"],
        "exception":  exc_text,
        **{k: v for k, v in record["extra"].items() if k != "_highlighted_sql"},
    }
    return json.dumps(payload, default=str)


def _json_sink(message: "Record") -> None:  # type: ignore[type-arg]
    print(_json_serialiser(message.record), file=sys.stdout, flush=True)  # type: ignore[attr-defined]  # noqa: T201


# ─────────────────────────────────────────────────────────────────────────────
# Setup — call once from lifespan
# ─────────────────────────────────────────────────────────────────────────────

def setup_app_logging(debug: bool = False) -> "Logger":
    """
    Initialise Loguru and intercept all stdlib logging.

    Call **once** from your FastAPI lifespan handler or main.py — never at
    module import time.

    Parameters
    ----------
    debug:
        Enables DEBUG-level console output and Loguru ``diagnose`` mode
        (prints variable values inside tracebacks).  Always pass
        ``settings.DEBUG`` here so the value comes from the environment.
    """
    logger.remove()

    console_level = "DEBUG" if debug else "INFO"

    # 1. Coloured console
    logger.add(
        sys.stderr,
        colorize=True,
        format=_console_formatter,
        level=console_level,
        enqueue=True,
        backtrace=True,
        diagnose=debug,
    )

    # 2. Plain-text rotating file (grep-friendly)
    logger.add(
        "logs/app.log",
        rotation="10 MB",
        retention="14 days",
        compression="zip",
        level="INFO",
        format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{function}:{line} - {message}",
        encoding="utf-8",
        enqueue=True,
    )

    # 3. Structured JSONL file (log aggregators)
    logger.add(
        "logs/app.jsonl",
        rotation="20 MB",
        retention="30 days",
        compression="zip",
        level="INFO",
        format="{message}",
        sink=_json_sink,       # type: ignore[arg-type]
        serialize=False,
        encoding="utf-8",
        enqueue=True,
    )

    # 4. Intercept all stdlib logging
    intercept = InterceptHandler()
    logging.basicConfig(handlers=[intercept], level=0, force=True)

    tortoise_level = logging.DEBUG if debug else logging.INFO
    for name in (
        "tortoise",
        "tortoise.db_client",
        "tortoise.models",
        "tortoise.contrib",
        "tortoise.connection",
    ):
        _log = logging.getLogger(name)
        _log.handlers = [intercept]
        _log.propagate = False
        _log.setLevel(tortoise_level)

    # 5. Silence noisy low-value loggers
    for noisy in ("asyncio", "multipart.multipart"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)
    logging.getLogger("uvicorn.error").setLevel(logging.INFO)

    return logger


# ─────────────────────────────────────────────────────────────────────────────
# App-wide logger — import this everywhere instead of `from loguru import logger`
# ─────────────────────────────────────────────────────────────────────────────

#: Ready-to-use logger instance.
#:
#: Import and call directly::
#:
#:     from app.core.logging_config import log
#:
#:     log.info("User signed in")
#:     log.debug("Cache hit: key={}", key)
#:     log.warning("Rate limit close: user_id={}", user_id)
#:     log.error("Stripe webhook failed: {}", err)
#:     log.success("Order {} dispatched", order_id)
#:
#: Attach structured fields with .bind() — great for request-scoped logging::
#:
#:     bound = log.bind(user_id=user.id, tenant="acme")
#:     bound.info("Profile updated")
#:
#: Capture exceptions with full traceback::
#:
#:     try:
#:         ...
#:     except Exception:
#:         log.exception("Unexpected error in checkout")   # includes traceback
#:
CLogger: Logger = logger  # type: ignore[assignment]

# REQUEST_ID_CTX is read by _console_formatter and _json_serialiser at emit
# time — no extra wiring needed.  The value is set by RequestIDMiddleware
# which lives in app.core.middleware (the HTTP layer, not logging infrastructure).
