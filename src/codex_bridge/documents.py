"""Bounded, project-local text documents for Telegram file attachments."""
import os
from pathlib import Path

from .references import open_beneath, stable_bytes, export_bytes, export_parts
from .security import Rejected, safe_text

SUFFIXES = {'.md', '.txt'}


def validated_text(raw: bytes):
    try:
        text = raw.decode('utf-8')
    except UnicodeError:
        raise Rejected('Send a UTF-8 Markdown or text document') from None
    normalized = text.replace('\r\n', '\n')
    if safe_text(normalized, len(normalized)) != normalized:
        raise Rejected('Document contains secret values or control characters; remove them before sending')


def publish_document(root: Path, outbox: Path, project: str, token: str, relative: str):
    name = Path(relative).name
    suffix = Path(name).suffix.lower()
    if suffix not in SUFFIXES or len(name) > 128 or safe_text(name, len(name)) != name:
        raise Rejected('Send a project-relative .md or .txt file with a plain filename')
    fd = open_beneath(root, relative)
    try:
        raw = stable_bytes(fd)
    finally:
        os.close(fd)
    validated_text(raw)
    return export_bytes(outbox, project, token, raw, suffix), name


def read_document(outbox: Path, relative: str):
    export_parts(relative)
    if Path(relative).suffix not in SUFFIXES:
        raise Rejected('Invalid document export')
    fd = open_beneath(outbox, relative)
    try:
        raw = stable_bytes(fd)
    finally:
        os.close(fd)
    validated_text(raw)
    return raw
