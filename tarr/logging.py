from __future__ import annotations

import logging
import logging.handlers
import sys
from collections.abc import Iterable

import structlog
from structlog.contextvars import merge_contextvars
from structlog.processors import CallsiteParameter, CallsiteParameterAdder
from structlog.typing import EventDict, Processor, WrappedLogger

from tarr.config import LoggingConfig


def _normalize_fields(
    _logger: WrappedLogger,
    _method_name: str,
    event_dict: EventDict,
) -> EventDict:
    """Normalize fields to the same shape used by wi1-bot."""
    event_dict["level"] = str(event_dict["level"]).upper()
    event_dict["src"] = f"{event_dict.pop('func_name')}:{event_dict.pop('lineno')}"
    if "exception" in event_dict:
        event_dict["exc_info"] = event_dict.pop("exception")
    return event_dict


shared_processors: list[Processor] = [
    merge_contextvars,
    structlog.stdlib.add_log_level,
    structlog.stdlib.add_logger_name,
    structlog.processors.TimeStamper(fmt="%Y-%m-%d %H:%M:%S", utc=False, key="ts"),
    CallsiteParameterAdder([CallsiteParameter.FUNC_NAME, CallsiteParameter.LINENO]),
    structlog.processors.StackInfoRenderer(),
    structlog.processors.format_exc_info,
    _normalize_fields,
    structlog.processors.EventRenamer("msg"),
]


def prepare_logging(cfg: LoggingConfig) -> list[logging.Handler]:
    renderers: dict[str, Processor] = {
        "logfmt": structlog.processors.LogfmtRenderer(
            key_order=["ts", "level", "logger", "src", "msg"],
            drop_missing=True,
            bool_as_flag=False,
        ),
        "json": structlog.processors.JSONRenderer(),
    }
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderers[cfg.format],
        ],
    )
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stdout)]
    try:
        if cfg.file is not None:
            cfg.file.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(
                logging.handlers.RotatingFileHandler(
                    cfg.file, maxBytes=10 * 1024**2, backupCount=cfg.file_count
                )
            )
        for handler in handlers:
            handler.setFormatter(formatter)
            handler.setLevel(cfg.level)
    except Exception:
        close_handlers(handlers)
        raise
    return handlers


def close_handlers(handlers: Iterable[logging.Handler]) -> None:
    for handler in handlers:
        try:
            handler.close()
        except OSError:
            pass


def install_logging(cfg: LoggingConfig, handlers: list[logging.Handler]) -> None:
    structlog.configure(
        processors=[*shared_processors, structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    )
    root = logging.getLogger()
    previous = root.handlers
    root.handlers = handlers
    root.setLevel(cfg.level)
    close_handlers(previous)


def setup_logging(cfg: LoggingConfig) -> None:
    install_logging(cfg, prepare_logging(cfg))
