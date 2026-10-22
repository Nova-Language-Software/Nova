"""Focused tests for the Nova language server.

Run with:  python tests/test_lsp.py
"""
from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from nova.lsp import NovaLanguageServer, path_to_uri  # noqa: E402

MAIN = '''package main

// Adds two numbers.
func add(a: int, b: int) -> int {
    return a + b
}

// Entry point.
func main() -> void {
    // current total
    var value: int = 1
    print(add(value, 2))
}
'''

PROJECT_MAIN = '''package main

import "test/math"

func main() -> void {
    print(math.Add(2, 3))
}
'''

PROJECT_LIB = '''package math

// Adds two numbers.
public func Add(a: int, b: int) -> int {
    return a + b
}
'''


def find_position(text: str, needle: str, start: int = 0) -> Tuple[int, int]:
    offset = text.index(needle, start)
    line = text.count("\n", 0, offset)
    line_start = text.rfind("\n", 0, offset) + 1
    return line, offset - line_start


def check_hover_and_definition() -> None:
    with tempfile.TemporaryDirectory(prefix="nova-lsp-test-") as temporary:
        root = Path(temporary)
        (root / "nova.pro").write_text('project_name: "test/app"\n', encoding="utf-8")
        (root / "src").mkdir()
        source = root / "src" / "main.nv"
        source.write_text(MAIN, encoding="utf-8")
        uri = path_to_uri(source)

        server = NovaLanguageServer(io.BytesIO())
        server.initialize({"rootUri": path_to_uri(root)})
        server.did_open({"textDocument": {"uri": uri, "version": 1, "text": MAIN}})

        call_line, call_char = find_position(MAIN, "add", MAIN.index("print"))
        hover = server.hover({
            "textDocument": {"uri": uri},
            "position": {"line": call_line, "character": call_char},
        })
        assert hover is not None
        value = hover["contents"]["value"]
        assert "func add(a: int, b: int) -> int" in value
        assert "Adds two numbers." in value

        definition = server.definition({
            "textDocument": {"uri": uri},
            "position": {"line": call_line, "character": call_char},
        })
        assert definition is not None
        assert definition["range"]["start"] == {"line": 3, "character": 5}

        var_offset = MAIN.index("value", MAIN.index("print"))
        var_line, var_char = find_position(MAIN, "value", var_offset)
        var_hover = server.hover({
            "textDocument": {"uri": uri},
            "position": {"line": var_line, "character": var_char},
        })
        assert var_hover is not None
        assert "var value: int" in var_hover["contents"]["value"]
        assert "current total" in var_hover["contents"]["value"]

        completion = server.completion({
            "textDocument": {"uri": uri},
            "position": {"line": call_line, "character": call_char},
        })
        labels = {item["label"] for item in completion["items"]}
        assert {"add", "value", "var", "func", "int"} <= labels

        signature = server.signature_help({
            "textDocument": {"uri": uri},
            "position": {"line": call_line, "character": call_char + 4},
        })
        assert signature is not None
        assert signature["signatures"][0]["label"].startswith("func add(")


def check_project_imports() -> None:
    with tempfile.TemporaryDirectory(prefix="nova-lsp-test-") as temporary:
        root = Path(temporary)
        (root / "nova.pro").write_text('project_name: "test/app"\n', encoding="utf-8")
        (root / "src").mkdir()
        (root / "libs" / "test" / "math").mkdir(parents=True)
        source = root / "src" / "main.nv"
        library = root / "libs" / "test" / "math" / "math.nv"
        source.write_text(PROJECT_MAIN, encoding="utf-8")
        library.write_text(PROJECT_LIB, encoding="utf-8")
        uri = path_to_uri(source)

        server = NovaLanguageServer(io.BytesIO())
        server.initialize({"rootUri": path_to_uri(root)})
        server.did_open({"textDocument": {"uri": uri, "version": 1, "text": PROJECT_MAIN}})

        line, char = find_position(PROJECT_MAIN, "Add")
        hover = server.hover({
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": char},
        })
        assert hover is not None
        assert "public func Add" in hover["contents"]["value"]
        assert "Adds two numbers." in hover["contents"]["value"]

        definition = server.definition({
            "textDocument": {"uri": uri},
            "position": {"line": line, "character": char},
        })
        assert definition is not None
        assert definition["uri"] == path_to_uri(library)
        assert definition["range"]["start"] == {"line": 3, "character": 12}

        dot_line, dot_char = find_position(PROJECT_MAIN, "math.")
        completion = server.completion({
            "textDocument": {"uri": uri},
            "position": {"line": dot_line, "character": dot_char + len("math.")},
        })
        labels = {item["label"] for item in completion["items"]}
        assert labels == {"Add"}


