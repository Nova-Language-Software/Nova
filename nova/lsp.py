"""Language Server Protocol support for Nova.

The server is intentionally dependency-free: it speaks JSON-RPC over stdin/stdout
and reuses the normal Nova lexer/parser.  The project loader is not used for the
editor index because it stops at the first error; the LSP keeps per-file syntax
trees so one broken file does not disable completion and navigation everywhere.
"""
from __future__ import annotations

import json
import os
import re
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import unquote, urlsplit

from . import __version__
from . import ast_nodes as ast
from .diagnostics import NovaError
from .lexer import tokenize
from .parser import parse
from .project import (
    CONFIG_NAME,
    LIBS_DIR,
    SRC_DIR,
    ProjectConfig,
    find_project_root,
    load_config,
)

# LSP enums used here.  Keeping the numeric values local avoids an extra
# dependency just for three constants.
COMPLETION_FUNCTION = 3
COMPLETION_VARIABLE = 6
COMPLETION_MODULE = 9
COMPLETION_KEYWORD = 14

SYMBOL_FUNCTION = 12
SYMBOL_VARIABLE = 13

DIAGNOSTIC_ERROR = 1

KEYWORDS = [
    "package",
    "import",
    "as",
    "func",
    "public",
    "extern",
    "owned",
    "var",
    "return",
    "if",
    "else",
    "while",
    "for",
    "break",
    "continue",
    "print",
    "void",
    "int",
    "float",
    "bool",
    "string",
    "error",
    "true",
    "false",
    "nil",
    "and",
    "or",
    "not",
    "len",
    "type",
    "any",
    "gc",
    "errors",
]

_MISSING = object()


# --------------------------------------------------------------------- paths


def _path_key(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path.absolute()))


def path_to_uri(path: Path) -> str:
    try:
        return path.resolve().as_uri()
    except (OSError, ValueError):
        return path.absolute().as_uri()


def uri_to_path(uri: str) -> Optional[Path]:
    split = urlsplit(uri)
    if split.scheme not in ("", "file"):
        return None
    path = unquote(split.path)
    if os.name == "nt":
        if split.netloc and split.netloc not in ("", "localhost"):
            path = f"//{split.netloc}{path}"
        elif re.match(r"^/[A-Za-z]:", path):
            path = path[1:]
    try:
        return Path(path)
    except (OSError, ValueError):
        return None


def _within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig")


# -------------------------------------------------------------- text helpers


def _split_lines(text: str) -> List[str]:
    """Split like an editor does, preserving a trailing empty line."""
    lines = text.split("\n")
    return [line[:-1] if line.endswith("\r") else line for line in lines]


def _line_text(lines: Sequence[str], index: int) -> str:
    if 0 <= index < len(lines):
        return lines[index]
    return ""


def _utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _py_index_at_utf16(text: str, units: int) -> int:
    if units <= 0:
        return 0
    consumed = 0
    for index, char in enumerate(text):
        if consumed >= units:
            return index
        consumed += _utf16_len(char)
    return len(text)


def _lsp_position(lines: Sequence[str], line1: int, col1: int) -> Tuple[int, int]:
    line0 = max(0, line1 - 1)
    text = _line_text(lines, line0)
    py_col = max(0, min(len(text), col1 - 1))
    return line0, _utf16_len(text[:py_col])


def _nova_range(lines: Sequence[str], line1: int, col1: int, length: int = 1) -> Dict[str, Any]:
    line0, start_char = _lsp_position(lines, line1, col1)
    text = _line_text(lines, line0)
    py_col = max(0, min(len(text), col1 - 1))
    slice_text = text[py_col:py_col + max(1, length)]
    end_char = start_char + _utf16_len(slice_text)
    if end_char <= start_char:
        end_char = start_char + 1
    return {
        "start": {"line": line0, "character": start_char},
        "end": {"line": line0, "character": end_char},
    }


def _position_to_py(lines: Sequence[str], line0: int, char0: int) -> Tuple[int, int]:
    text = _line_text(lines, line0)
    return line0, _py_index_at_utf16(text, char0)


def _position_in_range(line0: int, char0: int, place: Dict[str, Any]) -> bool:
    start = place.get("start", {})
    end = place.get("end", {})
    start_line = int(start.get("line", 0))
    end_line = int(end.get("line", 0))
    if line0 < start_line or line0 > end_line:
        return False
    start_char = int(start.get("character", 0))
    end_char = int(end.get("character", 0))
    if line0 == start_line and char0 < start_char:
        return False
    if line0 == end_line and char0 > end_char:
        return False
    return True


def _nova_name_position(lines: Sequence[str], line1: int, name: str,
                         start: int = 0) -> Tuple[int, int]:
    """Fallback when an AST node was built without a name position."""
    text = _line_text(lines, max(0, line1 - 1))
    position = text.find(name, start)
    if position < 0:
        return max(1, line1), 1
    return max(1, line1), position + 1


# --------------------------------------------------------------- comments


def _clean_comment_line(value: str) -> str:
    text = value.strip()
    if text == "*/":
        return ""
    if text.startswith("//"):
        text = text[2:]
    elif text.startswith("/*"):
        text = text[2:]
    elif text.startswith("*"):
        text = text[1:]
    if text.endswith("*/"):
        text = text[:-2]
    return text.strip()


def _is_comment_line(value: str) -> bool:
    stripped = value.strip()
    return (
        stripped.startswith("//")
        or stripped.startswith("/*")
        or stripped.startswith("*")
        or stripped.endswith("*/")
    )


