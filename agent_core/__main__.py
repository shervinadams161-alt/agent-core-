"""Allow ``python -m agent_core``."""

from .api.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
