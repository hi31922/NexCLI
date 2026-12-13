"""Command-line entry point for NexCLI."""

import sys

from .app import Application


def main():
    return Application().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
