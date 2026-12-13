#!/usr/bin/python3
"""Compatibility entry point for launchers created before the NexCLI rename."""

from nexcli.__main__ import main


if __name__ == "__main__":
    raise SystemExit(main())
