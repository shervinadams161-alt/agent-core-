"""Opt-in real Gemini API integration tests (Group 2; never run in CI).

These tests call the **real** Google Gemini API through Google AI Studio and
therefore consume tokens.  They run only when BOTH conditions hold:

1. ``GEMINI_API_KEY`` is set to a real key, and
2. ``AGENT_CORE_REAL_GEMINI_TESTS=1`` is explicitly set (opt-in).

The API key alone never triggers real requests: the standard test suite (and
CI) keeps every test here **skipped**.  Run them manually with the dedicated
command::

    GEMINI_API_KEY=... AGENT_CORE_REAL_GEMINI_TESTS=1 \\
        .venv/bin/python -m pytest tests/integration/real_gemini -v

Output never prints, logs, or persists the key; test assertions only check
for its absence.
"""