def _leading_comment(lines: Sequence[str], line1: int) -> str:
    if line1 <= 1:
        return ""
    index = line1 - 2
    collected: List[str] = []
    while index >= 0:
        value = _line_text(lines, index)
        stripped = value.strip()
        if not stripped:
            index -= 1
            continue
        if not _is_comment_line(stripped):
            break
        collected.append(stripped)
        index -= 1
    if not collected:
        return ""
    cleaned = [_clean_comment_line(item) for item in reversed(collected)]
    return "\n".join(cleaned).strip()


def _trailing_comment(lines: Sequence[str], line1: int) -> str:
    value = _line_text(lines, max(0, line1 - 1))
    in_string = False
    in_raw_string = False
    escaped = False
    index = 0
    while index < len(value):
        char = value[index]
        next_char = value[index + 1] if index + 1 < len(value) else ""
        if in_raw_string:
            if char == "`" and next_char == "`":
                in_raw_string = False
                index += 2
                continue
            index += 1
            continue
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        else:
            if char == '"':
                in_string = True
            elif char == "`" and next_char == "`":
                in_raw_string = True
                index += 2
                continue
            elif char == "/" and index + 1 < len(value) and value[index + 1] == "/":
                return value[index + 2:].strip()
        index += 1
    return ""


def _doc_for(lines: Sequence[str], line1: int, trailing: bool = True) -> str:
    leading = _leading_comment(lines, line1)
    if leading:
        return leading
    if trailing:
        return _trailing_comment(lines, line1)
    return ""


# ------------------------------------------------------------------- model


@dataclass
class Document:
    uri: str
    path: Path
    text: str
    version: int = 0

    @property
    def lines(self) -> List[str]:
        return _split_lines(self.text)


@dataclass
class VariableInfo:
    name: str = ""
    type_name: str = ""
    kind: str = "local"  # "param" | "local"
    path: Path = Path()
    uri: str = ""
    line: int = 1
    col: int = 1
    name_range: Dict[str, Any] = field(default_factory=dict)
    doc: str = ""
    function_name: str = ""

    @property
    def signature(self) -> str:
        if self.kind == "param":
            return f"{self.name}: {self.type_name}"
        return f"var {self.name}: {self.type_name}"


@dataclass
class FunctionInfo:
    name: str = ""
    path: Path = Path()
    uri: str = ""
    name_line: int = 1
    name_col: int = 1
    decl_line: int = 1
    name_range: Dict[str, Any] = field(default_factory=dict)
    params: List[VariableInfo] = field(default_factory=list)
    return_types: List[str] = field(default_factory=list)
    public: bool = False
    external: bool = False
    owned: bool = False
    c_name: str = ""
    package_name: str = ""
    package_dir_key: str = ""
    doc: str = ""
    body_end_line: int = 0
    decl: Any = None
    variables: List[VariableInfo] = field(default_factory=list)

    @property
    def signature(self) -> str:
        prefix = ""
        if self.public:
            prefix += "public "
        if self.external:
            prefix += "extern "
        params = ", ".join(f"{param.name}: {param.type_name}" for param in self.params)
        if self.owned and self.return_types:
            returns = "owned " + ", ".join(self.return_types)
        else:
            returns = ", ".join(self.return_types) if self.return_types else "void"
        return f"{prefix}func {self.name}({params}) -> {returns}"


@dataclass
class ImportInfo:
    alias: str = ""
    path: str = ""
    target_dir: Path = Path()
    target_dir_key: str = ""
    package_name: str = ""


@dataclass
class Reference:
    name: str = ""
    kind: str = "var"  # "var" | "call"
    line: int = 1
    col: int = 1
    length: int = 1
    place: Dict[str, Any] = field(default_factory=dict)
    target: Optional[Any] = None


@dataclass
class FileInfo:
    path: Path
    uri: str
    text: str
    lines: List[str]
    program: Optional[ast.Program] = None
    error: Optional[NovaError] = None
    package: str = ""
    dir_key: str = ""
    imports: Dict[str, ImportInfo] = field(default_factory=dict)
    functions: List[FunctionInfo] = field(default_factory=list)
    variables: List[VariableInfo] = field(default_factory=list)
    references: List[Reference] = field(default_factory=list)


