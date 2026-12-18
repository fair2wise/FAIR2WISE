"""Record a real model's replies during an ingest run and replay them offline (0.1.7, D2).

:class:`RecordingModel` wraps the host's LangChain chat model: every call is passed through and its reply appended to
a JSONL file. :class:`ReplayModel` answers the same calls from that file, with no network and no cost, so CI can check
the call count, the estimate and the stop at a limit against a real run.

A call is keyed by its first message (the page prompt, or the single prompt of a merge, snippet or fallback call) and
its turn (how many model replies the conversation already holds); page order and thread timing do not matter.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
import hashlib
import json
from pathlib import Path
import threading
from typing import Any


def _messages(value: object) -> list[Any]:
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        from langchain_core.messages import HumanMessage

        return [HumanMessage(content=value)]
    messages = getattr(value, "to_messages", None)
    return list(messages()) if callable(messages) else [value]


def call_key(value: object) -> str:
    """The replay key of one model call: its first message and its turn."""
    from langchain_core.messages import AIMessage

    messages = _messages(value)
    first = str(getattr(messages[0], "content", messages[0])) if messages else ""
    turn = sum(1 for m in messages if isinstance(m, AIMessage))
    return hashlib.sha256(f"{turn}\x00{first}".encode()).hexdigest()


class RecordingModel:
    """The host's chat model, with every call's reply appended to ``path`` (JSONL); ``bind_tools`` keeps recording."""

    def __init__(self, inner: object, path: str | Path, *, _lock: threading.Lock | None = None) -> None:
        self._inner = inner
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = _lock or threading.Lock()

    def bind_tools(self, tools: object, **kwargs: Any) -> RecordingModel:  # noqa: ANN401  # Any: LangChain kwargs
        """Bind tools on the wrapped model and keep recording."""
        return RecordingModel(self._inner.bind_tools(tools, **kwargs), self.path, _lock=self._lock)  # type: ignore[attr-defined]

    def invoke(self, value: object, config: object = None, **kwargs: Any) -> Any:  # noqa: ANN401  # Any: LangChain message
        """Call the wrapped model and record the reply (a failed call is recorded as its error)."""
        from langchain_core.messages import message_to_dict

        key = call_key(value)
        first = str(getattr(_messages(value)[0], "content", ""))[:200] if _messages(value) else ""
        try:
            reply = self._inner.invoke(value, config, **kwargs)  # type: ignore[attr-defined]
        except Exception as exc:
            self._write({"key": key, "prompt_head": first, "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
            raise
        record = message_to_dict(reply) if hasattr(reply, "type") else {"type": "text", "data": str(reply)}
        self._write({"key": key, "prompt_head": first, "reply": record})
        return reply

    def _write(self, row: dict[str, Any]) -> None:
        with self._lock, self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row) + "\n")

    def __getattr__(self, name: str) -> Any:  # noqa: ANN401  # Any: whatever the wrapped model holds
        return getattr(self._inner, name)


def read_recording(path: str | Path) -> Iterator[dict[str, Any]]:
    """The rows of a recording, in call order."""
    with Path(path).open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                yield json.loads(line)


class ReplayModel:
    """Answers each call from a recording; an unrecorded call raises ``KeyError`` (the run went somewhere new).

    A recorded failure is raised again as a ``RuntimeError`` (a recorded budget stop: pass ``budget_error``).
    """

    def __init__(self, path: str | Path | Sequence[dict[str, Any]], *, model_name: str = "replay",
                 budget_error: type[BaseException] | None = None) -> None:
        rows = list(read_recording(path)) if isinstance(path, (str, Path)) else list(path)
        self.replies: dict[str, list[dict[str, Any]]] = {}
        for row in rows:
            self.replies.setdefault(str(row["key"]), []).append(row)
        self.model_name = model_name
        self.budget_error = budget_error
        self.calls = 0
        self.missing: list[str] = []
        self._lock = threading.Lock()

    def bind_tools(self, tools: object, **kwargs: Any) -> ReplayModel:  # noqa: ANN401  # Any: LangChain kwargs
        """Tools change nothing: the recorded replies already hold the tool calls."""
        return self

    def invoke(self, value: object, config: object = None, **kwargs: Any) -> Any:  # noqa: ANN401  # Any: LangChain message
        """The recorded reply of this call (the last one when the run made it more than once)."""
        from langchain_core.messages import messages_from_dict

        key = call_key(value)
        with self._lock:
            self.calls += 1
            rows = self.replies.get(key)
            if not rows:
                self.missing.append(key)
                raise KeyError(f"no recorded reply for call {key[:12]}")
            row = rows.pop(0) if len(rows) > 1 else rows[0]
        if "error" in row:
            if self.budget_error is not None and any(w in row["error"].lower() for w in ("budget", "cap", "quota")):
                raise self.budget_error(row["error"])
            raise RuntimeError(row["error"])
        reply = row["reply"]
        if reply.get("type") == "text":
            return reply["data"]
        return messages_from_dict([reply])[0]


__all__ = ("RecordingModel", "ReplayModel", "call_key", "read_recording")
