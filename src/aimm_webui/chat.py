"""The configure chat over a web socket (``/ws/configure``), run by aimm-configure.

aimm-configure's ``chat(file, ui, base=...)`` talks to the user through a ``ChatUI``
(``say``, ``ask``, ``confirm``); ``WebSocketChatUI`` is one that talks JSON to the page:

- to the page: ``{"type": "message", "kind", "text", "markdown"}``, ``{"type": "prompt",
  "prompt_type": "text" | "confirm", "prompt"}``, ``{"type": "config_saved"}`` (the file
  changed: the editor reloads it) and, at the end, ``{"type": "done", "exit_code", "saved",
  "cancelled"}``;
- from the page: ``{"type": "answer", "value"}``, and ``{"type": "cancel"}`` to end the chat.

aimm-configure is optional: without it, or with one older than the web UI needs, the chat says
what to install.
"""

from __future__ import annotations

import importlib
import inspect
from logging import Logger
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List

from fastapi import WebSocket, WebSocketDisconnect

INSTALL_HINT = "The configure chat needs aimm-configure: pip install aimm-configure"
UPDATE_HINT = (
    'The configure chat needs a newer aimm-configure: pip install -U "aimm-configure>=0.1.2"'
)
YES = ("y", "yes", "true", "1")


def configure_module() -> Any:
    """aimm-configure, or None if it is not installed."""
    try:
        return importlib.import_module("aimm_configure")
    except ImportError:
        return None


def too_old(module: Any) -> bool:
    """Whether its chat() is from before 0.1.2, which added ``layer``."""
    parameters = inspect.signature(module.chat).parameters.values()
    return not any(p.name == "layer" or p.kind is p.VAR_KEYWORD for p in parameters)


class WebSocketChatUI:
    """A ChatUI that talks to the page over a web socket."""

    def __init__(
        self: "WebSocketChatUI", websocket: WebSocket, watch: List[Path] | None = None
    ) -> None:
        self.websocket = websocket
        # files whose change the page is told about (config_saved)
        self.watch = list(watch or [])
        self._stamp = self._stamps()
        # whether a watched file changed during the chat, and whether the user ended it
        self.changed = False
        self.cancelled = False

    def _stamps(self: "WebSocketChatUI") -> List[int | None]:
        return [p.stat().st_mtime_ns if p.exists() else None for p in self.watch]

    def file_changed(self: "WebSocketChatUI") -> bool:
        """Whether a watched file changed since the last call."""
        stamp = self._stamps()
        if stamp == self._stamp:
            return False
        self._stamp = stamp
        self.changed = True
        return True

    async def send(self: "WebSocketChatUI", payload: Dict[str, Any]) -> None:
        """Send a message to the page, first telling it if a file changed.

        Raises EOFError if the page is gone.
        """
        try:
            if self.file_changed():
                await self.websocket.send_json({"type": "config_saved"})
            await self.websocket.send_json(payload)
        except (RuntimeError, WebSocketDisconnect) as e:
            raise EOFError("The page was closed.") from e

    async def _answer(self: "WebSocketChatUI") -> Any:
        """The value of the user's next answer; EOFError if the user ended the chat."""
        while True:
            try:
                message = await self.websocket.receive_json()
            except (RuntimeError, WebSocketDisconnect) as e:
                raise EOFError("The page was closed.") from e
            if not isinstance(message, dict):
                continue
            if message.get("type") in ("cancel", "close"):
                self.cancelled = True
                raise EOFError("The user ended the chat.")
            if message.get("type") == "answer":
                return message.get("value")

    async def say(self: "WebSocketChatUI", text: str, kind: str = "info") -> None:
        await self.send(
            {"type": "message", "kind": kind, "text": text, "markdown": kind == "assistant"}
        )

    async def ask(self: "WebSocketChatUI", prompt: str) -> str:
        await self.send({"type": "prompt", "prompt_type": "text", "prompt": prompt})
        value = await self._answer()
        return "" if value is None else str(value)

    async def confirm(self: "WebSocketChatUI", prompt: str) -> bool:
        await self.send({"type": "prompt", "prompt_type": "confirm", "prompt": prompt})
        value = await self._answer()
        return value if isinstance(value, bool) else str(value).strip().lower() in YES


async def run_chat(
    websocket: WebSocket,
    file: Path,
    base: Path | None,
    logger: Logger | None = None,
    saved: Callable[[], Awaitable[None]] | None = None,
    layer: bool = False,
) -> None:
    """Run the configure chat on ``file`` (over ``base``) with the page, until it ends.

    ``saved`` is called when the chat saved something.
    """
    ui = WebSocketChatUI(websocket, [file] if base is None else [file, base])
    module = configure_module()
    done: Dict[str, Any] = {"type": "done", "exit_code": 0, "saved": False, "cancelled": False}
    try:
        if module is None or too_old(module):
            await ui.say(INSTALL_HINT if module is None else UPDATE_HINT, "error")
            done["exit_code"] = 1
        else:
            options: Dict[str, Any] = {"base": base, "logger": logger}
            if layer:
                options["layer"] = True
            done["saved"] = bool(await module.chat(file, ui, **options))
    except EOFError:
        done["cancelled"] = True
    except Exception as e:
        if logger is not None:
            logger.exception("The configure chat failed")
        try:
            await ui.say(f"The configure chat failed: {e}", "error")
        except EOFError:
            pass
        done["exit_code"] = 1
    done["cancelled"] = done["cancelled"] or ui.cancelled
    if ui.file_changed() or ui.changed or done["saved"]:
        done["saved"] = True
        if saved is not None:
            await saved()
    try:
        await ui.send(done)
    except EOFError:
        pass
