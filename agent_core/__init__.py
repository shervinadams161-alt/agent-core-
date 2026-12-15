"""SELF Agent Core — the runtime foundation for registerable, permissioned agents.

The package is intentionally independent of any AI model provider: every
boundary (persistence, tools, permissions, observability, runtime) is a typed
Protocol supplied through dependency injection by :mod:`agent_core.bootstrap`.
"""

__version__ = "0.1.0"
