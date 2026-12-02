"""
Guard against a model that TYPES a tool call instead of making one.

Seen with gpt-5.4 on a routine route question: the answer began with

    <function_calls>
    <invoke name="multi_tool_use.parallel"> ... </invoke>
    </function_calls>
    The tram is your best bet right now. ...

No tool ran — the markup was plain answer text — and what followed was an
invented route. The widget showed all of it.

A tool call is never a legitimate way for an answer to START, so the guard
holds back the first few characters of the visible answer, and when they are
tool-call markup it reports a leak: the caller drops that pass (nothing of it
was sent) and runs the turn again.

No dependencies beyond the standard library, so it can be imported anywhere.
"""

from __future__ import annotations

import re

# How an answer starts when it is really a typed-out tool call.
_LEAK_START_RE = re.compile(
    r"""^\s*(?:```[a-z]*\s*)?(?:
          <\s*/?\s*(?:function_calls|invoke|tool_call|tool_calls|tool_use)\b
        | [\[{]\s*\{?\s*"(?:recipient_name|tool_uses)"
        | (?:to\s*=\s*)?(?:functions|multi_tool_use)\.[a-z_]+
    )""",
    re.IGNORECASE | re.VERBOSE,
)

# Enough characters to recognise any of the openings above.
_HOLD_CHARS = 32

# Appended to the question for the one retry.
TOOL_CALL_RETRY_NOTE = (
    "(System note: call tools through the tool-calling interface only. Never write a "
    "tool call, function name or its arguments as text in your answer.)"
)


def looks_like_leaked_tool_call(text: str) -> bool:
    """True when `text` opens with tool-call markup instead of an answer."""
    return bool(text) and bool(_LEAK_START_RE.match(text))


def tool_leak_apology(language=None) -> str:
    """What the user sees if the retry leaks too (never the raw markup)."""
    if (language or "").lower().startswith("de"):
        return "Entschuldigung, das konnte ich gerade nicht nachschlagen. Bitte versuch es noch einmal."
    return "Sorry, I couldn't look that up just now. Please try again."


class ToolCallLeakGuard:
    """Streaming filter over the visible answer text.

    feed() returns the text that may go to the client: nothing while the
    opening is still being judged, then everything unchanged. Once `leaked`
    is True the pass is to be discarded.
    """

    def __init__(self) -> None:
        self._buf = ""
        self._decided = False
        self.leaked = False

    def feed(self, text: str) -> str:
        if self.leaked or not text:
            return ""
        if self._decided:
            return text
        self._buf += text
        if len(self._buf.lstrip()) < _HOLD_CHARS:
            return ""
        return self._decide()

    def flush(self) -> str:
        """End of stream: judge whatever short text is still held."""
        if self.leaked or self._decided:
            return ""
        return self._decide()

    def _decide(self) -> str:
        self._decided = True
        if looks_like_leaked_tool_call(self._buf):
            self.leaked = True
            self._buf = ""
            return ""
        out, self._buf = self._buf, ""
        return out