def check_syntax_diagnostics() -> None:
    source = "package main\n\nfunc main( {\n"
    with tempfile.TemporaryDirectory(prefix="nova-lsp-test-") as temporary:
        root = Path(temporary)
        path = root / "broken.nv"
        path.write_text(source, encoding="utf-8")
        uri = path_to_uri(path)
        output = io.BytesIO()
        server = NovaLanguageServer(output)
        server.initialize({"rootUri": path_to_uri(root)})
        server.did_open({"textDocument": {"uri": uri, "version": 1, "text": source}})
        assert b"textDocument/publishDiagnostics" in output.getvalue()
        assert b'"severity":1' in output.getvalue()


def read_message(process: subprocess.Popen[bytes]) -> Dict[str, Any]:
    headers: Dict[str, str] = {}
    while True:
        line = process.stdout.readline()
        if not line:
            raise AssertionError("language server closed stdout")
        if line in (b"\r\n", b"\n"):
            break
        decoded = line.decode("ascii").strip()
        if ":" in decoded:
            key, value = decoded.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    length = int(headers["content-length"])
    return json.loads(process.stdout.read(length).decode("utf-8"))


def write_message(process: subprocess.Popen[bytes], payload: Dict[str, Any]) -> None:
    data = json.dumps(payload).encode("utf-8")
    process.stdin.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii"))
    process.stdin.write(data)
    process.stdin.flush()


def wait_for_response(process: subprocess.Popen[bytes], request_id: int) -> Dict[str, Any]:
    while True:
        message = read_message(process)
        if message.get("id") == request_id:
            return message


def check_stdio_transport() -> None:
    with tempfile.TemporaryDirectory(prefix="nova-lsp-test-") as temporary:
        root = Path(temporary)
        (root / "nova.pro").write_text('project_name: "test/app"\n', encoding="utf-8")
        (root / "src").mkdir()
        source = root / "src" / "main.nv"
        source.write_text(MAIN, encoding="utf-8")
        uri = path_to_uri(source)

        process = subprocess.Popen(
            [sys.executable, "-m", "nova", "lsp"],
            cwd=str(ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assert process.stdin is not None
        assert process.stdout is not None
        try:
            write_message(process, {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"rootUri": path_to_uri(root), "capabilities": {}},
            })
            response = wait_for_response(process, 1)
            assert response["result"]["capabilities"]["definitionProvider"] is True

            write_message(process, {
                "jsonrpc": "2.0",
                "method": "initialized",
                "params": {},
            })
            write_message(process, {
                "jsonrpc": "2.0",
                "method": "textDocument/didOpen",
                "params": {
                    "textDocument": {
                        "uri": uri,
                        "languageId": "nova",
                        "version": 1,
                        "text": MAIN,
                    }
                },
            })
            line, char = find_position(MAIN, "add", MAIN.index("print"))
            write_message(process, {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "textDocument/hover",
                "params": {
                    "textDocument": {"uri": uri},
                    "position": {"line": line, "character": char},
                },
            })
            response = wait_for_response(process, 2)
            assert "Adds two numbers." in response["result"]["contents"]["value"]

            write_message(process, {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "shutdown",
                "params": {},
            })
            wait_for_response(process, 3)
            write_message(process, {
                "jsonrpc": "2.0",
                "method": "exit",
                "params": {},
            })
            assert process.wait(timeout=10) == 0
        finally:
            if process.poll() is None:
                process.kill()


def main() -> int:
    tests = [
        ("hover_definition_variables", check_hover_and_definition),
        ("project_imports", check_project_imports),
        ("syntax_diagnostics", check_syntax_diagnostics),
        ("stdio_transport", check_stdio_transport),
    ]
    failures = 0
    for name, test in tests:
        try:
            test()
            print(f"  PASS  {name}")
        except Exception as exc:  # noqa: BLE001 - test harness
            failures += 1
            print(f"  FAIL  {name}: {type(exc).__name__}: {exc}")
    print(f"{len(tests) - failures}/{len(tests)} LSP tests passed")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
