"""Error reporting with source locations and code frames."""
from __future__ import annotations

from typing import Optional


class NovaError(Exception):
    """A user-facing compiler error (lexer, parser or type checker)."""

    def __init__(
        self,
        message: str,
        path: Optional[str] = None,
        line: Optional[int] = None,
        col: Optional[int] = None,
        length: int = 1,
        note: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.path = path
        self.line = line
        self.col = col
        self.length = max(1, length)
        self.note = note

    def render(self, source: Optional[str] = None) -> str:
        out = [f"error: {self.message}"]

        location = self.path or "<input>"
        if self.line is not None:
            location += f":{self.line}:{self.col or 1}"
        if self.path or self.line is not None:
            out.append(f"  --> {location}")

        if source and self.line is not None:
            lines = source.splitlines()
            if 1 <= self.line <= len(lines):
                text = lines[self.line - 1]
                gutter = " " * len(str(self.line))
                out.append(f"{gutter} |")
                out.append(f"{self.line} | {text}")
                if self.col is not None:
                    caret = " " * (self.col - 1) + "^" * self.length
                    out.append(f"{gutter} | {caret}")

        if self.note:
            out.append(f"  note: {self.note}")
        return "\n".join(out)


class ToolchainError(Exception):
    """Raised when the native toolchain (clang/linker) is missing or fails."""
