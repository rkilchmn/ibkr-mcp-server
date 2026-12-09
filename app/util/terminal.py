"""Terminal link helpers."""

import sys


def terminal_link(url: str) -> str:
    """Return a string that renders as a clickable link in terminals.

    Uses the OSC 8 hyperlink escape sequence when stdout is a TTY;
    otherwise returns the plain URL.
    """
    if sys.stdout.isatty():
        return f"\x1b]8;;{url}\x1b\\{url}\x1b]8;;\x1b\\"
    return url
