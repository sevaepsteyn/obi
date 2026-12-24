"""Moved to :mod:`obi.core.netcontext` (feature 154), which the watcher and MCP use too."""

from obi.core.netcontext import MAX_CONTEXT_BYTES, ContextLoad, load_context

__all__ = ["MAX_CONTEXT_BYTES", "ContextLoad", "load_context"]
