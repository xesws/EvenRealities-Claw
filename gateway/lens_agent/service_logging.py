"""File logging for the isolated deployment."""
from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler
from pathlib import Path


def configure_logging(service: str) -> None:
    directory = os.environ.get("LENS_LOG_DIR")
    handlers = None
    if directory:
        path = Path(directory) / f"{service}.log"
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        handlers = [RotatingFileHandler(path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")]
    logging.basicConfig(
        level=os.environ.get("LENS_AGENT_LOG", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=handlers,
    )