class WorkspaceIndex:
    """A lightweight, error-tolerant index of one Nova project."""

    def __init__(self, root: Path, config: Optional[ProjectConfig],
                 texts: Iterable[Tuple[Path, str]]) -> None:
        self.root = root
        self.config = config
        self.files: Dict[str, FileInfo] = {}
        self.package_names: Dict[str, str] = {}
        self.package_functions: Dict[str, Dict[str, FunctionInfo]] = {}
        self._parse_files(texts)
        self._build_functions()
        self._build_imports()
        self._build_references()

    # -- parsing -----------------------------------------------------------
    def _parse_files(self, texts: Iterable[Tuple[Path, str]]) -> None:
        for raw_path, text in texts:
            path = raw_path.resolve()
            key = _path_key(path)
            lines = _split_lines(text)
            program: Optional[ast.Program] = None
            error: Optional[NovaError] = None
            try:
                program = parse(tokenize(text, str(path)), str(path))
            except NovaError as exc:
                error = exc
            package = program.package if program is not None else ""
            file = FileInfo(
                path=path,
                uri=path_to_uri(path),
                text=text,
                lines=lines,
                program=program,
                error=error,
                package=package,
                dir_key=_path_key(path.parent),
            )
            self.files[key] = file
            if package:
                self.package_names.setdefault(file.dir_key, package)

    # -- declarations ------------------------------------------------------
    def _build_functions(self) -> None:
        for file in self.files.values():
            if file.program is None:
                continue
            for statement in file.program.statements:
                if not isinstance(statement, ast.FuncDecl):
                    continue
                line = statement.name_line or statement.line
                col = statement.name_col
                if not col:
                    line, col = _nova_name_position(file.lines, line, statement.name)
                name_range = _nova_range(file.lines, line, col, len(statement.name))
                body_end = 0
                if statement.body is not None:
                    body_end = _find_block_end(file.lines, statement.body.line)
                function = FunctionInfo(
                    name=statement.name,
                    path=file.path,
                    uri=file.uri,
                    name_line=line,
                    name_col=col,
                    decl_line=statement.line,
                    name_range=name_range,
                    return_types=list(statement.return_types),
                    public=statement.public,
                    external=statement.external,
                    owned=getattr(statement, "owned", False),
                    c_name=statement.c_name,
                    package_name=file.package,
                    package_dir_key=file.dir_key,
                    doc=_doc_for(file.lines, line),
                    body_end_line=body_end,
                    decl=statement,
                )
                for param in statement.params:
                    param_line = param.line or line
                    param_col = param.col
                    if not param_col:
                        param_line, param_col = _nova_name_position(
                            file.lines, param_line, param.name
                        )
                    variable = VariableInfo(
                        name=param.name,
                        type_name=param.type_name,
                        kind="param",
                        path=file.path,
                        uri=file.uri,
                        line=param_line,
                        col=param_col,
                        name_range=_nova_range(
                            file.lines, param_line, param_col, len(param.name)
                        ),
                        doc=_trailing_comment(file.lines, param_line),
                        function_name=function.name,
                    )
                    function.params.append(variable)
                    function.variables.append(variable)
                    file.variables.append(variable)
                file.functions.append(function)
                self.package_functions.setdefault(file.dir_key, {}).setdefault(
                    function.name, function
                )

    # -- imports -----------------------------------------------------------
    def _build_imports(self) -> None:
        for file in self.files.values():
            if file.program is None:
                continue
            for declaration in file.program.imports:
                target = self._import_target(file.path, declaration.path)
                target_key = _path_key(target)
                package_name = self.package_names.get(target_key, "")
                if not package_name:
                    package_name = declaration.path.rstrip("/").split("/")[-1]
                alias = declaration.alias or package_name
                file.imports[alias] = ImportInfo(
                    alias=alias,
                    path=declaration.path,
                    target_dir=target,
                    target_dir_key=target_key,
                    package_name=package_name,
                )

    def _import_target(self, source: Path, import_path: str) -> Path:
        if self.config is not None:
            prefix = self.config.project_name
            if import_path == prefix:
                return (self.root / SRC_DIR).resolve()
            if import_path.startswith(prefix + "/"):
                relative = import_path[len(prefix) + 1:]
                return (self.root / SRC_DIR / relative).resolve()
        return (self.root / LIBS_DIR / import_path).resolve()

    # -- references and local variables -----------------------------------
    def _build_references(self) -> None:
        for file in self.files.values():
            for function in file.functions:
                if function.decl is None or function.decl.body is None:
                    continue
                scopes: List[Dict[str, VariableInfo]] = [{}]
                for param in function.params:
                    scopes[0][param.name] = param
                self._walk_statement(
                    function.decl.body, scopes, file, function
                )

    def _walk_statement(self, node: Any, scopes: List[Dict[str, VariableInfo]],
                        file: FileInfo, function: FunctionInfo) -> None:
        if node is None:
            return
        if isinstance(node, ast.Block):
            scopes.append({})
            try:
                for statement in node.statements:
                    self._walk_statement(statement, scopes, file, function)
            finally:
                scopes.pop()
            return
        if isinstance(node, ast.VarDecl):
            self._walk_expression(node.init, scopes, file, function)
            line = node.name_line or node.line
            col = node.name_col
            if not col:
                line, col = _nova_name_position(file.lines, line, node.name)
            self._define_variable(
                file, function, scopes, node.name, node.type_name,
                line, col, "local",
            )
            return
        if isinstance(node, ast.VarDeclMulti):
            self._walk_expression(node.init, scopes, file, function)
            for binding in node.bindings:
                line = binding.line or node.line
                col = binding.col
                if not col:
                    line, col = _nova_name_position(file.lines, line, binding.name)
                self._define_variable(
                    file, function, scopes, binding.name, binding.type_name,
                    line, col, "local",
                )
            return
        if isinstance(node, ast.Assign):
            target = self._resolve_variable(scopes, node.name)
            self._add_reference(file, node.line, node.col, node.name, "var", target)
            self._walk_expression(node.value, scopes, file, function)
            return
        if isinstance(node, ast.PrintStmt):
            for argument in node.args:
                self._walk_expression(argument, scopes, file, function)
            return
        if isinstance(node, ast.ExprStmt):
            self._walk_expression(node.expr, scopes, file, function)
            return
        if isinstance(node, ast.ReturnStmt):
            for value in node.values:
                self._walk_expression(value, scopes, file, function)
            return
        if isinstance(node, ast.IfStmt):
            self._walk_expression(node.condition, scopes, file, function)
            self._walk_statement(node.then_branch, scopes, file, function)
            if node.else_branch is not None:
                self._walk_statement(node.else_branch, scopes, file, function)
            return
        if isinstance(node, ast.WhileStmt):
            self._walk_expression(node.condition, scopes, file, function)
            self._walk_statement(node.body, scopes, file, function)
            return
        if isinstance(node, ast.ForStmt):
            scopes.append({})
            try:
                if node.init is not None:
                    self._walk_statement(node.init, scopes, file, function)
                if node.condition is not None:
                    self._walk_expression(node.condition, scopes, file, function)
                if node.increment is not None:
                    self._walk_statement(node.increment, scopes, file, function)
                self._walk_statement(node.body, scopes, file, function)
            finally:
                scopes.pop()
            return

    def _walk_expression(self, node: Any, scopes: List[Dict[str, VariableInfo]],
                         file: FileInfo, function: FunctionInfo) -> None:
        if node is None:
            return
        if isinstance(node, ast.Var):
            target = self._resolve_variable(scopes, node.name)
            self._add_reference(file, node.line, node.col, node.name, "var", target)
            return
        if isinstance(node, ast.Call):
            target = self._resolve_call(file, node)
            line = node.name_line or node.line
            col = node.name_col
            if not col:
                line, col = _nova_name_position(file.lines, line, node.name)
            self._add_reference(file, line, col, node.name, "call", target)
            for argument in node.args:
                self._walk_expression(argument, scopes, file, function)
            return
        if isinstance(node, ast.Unary):
            self._walk_expression(node.operand, scopes, file, function)
            return
        if isinstance(node, ast.TypeAssert):
            self._walk_expression(node.target, scopes, file, function)
            return
        if isinstance(node, ast.Binary):
            self._walk_expression(node.left, scopes, file, function)
            self._walk_expression(node.right, scopes, file, function)
            return

    def _define_variable(self, file: FileInfo, function: FunctionInfo,
                         scopes: List[Dict[str, VariableInfo]], name: str,
                         type_name: str, line: int, col: int, kind: str) -> None:
        doc = _doc_for(file.lines, line, trailing=(kind == "param"))
        variable = VariableInfo(
            name=name,
            type_name=type_name,
            kind=kind,
            path=file.path,
            uri=file.uri,
            line=line,
            col=col,
            name_range=_nova_range(file.lines, line, col, len(name)),
            doc=doc,
            function_name=function.name,
        )
        function.variables.append(variable)
        file.variables.append(variable)
        scopes[-1][name] = variable

    @staticmethod
    def _resolve_variable(scopes: Sequence[Dict[str, VariableInfo]],
                          name: str) -> Optional[VariableInfo]:
        for scope in reversed(scopes):
            if name in scope:
                return scope[name]
        return None

    def _resolve_call(self, file: FileInfo, node: ast.Call) -> Optional[FunctionInfo]:
        if node.module:
            imported = file.imports.get(node.module)
            if imported is None:
                return None
            return self.package_functions.get(imported.target_dir_key, {}).get(node.name)
        return self.package_functions.get(file.dir_key, {}).get(node.name)

    def _add_reference(self, file: FileInfo, line: int, col: int, name: str,
                       kind: str, target: Optional[Any]) -> None:
        if not line or not col:
            return
        file.references.append(
            Reference(
                name=name,
                kind=kind,
                line=line,
                col=col,
                length=max(1, len(name)),
                place=_nova_range(file.lines, line, col, len(name)),
                target=target,
            )
        )

    # -- queries -----------------------------------------------------------
    def all_functions(self) -> Iterable[FunctionInfo]:
        for functions in self.package_functions.values():
            yield from functions.values()

    def file_for_path(self, path: Path) -> Optional[FileInfo]:
        return self.files.get(_path_key(path))


