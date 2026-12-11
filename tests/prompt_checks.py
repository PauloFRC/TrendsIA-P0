"""Checks for the diff block that the chat messages must wrap the diff in."""

import re
from typing import Final

_OPEN: Final[re.Pattern[str]] = re.compile(r"<diff-([0-9a-f]{16})>\n")


def assert_wrapped(message: str, diff: str) -> None:
    """Assert `message` starts with `diff` wrapped once in this request's markers."""
    match = _OPEN.match(message)
    assert match is not None, message
    token = match.group(1)
    begin, end = f"<diff-{token}>", f"</diff-{token}>"
    newline = "" if diff.endswith("\n") else "\n"
    assert message.startswith(f"{begin}\n{diff}{newline}{end}\n\n")
    assert message.count(begin) == 1
    assert message.count(end) == 1
