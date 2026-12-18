"""Text for the frontend, which shows progress, aborts and repairs as markdown."""

import re

# What markdown would format, and what starts an HTML entity such as &amp;
_FORMATTING = re.compile(r"[\\`*_\[\]<>~&]")


def markdown_text(text: str) -> str:
    """Return the text with a backslash before what markdown would format."""
    return _FORMATTING.sub(r"\\\g<0>", text)


def markdown_code(text: str) -> str:
    """Return the text as code in markdown, also when it has backticks.

    The code is in one backtick more than the longest run in it, and has a blank
    on each side when it begins or ends with one, as markdown removes those.
    """
    ticks = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    blank = " " if text.startswith("`") or text.endswith("`") else ""
    return f"{ticks}{blank}{text}{blank}{ticks}"