def _find_block_end(lines: Sequence[str], start_line: int) -> int:
    """Return the 1-based line of the closing brace for a function body."""
    depth = 0
    started = False
    in_string = False
    in_raw_string = False
    escaped = False
    in_line_comment = False
    in_block_comment = False
    for line_index in range(max(0, start_line - 1), len(lines)):
        value = lines[line_index]
        index = 0
        in_line_comment = False
        while index < len(value):
            char = value[index]
            next_char = value[index + 1] if index + 1 < len(value) else ""
            if in_line_comment:
                break
            if in_block_comment:
                if char == "*" and next_char == "/":
                    in_block_comment = False
                    index += 2
                    continue
                index += 1
                continue
            if in_raw_string:
                if char == "`" and next_char == "`":
                    in_raw_string = False
                    index += 2
                    continue
                index += 1
                continue
            if in_string:
                if escaped:
                    escaped = False
                elif char == "\\":
                    escaped = True
                elif char == '"':
                    in_string = False
                index += 1
                continue
            if char == '"':
                in_string = True
            elif char == "`" and next_char == "`":
                in_raw_string = True
                index += 2
                continue
            elif char == "/" and next_char == "/":
                in_line_comment = True
                break
            elif char == "/" and next_char == "*":
                in_block_comment = True
                index += 2
                continue
            elif char == "{":
                depth += 1
                started = True
            elif char == "}":
                depth -= 1
                if started and depth <= 0:
                    return line_index + 1
            index += 1
    return len(lines)


# ------------------------------------------------------------------- server


