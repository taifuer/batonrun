"""Registry for supported CLI agent adapters."""
from __future__ import annotations

from batonrun.adapters.agy import AgyAdapter
from batonrun.adapters.base import BaseAdapter
from batonrun.adapters.claude import ClaudeAdapter
from batonrun.adapters.codex import CodexAdapter
from batonrun.adapters.opencode import OpenCodeAdapter


SUPPORTED_AGENTS = ("codex", "agy", "claude", "opencode")

_ADAPTER_CLASSES: dict[str, type[BaseAdapter]] = {
    "codex": CodexAdapter,
    "agy": AgyAdapter,
    "claude": ClaudeAdapter,
    "opencode": OpenCodeAdapter,
}


def canonical_agent(name: str) -> str:
    key = name.strip().lower()
    aliases = {
        "antigravity": "agy",
        "claude-code": "claude",
        "claudecode": "claude",
        "codex-cli": "codex",
    }
    return aliases.get(key, key)


def get_adapter(name: str) -> BaseAdapter:
    key = canonical_agent(name)
    cls = _ADAPTER_CLASSES.get(key)
    if cls is None:
        raise ValueError(
            f"Unsupported agent '{name}'. Supported agents: {', '.join(SUPPORTED_AGENTS)}"
        )
    return cls()


def all_adapters() -> list[BaseAdapter]:
    return [cls() for cls in _ADAPTER_CLASSES.values()]
