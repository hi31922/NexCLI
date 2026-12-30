"""Command-line entry point for NexCLI."""

import os
import sys

from .app import Application
from .desktop import provider_search_path


def main():
    os.environ["PATH"] = provider_search_path()
    return Application().run(sys.argv)


if __name__ == "__main__":
    sys.exit(main())