class NovaLanguageServer:
    def __init__(self, out: Any = None) -> None:
        self.documents: Dict[str, Document] = {}
        self.documents_by_path: Dict[str, Document] = {}
        self.indexes: Dict[str, WorkspaceIndex] = {}
        self.root_path: Optional[Path] = None
        self.shutdown_requested = False
        self.exit_requested = False
        self.client_capabilities: Dict[str, Any] = {}
        self._out = out or sys.stdout.buffer
        self._debug = bool(os.environ.get("NOVA_LSP_DEBUG"))

    # -- JSON-RPC ----------------------------------------------------------
    def send(self, payload: Dict[str, Any]) -> None:
        data = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._out.write(f"Content-Length: {len(data)}\r\n\r\n".encode("ascii"))
        self._out.write(data)
        self._out.flush()

    def notify(self, method: str, params: Any) -> None:
        self.send({"jsonrpc": "2.0", "method": method, "params": params})

    def respond(self, request_id: Any, result: Any = None) -> None:
        self.send({"jsonrpc": "2.0", "id": request_id, "result": result})

    def respond_error(self, request_id: Any, code: int, message: str) -> None:
        self.send({
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        })

    def handle(self, message: Dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        request_id = message.get("id", _MISSING)
        if not method:
            return
        try:
            result: Any = None
            if method == "initialize":
                result = self.initialize(params)
            elif method == "shutdown":
                self.shutdown_requested = True
                result = None
            elif method == "textDocument/hover":
                result = self.hover(params)
            elif method == "textDocument/definition":
                result = self.definition(params)
            elif method == "textDocument/completion":
                result = self.completion(params)
            elif method == "textDocument/signatureHelp":
                result = self.signature_help(params)
            elif method == "textDocument/documentSymbol":
                result = self.document_symbol(params)
            elif method == "workspace/symbol":
                result = self.workspace_symbol(params)
            elif method == "textDocument/didOpen":
                self.did_open(params)
            elif method == "textDocument/didChange":
                self.did_change(params)
            elif method == "textDocument/didClose":
                self.did_close(params)
            elif method == "textDocument/didSave":
                self.did_save(params)
            elif method == "workspace/didChangeWatchedFiles":
                self.did_change_watched_files(params)
            elif method == "workspace/didChangeConfiguration":
                pass
            elif method == "initialized":
                pass
            elif method == "exit":
                self.exit_requested = True
                return
            else:
                if request_id is not _MISSING:
                    self.respond_error(request_id, -32601, f"method not found: {method}")
                return
            if request_id is not _MISSING:
                self.respond(request_id, result)
        except Exception as exc:  # noqa: BLE001 - keep the server alive
            if self._debug:
                traceback.print_exc(file=sys.stderr)
            if request_id is not _MISSING:
                self.respond_error(request_id, -32603, str(exc))

    # -- lifecycle ---------------------------------------------------------
    def initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        self.client_capabilities = params.get("capabilities") or {}
        root = params.get("rootUri")
        if root:
            self.root_path = uri_to_path(str(root))
        elif params.get("rootPath"):
            self.root_path = Path(str(params["rootPath"]))
        folders = params.get("workspaceFolders") or []
        if folders and isinstance(folders, list):
            first = folders[0]
            if isinstance(first, dict) and first.get("uri"):
                self.root_path = uri_to_path(str(first["uri"]))
        return {
            "capabilities": {
                "positionEncoding": "utf-16",
                "textDocumentSync": {
                    "openClose": True,
                    "change": 1,  # TextDocumentSyncKind.Full
                    "save": {"includeText": True},
                },
                "completionProvider": {
                    "triggerCharacters": [".", ":", "("],
                    "resolveProvider": False,
                },
                "hoverProvider": True,
                "definitionProvider": True,
                "signatureHelpProvider": {
                    "triggerCharacters": ["(", ","],
                    "retriggerCharacters": [","],
                },
                "documentSymbolProvider": True,
                "workspaceSymbolProvider": True,
            },
            "serverInfo": {"name": "nova-lsp", "version": __version__},
        }

    def did_open(self, params: Dict[str, Any]) -> None:
        item = params.get("textDocument") or {}
        uri = str(item.get("uri", ""))
        path = uri_to_path(uri)
        if path is None:
            return
        path = path.resolve()
        text = str(item.get("text", ""))
        document = Document(
            uri=uri,
            path=path,
            text=text,
            version=int(item.get("version", 0) or 0),
        )
        self.documents[uri] = document
        self.documents_by_path[_path_key(path)] = document
        if self._is_nova(path):
            self.rebuild_for_path(path)

    def did_change(self, params: Dict[str, Any]) -> None:
        item = params.get("textDocument") or {}
        uri = str(item.get("uri", ""))
        document = self.documents.get(uri)
        if document is None:
            return
        changes = params.get("contentChanges") or []
        document.text = self._apply_changes(document.text, changes)
        document.version = int((params.get("textDocument") or {}).get("version", document.version) or 0)
        self.documents_by_path[_path_key(document.path)] = document
        if self._is_nova(document.path):
            self.rebuild_for_path(document.path)

    def did_close(self, params: Dict[str, Any]) -> None:
        item = params.get("textDocument") or {}
        uri = str(item.get("uri", ""))
        document = self.documents.pop(uri, None)
        if document is not None:
            self.documents_by_path.pop(_path_key(document.path), None)
        self.notify("textDocument/publishDiagnostics", {"uri": uri, "diagnostics": []})
        if document is not None and self._is_nova(document.path):
            self.rebuild_for_path(document.path)

    def did_save(self, params: Dict[str, Any]) -> None:
        item = params.get("textDocument") or {}
        uri = str(item.get("uri", ""))
        document = self.documents.get(uri)
        if document is None:
            return
        text = params.get("text")
        if isinstance(text, str):
            document.text = text
        self.documents_by_path[_path_key(document.path)] = document
        if self._is_nova(document.path):
            self.rebuild_for_path(document.path)

    def did_change_watched_files(self, params: Dict[str, Any]) -> None:
        self.indexes.clear()

    # -- indexing ----------------------------------------------------------
    @staticmethod
    def _is_nova(path: Path) -> bool:
        return path.suffix.lower() == ".nv"

    def _root_for(self, path: Path) -> Path:
        found = find_project_root(path.parent)
        return (found or path.parent).resolve()

    def rebuild_for_path(self, path: Path) -> None:
        root = self._root_for(path)
        index = self._build_index(root, path)
        self.indexes[_path_key(root)] = index
        self.publish_diagnostics(index)

    def index_for_path(self, path: Path) -> Optional[WorkspaceIndex]:
        root = self._root_for(path)
        key = _path_key(root)
        index = self.indexes.get(key)
        if index is None or not self._index_contains(index, path):
            index = self._build_index(root, path)
            self.indexes[key] = index
        return index

    @staticmethod
    def _index_contains(index: WorkspaceIndex, path: Path) -> bool:
        return _path_key(path) in index.files

    def _build_index(self, root: Path, current: Path) -> WorkspaceIndex:
        config: Optional[ProjectConfig] = None
        if (root / CONFIG_NAME).is_file():
            try:
                config = load_config(root)
            except (NovaError, OSError, UnicodeError):
                config = None
        paths = self._collect_paths(root, current, config)
        texts: List[Tuple[Path, str]] = []
        for path in paths:
            document = self.documents_by_path.get(_path_key(path))
            if document is not None:
                texts.append((path, document.text))
                continue
            try:
                texts.append((path, _read_text(path)))
            except (OSError, UnicodeError):
                continue
        return WorkspaceIndex(root, config, texts)

    def _collect_paths(self, root: Path, current: Path,
                       config: Optional[ProjectConfig]) -> List[Path]:
        paths: Dict[str, Path] = {}
        directories: List[Path] = []
        if config is not None or (root / CONFIG_NAME).is_file():
            # Index src/ even if nova.pro is temporarily malformed; the editor
            # should still navigate the project while the user fixes it.
            directories.extend([root / SRC_DIR, root / LIBS_DIR])
        else:
            directories.append(root / LIBS_DIR)
        for directory in directories:
            if directory.is_dir():
                for path in directory.rglob("*.nv"):
                    if path.is_file():
                        paths[_path_key(path)] = path.resolve()
        paths[_path_key(current)] = current.resolve()
        for document in self.documents_by_path.values():
            if self._is_nova(document.path) and _within(document.path, root):
                paths[_path_key(document.path)] = document.path.resolve()
        return [paths[key] for key in sorted(paths)]

    def _apply_changes(self, text: str, changes: Sequence[Dict[str, Any]]) -> str:
        result = text
        for change in changes:
            new_text = str(change.get("text", ""))
            place = change.get("range")
            if not isinstance(place, dict):
                result = new_text
                continue
            lines = _split_lines(result)
            start = place.get("start") or {}
            end = place.get("end") or {}
            start_line = int(start.get("line", 0))
            start_char = int(start.get("character", 0))
            end_line = int(end.get("line", 0))
            end_char = int(end.get("character", 0))
            start_line, start_py = _position_to_py(lines, start_line, start_char)
            end_line, end_py = _position_to_py(lines, end_line, end_char)
            prefix_len = sum(len(lines[index]) + 1 for index in range(start_line))
            suffix_len = sum(len(lines[index]) + 1 for index in range(end_line))
            start_offset = min(len(result), prefix_len + start_py)
            end_offset = min(len(result), suffix_len + end_py)
            result = result[:start_offset] + new_text + result[end_offset:]
        return result

    # -- diagnostics -------------------------------------------------------
    @staticmethod
    def _diagnostics_for_file(file: FileInfo) -> List[Dict[str, Any]]:
        if file.error is None:
            return []
        error = file.error
        line = error.line or 1
        col = error.col or 1
        length = max(1, error.length)
        return [{
            "range": _nova_range(file.lines, line, col, length),
            "severity": DIAGNOSTIC_ERROR,
            "source": "nova",
            "message": error.message,
        }]

    def publish_diagnostics(self, index: WorkspaceIndex) -> None:
        for document in list(self.documents.values()):
            if not self._is_nova(document.path):
                continue
            if not _within(document.path, index.root):
                continue
            file = index.file_for_path(document.path)
            diagnostics = self._diagnostics_for_file(file) if file else []
            self.notify(
                "textDocument/publishDiagnostics",
                {
                    "uri": document.uri,
                    "version": document.version,
                    "diagnostics": diagnostics,
                },
            )

    # -- request helpers ---------------------------------------------------
    def _document_and_file(self, params: Dict[str, Any]
                           ) -> Tuple[Optional[Document], Optional[FileInfo], Optional[WorkspaceIndex]]:
        item = params.get("textDocument") or {}
        uri = str(item.get("uri", ""))
        document = self.documents.get(uri)
        path = document.path if document is not None else uri_to_path(uri)
        if path is None or not self._is_nova(path):
            return document, None, None
        path = path.resolve()
        index = self.index_for_path(path)
        if index is None:
            return document, None, None
        return document, index.file_for_path(path), index

    @staticmethod
    def _position(params: Dict[str, Any]) -> Tuple[int, int]:
        position = params.get("position") or {}
        return int(position.get("line", 0)), int(position.get("character", 0))

    @staticmethod
    def _symbol_at(file: FileInfo, line0: int, char0: int) -> Optional[Dict[str, Any]]:
        for function in file.functions:
            if _position_in_range(line0, char0, function.name_range):
                return {"kind": "function", "target": function, "place": function.name_range}
        for reference in file.references:
            if reference.target is None:
                continue
            if _position_in_range(line0, char0, reference.place):
                kind = "function" if isinstance(reference.target, FunctionInfo) else "variable"
                return {"kind": kind, "target": reference.target, "place": reference.place}
        for variable in file.variables:
            if _position_in_range(line0, char0, variable.name_range):
                return {"kind": "variable", "target": variable, "place": variable.name_range}
        return None

    # -- LSP features ------------------------------------------------------
    def hover(self, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        _, file, _ = self._document_and_file(params)
        if file is None:
            return None
        line0, char0 = self._position(params)
        hit = self._symbol_at(file, line0, char0)
        if hit is None:
            return None
        target = hit["target"]
        if isinstance(target, FunctionInfo):
            code = target.signature
            body = f"```nova\n{code}\n```"
            if target.doc:
                body += "\n\n" + target.doc
        else:
            code = target.signature
            body = f"```nova\n{code}\n```"
            if target.doc:
                body += "\n\n" + target.doc
        return {
            "contents": {"kind": "markdown", "value": body},
            "range": hit["place"],
        }

    def definition(self, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        _, file, _ = self._document_and_file(params)
        if file is None:
            return None
        line0, char0 = self._position(params)
        hit = self._symbol_at(file, line0, char0)
        if hit is None:
            return None
        target = hit["target"]
        return {"uri": target.uri, "range": target.name_range}

    def completion(self, params: Dict[str, Any]) -> Dict[str, Any]:
        _, file, index = self._document_and_file(params)
        if file is None or index is None:
            return {"isIncomplete": False, "items": []}
        line0, char0 = self._position(params)
        line = _line_text(file.lines, line0)
        py_col = _py_index_at_utf16(line, char0)
        before = line[:py_col]

        qualified = re.search(
            r"([A-Za-z_][A-Za-z0-9_]*)\s*\.\s*([A-Za-z_][A-Za-z0-9_]*)?$",
            before,
        )
        items: List[Dict[str, Any]] = []
        if qualified:
            alias = qualified.group(1)
            imported = file.imports.get(alias)
            if imported is None:
                return {"isIncomplete": False, "items": []}
            functions = index.package_functions.get(imported.target_dir_key, {})
            for function in functions.values():
                if not function.public:
                    continue
                items.append(self._function_completion(function, "0"))
            return {"isIncomplete": False, "items": items}

        current_word_match = re.search(r"[A-Za-z_][A-Za-z0-9_]*$", before)
        prefix = current_word_match.group(0) if current_word_match else ""

        function = self._current_function(file, line0)
        visible: Dict[str, VariableInfo] = {}
        if function is not None:
            for variable in function.variables:
                if variable.line <= line0 + 1:
                    visible[variable.name] = variable
        for variable in visible.values():
            items.append(self._variable_completion(variable, "0"))

        functions = index.package_functions.get(file.dir_key, {})
        for candidate in functions.values():
            items.append(self._function_completion(candidate, "1"))

        for alias, imported in file.imports.items():
            detail = f"import {imported.path}"
            if imported.package_name:
                detail += f" (package {imported.package_name})"
            items.append({
                "label": alias,
                "kind": COMPLETION_MODULE,
                "detail": detail,
                "sortText": "2" + alias,
                "filterText": alias,
                "insertText": alias,
            })

        for keyword in KEYWORDS:
            items.append({
                "label": keyword,
                "kind": COMPLETION_KEYWORD,
                "sortText": "3" + keyword,
                "filterText": keyword,
                "insertText": keyword,
            })

        if prefix:
            lowered = prefix.lower()
            items = [
                item for item in items
                if str(item.get("label", "")).lower().startswith(lowered)
            ]
        return {"isIncomplete": False, "items": items}

    @staticmethod
    def _current_function(file: FileInfo, line0: int) -> Optional[FunctionInfo]:
        line1 = line0 + 1
        candidates = [
            function for function in file.functions
            if function.name_line <= line1
            and (function.body_end_line == 0 or line1 <= function.body_end_line)
        ]
        if candidates:
            return max(candidates, key=lambda item: item.name_line)
        previous = [function for function in file.functions if function.name_line <= line1]
        if previous:
            return max(previous, key=lambda item: item.name_line)
        return None

    def _function_completion(self, function: FunctionInfo, sort_prefix: str) -> Dict[str, Any]:
        item: Dict[str, Any] = {
            "label": function.name,
            "kind": COMPLETION_FUNCTION,
            "detail": function.signature,
            "sortText": sort_prefix + function.name,
            "filterText": function.name,
            "insertText": function.name,
        }
        if function.doc:
            item["documentation"] = {"kind": "markdown", "value": function.doc}
        return item

    def _variable_completion(self, variable: VariableInfo, sort_prefix: str) -> Dict[str, Any]:
        item: Dict[str, Any] = {
            "label": variable.name,
            "kind": COMPLETION_VARIABLE,
            "detail": variable.signature,
            "sortText": sort_prefix + variable.name,
            "filterText": variable.name,
            "insertText": variable.name,
        }
        if variable.doc:
            item["documentation"] = {"kind": "markdown", "value": variable.doc}
        return item

    def signature_help(self, params: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        _, file, index = self._document_and_file(params)
        if file is None or index is None:
            return None
        line0, char0 = self._position(params)
        lines = file.lines
        prefix_lines = lines[:line0] + [_line_text(lines, line0)[: _py_index_at_utf16(
            _line_text(lines, line0), char0
        )]]
        prefix = "\n".join(prefix_lines)
        context = _find_call_context(prefix)
        if context is None:
            return None
        name, open_index, active_parameter = context
        if "." in name:
            alias, function_name = name.split(".", 1)
            imported = file.imports.get(alias)
            if imported is None:
                return None
            function = index.package_functions.get(imported.target_dir_key, {}).get(function_name)
        else:
            function = index.package_functions.get(file.dir_key, {}).get(name)
        if function is None:
            return None
        parameters = [
            {"label": f"{param.name}: {param.type_name}"}
            for param in function.params
        ]
        signature: Dict[str, Any] = {
            "label": function.signature,
            "parameters": parameters,
        }
        if function.doc:
            signature["documentation"] = {"kind": "markdown", "value": function.doc}
        active = active_parameter
        if parameters:
            active = min(active, len(parameters) - 1)
        else:
            active = 0
        return {
            "signatures": [signature],
            "activeSignature": 0,
            "activeParameter": active,
        }

    def document_symbol(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        _, file, _ = self._document_and_file(params)
        if file is None:
            return []
        result: List[Dict[str, Any]] = []
        for function in file.functions:
            children = []
            for variable in function.variables:
                children.append({
                    "name": variable.name,
                    "detail": variable.signature,
                    "kind": SYMBOL_VARIABLE,
                    "range": variable.name_range,
                    "selectionRange": variable.name_range,
                })
            item: Dict[str, Any] = {
                "name": function.name,
                "detail": function.signature,
                "kind": SYMBOL_FUNCTION,
                "range": function.name_range,
                "selectionRange": function.name_range,
            }
            if children:
                item["children"] = children
            result.append(item)
        return result

    def workspace_symbol(self, params: Dict[str, Any]) -> List[Dict[str, Any]]:
        query = str(params.get("query", "")).lower()
        result: List[Dict[str, Any]] = []
        for index in self.indexes.values():
            for function in index.all_functions():
                if query and query not in function.name.lower():
                    continue
                result.append({
                    "name": function.name,
                    "kind": SYMBOL_FUNCTION,
                    "location": {"uri": function.uri, "range": function.name_range},
                    "containerName": function.package_name,
                })
                if len(result) >= 200:
                    return result
        return result


def _find_call_context(prefix: str) -> Optional[Tuple[str, int, int]]:
    """Find the innermost unclosed call in *prefix*.

    Returns ``(qualified_name, open_paren_index, argument_index)``.
    """
    parentheses: List[int] = []
    in_string = False
    in_raw_string = False
    escaped = False
    in_line_comment = False
    in_block_comment = False
    index = 0
    while index < len(prefix):
        char = prefix[index]
        next_char = prefix[index + 1] if index + 1 < len(prefix) else ""
        if in_line_comment:
            if char == "\n":
                in_line_comment = False
            index += 1
            continue
        if in_block_comment:
            if char == "*" and next_char == "/":
                in_block_comment = False
                index += 2
                continue
            index += 1
            continue
        if in_raw_string:
            if char == "`" and next_char == "`":
                in_raw_string = False
                index += 2
                continue
            index += 1
            continue
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
        elif char == "`" and next_char == "`":
            in_raw_string = True
            index += 2
            continue
        elif char == "/" and next_char == "/":
            in_line_comment = True
            index += 2
            continue
        elif char == "/" and next_char == "*":
            in_block_comment = True
            index += 2
            continue
        elif char == "(":
            parentheses.append(index)
        elif char == ")" and parentheses:
            parentheses.pop()
        index += 1
    if not parentheses:
        return None
    open_index = parentheses[-1]
    before = prefix[:open_index]
    match = re.search(
        r"([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)?)\s*$",
        before,
    )
    if not match:
        return None
    name = match.group(1)
    if name in ("if", "while", "print", "func"):
        return None
    arguments = prefix[open_index + 1:]
    active = _count_top_level_commas(arguments)
    return name, open_index, active


def _count_top_level_commas(text: str) -> int:
    depth = 0
    count = 0
    in_string = False
    in_raw_string = False
    escaped = False
    index = 0
    while index < len(text):
        char = text[index]
        next_char = text[index + 1] if index + 1 < len(text) else ""
        if in_raw_string:
            if char == "`" and next_char == "`":
                in_raw_string = False
                index += 2
                continue
            index += 1
            continue
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            index += 1
            continue
        if char == '"':
            in_string = True
        elif char == "`" and next_char == "`":
            in_raw_string = True
            index += 2
            continue
        elif char == "(" or char == "[" or char == "{":
            depth += 1
        elif char == ")" or char == "]" or char == "}":
            if depth > 0:
                depth -= 1
        elif char == "," and depth == 0:
            count += 1
        index += 1
    return count


# --------------------------------------------------------------- transport


def _read_message(stream: Any) -> Optional[Dict[str, Any]]:
    headers: Dict[str, str] = {}
    while True:
        line = stream.readline()
        if not line:
            return None
        if line in (b"\r\n", b"\n"):
            break
        try:
            text = line.decode("ascii").strip()
        except UnicodeDecodeError:
            continue
        if ":" in text:
            key, value = text.split(":", 1)
            headers[key.strip().lower()] = value.strip()
    try:
        length = int(headers.get("content-length", "0"))
    except ValueError:
        return None
    if length <= 0:
        return {}
    body = stream.read(length)
    if not body:
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def run_stdio() -> int:
    server = NovaLanguageServer()
    stream = sys.stdin.buffer
    while not server.exit_requested:
        message = _read_message(stream)
        if message is None:
            break
        server.handle(message)
    return 0
