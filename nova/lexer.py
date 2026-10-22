"""Hand-written lexer for Nova."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, List

from .diagnostics import NovaError

KEYWORDS = {
    "var",
    "int",
    "float",
    "bool",
    "string",
    "error",
    "true",
    "false",
    "nil",
    "print",
    "if",
    "else",
    "while",
    "for",
    "break",
    "continue",
    "and",
    "or",
    "not",
    "func",
    "return",
    "void",
    "package",
    "import",
    "public",
    "as",
    "extern",
    "owned",
}

TWO_CHAR_OPS = {"==", "!=", "<=", ">=", "&&", "||", "->"}
ONE_CHAR_OPS = set("+-*/%=<>!(){}[],:;.")

ESCAPES = {
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "\\": "\\",
    '"': '"',
    "0": "\0",
}


@dataclass
class Token:
    kind: str
    value: Any
    line: int
    col: int
    length: int = 1

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"Token({self.kind!r}, {self.value!r}, {self.line}:{self.col})"


class Lexer:
    def __init__(self, source: str, path: str = "<input>") -> None:
        self.source = source
        self.path = path
        self.pos = 0
        self.line = 1
        self.col = 1
        self.tokens: List[Token] = []

    # -- helpers -----------------------------------------------------------
    def error(self, message: str, line: int | None = None, col: int | None = None,
              length: int = 1) -> None:
        raise NovaError(
            message,
            path=self.path,
            line=self.line if line is None else line,
            col=self.col if col is None else col,
            length=length,
        )

    def peek(self, offset: int = 0) -> str:
        index = self.pos + offset
        if index >= len(self.source):
            return ""
        return self.source[index]

    def advance(self, count: int = 1) -> None:
        for _ in range(count):
            if self.pos >= len(self.source):
                return
            ch = self.source[self.pos]
            if ch == "\n":
                self.line += 1
                self.col = 1
            else:
                self.col += 1
            self.pos += 1

    def add(self, kind: str, value: Any, line: int, col: int, length: int) -> None:
        self.tokens.append(Token(kind, value, line, col, length))

    # -- scanner -----------------------------------------------------------
    def tokenize(self) -> List[Token]:
        while self.pos < len(self.source):
            ch = self.peek()

            if ch in " \t\r\n":
                self.advance()
                continue

            if ch == "/" and self.peek(1) == "/":
                while self.peek() not in ("", "\n"):
                    self.advance()
                continue

            if ch == "/" and self.peek(1) == "*":
                start_line, start_col = self.line, self.col
                self.advance(2)
                while not (self.peek() == "*" and self.peek(1) == "/"):
                    if self.peek() == "":
                        self.error("unterminated block comment", start_line, start_col, 2)
                    self.advance()
                self.advance(2)
                continue

            if ch.isdigit():
                self.number()
                continue

            if ch.isalpha() or ch == "_":
                self.identifier()
                continue

            if ch == '"':
                self.string()
                continue

            if ch == "`" and self.peek(1) == "`":
                self.raw_string()
                continue

            two = self.source[self.pos:self.pos + 2]
            if two in TWO_CHAR_OPS:
                self.add(two, two, self.line, self.col, 2)
                self.advance(2)
                continue

            if ch in ONE_CHAR_OPS:
                self.add(ch, ch, self.line, self.col, 1)
                self.advance()
                continue

            self.error(f"unexpected character {ch!r}")

        self.tokens.append(Token("eof", None, self.line, self.col, 0))
        return self.tokens

    def identifier(self) -> None:
        line, col = self.line, self.col
        start = self.pos
        while self.peek().isalnum() or self.peek() == "_":
            self.advance()
        text = self.source[start:self.pos]
        kind = text if text in KEYWORDS else "ident"
        self.add(kind, text, line, col, len(text))

    def number(self) -> None:
        line, col = self.line, self.col
        start = self.pos

        while self.peek().isdigit():
            self.advance()

        is_float = False
        if self.peek() == "." and self.peek(1).isdigit():
            is_float = True
            self.advance()
            while self.peek().isdigit():
                self.advance()

        if self.peek() in ("e", "E") and self.peek() != "":
            is_float = True
            self.advance()
            if self.peek() in ("+", "-"):
                self.advance()
            if not self.peek().isdigit():
                self.error("malformed float exponent", line, col, self.pos - start)
            while self.peek().isdigit():
                self.advance()

        text = self.source[start:self.pos]
        value = float(text) if is_float else int(text)
        self.add("float_lit" if is_float else "int_lit", value, line, col, len(text))

    def string(self) -> None:
        line, col = self.line, self.col
        self.advance()  # opening quote
        chars: List[str] = []

        while True:
            ch = self.peek()
            if ch == "":
                self.error("unterminated string literal", line, col, 1)
            if ch == "\n":
                self.error("unterminated string literal (strings cannot span lines)", line, col, 1)
            if ch == '"':
                self.advance()
                break
            if ch == "\\":
                self.advance()
                esc = self.peek()
                if esc not in ESCAPES:
                    self.error(f"unknown escape sequence '\\{esc}'", self.line, self.col - 1, 2)
                chars.append(ESCAPES[esc])
                self.advance()
                continue
            chars.append(ch)
            self.advance()

        self.add("string_lit", "".join(chars), line, col, self.col - col)

    def raw_string(self) -> None:
        """Scan a raw string delimited by a pair of backticks.

        Raw strings preserve every character between their delimiters, including
        backslashes, quotes, and newlines. A single backtick is ordinary text;
        two consecutive backticks close the literal.
        """
        line, col = self.line, self.col
        self.advance(2)  # opening ``
        chars: List[str] = []

        while True:
            if self.peek() == "":
                self.error("unterminated raw string literal", line, col, 2)
            if self.peek() == "`" and self.peek(1) == "`":
                self.advance(2)
                break
            chars.append(self.peek())
            self.advance()

        self.add("string_lit", "".join(chars), line, col, self.col - col)


def tokenize(source: str, path: str = "<input>") -> List[Token]:
    return Lexer(source, path).tokenize()
