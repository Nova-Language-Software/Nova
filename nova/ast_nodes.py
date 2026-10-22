"""AST node definitions for Nova."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, List, Optional


@dataclass
class Node:
    line: int = 0
    col: int = 0


# ---------------------------------------------------------------- expressions


@dataclass
class IntLit(Node):
    value: int = 0


@dataclass
class FloatLit(Node):
    value: float = 0.0


@dataclass
class StringLit(Node):
    value: str = ""


@dataclass
class BoolLit(Node):
    value: bool = False


@dataclass
class NilLit(Node):
    """The null value, which may only be used with the ``error`` type."""


@dataclass
class Var(Node):
    name: str = ""
    symbol: str = ""


@dataclass
class QualifiedVar(Node):
    module: str = ""
    name: str = ""
    symbol: str = ""
    type_name: str = ""


@dataclass
class ArrayLit(Node):
    elements: List[Any] = field(default_factory=list)


@dataclass
class Index(Node):
    target: Any = None
    index: Any = None


@dataclass
class TypeAssert(Node):
    target: Any = None
    type_name: str = ""


@dataclass
class IndexAssign(Node):
    target: Any = None
    index: Any = None
    value: Any = None


@dataclass
class Unary(Node):
    op: str = ""
    operand: Any = None


@dataclass
class Binary(Node):
    op: str = ""
    left: Any = None
    right: Any = None


@dataclass
class Call(Node):
    name: str = ""
    args: List[Any] = field(default_factory=list)
    # Set by the parser for qualified calls such as ``lv1.Hello()``.
    module: Optional[str] = None
    # Filled in by the linker with the mangled symbol and a user-facing name.
    symbol: str = ""
    display_name: str = ""
    # Position of the called name (for ``pkg.Fn()`` this is ``Fn``, not ``pkg``).
    # Kept separately so editor tooling can offer hover/definition on the name.
    name_line: int = 0
    name_col: int = 0
    receiver: Any = None


# ----------------------------------------------------------------- statements


@dataclass
class Param(Node):
    name: str = ""
    type_name: str = ""
    variadic: bool = False


@dataclass
class FuncDecl(Node):
    name: str = ""
    params: List[Param] = field(default_factory=list)
    return_types: List[str] = field(default_factory=list)
    body: Any = None
    public: bool = False
    # An ``extern func`` is implemented in C; it has no body.
    external: bool = False
    c_name: str = ""
    # For an ``extern func`` returning a C-allocated string, Nova takes
    # ownership of the returned pointer and frees it through the GC.
    owned: bool = False
    # Filled in by the linker.
    symbol: str = ""
    display_name: str = ""
    source_path: str = ""
    package_name: str = ""
    # Position of the declared name, not the ``func``/``public`` keyword.
    name_line: int = 0
    name_col: int = 0


@dataclass
class ReturnStmt(Node):
    values: List[Any] = field(default_factory=list)


@dataclass
class BreakStmt(Node):
    pass


@dataclass
class ContinueStmt(Node):
    pass


@dataclass
class VarDecl(Node):
    name: str = ""
    type_name: str = ""
    init: Any = None
    # Position of the variable name, not the ``var`` keyword.
    name_line: int = 0
    name_col: int = 0
    public: bool = False
    symbol: str = ""


@dataclass
class VarDeclMulti(Node):
    bindings: List[Param] = field(default_factory=list)
    init: Any = None


@dataclass
class Assign(Node):
    name: str = ""
    value: Any = None
    symbol: str = ""


@dataclass
class PrintStmt(Node):
    args: List[Any] = field(default_factory=list)


@dataclass
class ExprStmt(Node):
    expr: Any = None


@dataclass
class IfStmt(Node):
    condition: Any = None
    then_branch: Any = None
    else_branch: Optional[Any] = None


@dataclass
class WhileStmt(Node):
    condition: Any = None
    body: Any = None


@dataclass
class ForStmt(Node):
    init: Any = None
    condition: Any = None
    increment: Any = None
    body: Any = None


@dataclass
class Block(Node):
    statements: List[Any] = field(default_factory=list)


@dataclass
class ImportDecl(Node):
    path: str = ""
    alias: Optional[str] = None


@dataclass
class Program(Node):
    package: str = ""
    imports: List[ImportDecl] = field(default_factory=list)
    statements: List[Any] = field(default_factory=list)
    # Filled in by the linker.
    entry_symbol: str = ""
    function_names: set = field(default_factory=set)
