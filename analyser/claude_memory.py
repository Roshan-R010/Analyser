"""What Claude answered, kept on the disk so that the same question is never paid for twice, also after a restart.

A question is kept only as a fingerprint (SHA-256). It was hidden before it was sent (layout_ai.hide_private), and the answers
name columns, point at words or are code: no names, amounts or account numbers. A changed instruction or model is a new question.

    folder: AI_MEMORY, or data/claude. Nothing here may stop a reading: a folder that cannot be used only costs the call.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
from types import SimpleNamespace

log = logging.getLogger(__name__)
FIXES_TRIED = 15  # of the self-fix codes that worked: the newest, before our own measured ones


def folder() -> Path:
    return Path(os.environ.get("AI_MEMORY", "").strip() or Path(__file__).resolve().parents[1] / "data" / "claude")


def _keep(path: Path, text: str) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        new = path.with_suffix(f".{os.getpid()}.new")
        new.write_text(text, "utf-8")
        new.replace(path)
    except OSError as e:
        log.warning("Claude's answer could not be kept: %s", type(e).__name__)


def keep_fix(code: str) -> None:
    _keep(folder() / "fixes" / f"{hashlib.sha256(code.encode()).hexdigest()[:16]}.txt", code)


def fixes() -> list[Path]:
    try:
        return sorted((folder() / "fixes").glob("*.txt"), key=lambda p: p.stat().st_mtime, reverse=True)[:FIXES_TRIED]
    except OSError:
        return []


class remembering:  # reads as a verb: remembering(client)
    """The part of Anthropic's client that we use, asking only what was never answered."""

    def __init__(self, client):
        self.client = client
        self.messages = SimpleNamespace(create=lambda **ask: self._ask(lambda: self.client.messages.create, ask))
        self.beta = SimpleNamespace(messages=SimpleNamespace(
            create=lambda **ask: self._ask(lambda: self.client.beta.messages.create, ask)))

    def with_options(self, **options):
        return remembering(self.client.with_options(**options))

    def _ask(self, create, ask: dict):
        asked = json.dumps({k: v for k, v in ask.items() if k != "timeout"}, sort_keys=True)
        path = folder() / f"{hashlib.sha256(asked.encode()).hexdigest()}.json"
        try:
            text = json.loads(path.read_text("utf-8"))["text"]
            return SimpleNamespace(stop_reason="end_turn", usage=SimpleNamespace(input_tokens=0, output_tokens=0),
                                   content=[SimpleNamespace(type="text", text=text)])
        except (OSError, ValueError, KeyError, TypeError):
            pass
        response = create()(**ask)
        text = next((b.text for b in response.content if b.type == "text"), None)
        if response.stop_reason == "end_turn" and text is not None:  # half an answer, or a refusal, may go better next time
            _keep(path, json.dumps({"text": text}))
        return response
