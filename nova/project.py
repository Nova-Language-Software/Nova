"""Project loading, package imports and linking for Nova.

Every ``.nv`` file starts with ``package <name>``.  A package is one directory
of ``.nv`` files (non-recursive); all files in a directory must declare the same
package.  Imports are file-scoped and look like Go imports::

    import { "com.example/math" "com.example/text" as txt }

Import paths that begin with the project name resolve below ``src/`` (for
example, project ``me/app`` imports ``me/app/utils`` from ``src/utils``).
All other imports resolve below ``libs/``.  The default alias of an import is
the package name declared by the imported package.

The loader parses every file, resolves imports, rejects import cycles, checks
visibility (``public func``), rewrites calls to mangled symbols and finally
returns one flat AST that the checker and code generator can consume.

Projects may also contain C sources under ``c/**/*.c`` for ``extern func``
declarations.  The loader only discovers them; the CLI compiles and links them.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import ast_nodes as ast
from .diagnostics import NovaError
from .lexer import tokenize
from .parser import parse

CONFIG_NAME = "nova.pro"
SRC_DIR = "src"
LIBS_DIR = "libs"
C_DIR = "c"
TOP_LEVEL_PACKAGE = "main"

IMPORT_PATH_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
PROJECT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*$")
C_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except OSError as exc:
        raise NovaError(f"cannot read '{path}': {exc.strerror or exc}") from exc


# --------------------------------------------------------------------- config


@dataclass
class ProjectConfig:
    project_name: str
    root: Path


def find_project_root(start: Path) -> Optional[Path]:
    """Return the closest ancestor directory containing ``nova.pro``."""
    current = start.resolve()
    if current.is_file():
        current = current.parent
    for directory in (current, *current.parents):
        if (directory / CONFIG_NAME).is_file():
            return directory
    return None


def load_config(root: Path) -> ProjectConfig:
    path = root / CONFIG_NAME
    if not path.is_file():
        raise NovaError(f"'{CONFIG_NAME}' not found in '{root}'")
    values: Dict[str, str] = {}

    for number, raw in enumerate(_read_text(path).splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        match = re.fullmatch(r'([A-Za-z_][A-Za-z0-9_]*)\s*:\s*"([^"]*)"\s*', line)
        if not match:
            raise NovaError(
                f"invalid line in {CONFIG_NAME}; expected name: \"value\"",
                path=str(path),
                line=number,
                col=1,
                length=max(1, len(line)),
            )
        values[match.group(1)] = match.group(2)

    name = values.get("project_name")
    if not name:
        raise NovaError(
            f"{CONFIG_NAME} must contain project_name: \"...\"",
            path=str(path),
        )
    validate_project_name(name, path)
    return ProjectConfig(project_name=name, root=root)


def validate_project_name(name: str, path: Optional[Path] = None) -> None:
    if (
        not name
        or not PROJECT_NAME_RE.fullmatch(name)
        or any(segment in (".", "..") for segment in name.split("/"))
    ):
        raise NovaError(
            "invalid project name; use letters, digits, '.', '_', '-' and '/'",
            path=str(path) if path else None,
        )


def sanitize_binary_name(name: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("._-")
    return value or "nova"


def init_project(root: Path, name: str) -> List[Path]:
    """Create ``nova.pro``, ``src/main.nv``, ``libs/`` and ``c/`` in *root*."""
    root = root.resolve()
    validate_project_name(name)
    config_path = root / CONFIG_NAME
    main_path = root / SRC_DIR / "main.nv"
    if config_path.exists():
        raise NovaError(f"'{config_path}' already exists")
    if main_path.exists():
        raise NovaError(f"'{main_path}' already exists")

    src = root / SRC_DIR
    libs = root / LIBS_DIR
    c_dir = root / C_DIR
    src.mkdir(parents=True, exist_ok=True)
    libs.mkdir(parents=True, exist_ok=True)
    c_dir.mkdir(parents=True, exist_ok=True)

    config_path.write_text(f'project_name: "{name}"\n', encoding="utf-8")
    main_path.write_text(
        "package main\n"
        "\n"
        "func main() -> void {\n"
        f'    print("Hello from {name}!")\n'
        "}\n",
        encoding="utf-8",
    )
    libs_marker = libs / ".gitkeep"
    c_marker = c_dir / ".gitkeep"
    libs_marker.touch(exist_ok=True)
    c_marker.touch(exist_ok=True)
    return [config_path, main_path, libs, libs_marker, c_dir, c_marker]


# -------------------------------------------------------------------- packages


@dataclass
class SourceFile:
    path: Path
    program: ast.Program
    package: Optional["Package"] = None
    aliases: Dict[str, "Package"] = field(default_factory=dict)


@dataclass
class Package:
    directory: Path
    import_path: str
    name: str
    is_main: bool
    files: List[SourceFile] = field(default_factory=list)
    functions: Dict[str, ast.FuncDecl] = field(default_factory=dict)
    variables: Dict[str, ast.VarDecl] = field(default_factory=dict)
    index: int = 0


@dataclass
class LoadedProject:
    root: Optional[Path]
    config: Optional[ProjectConfig]
    program: ast.Program
    main_package: Package
    packages: List[Package]
    entry_path: Path
    c_sources: List[Path] = field(default_factory=list)
    c_include_dirs: List[Path] = field(default_factory=list)

    @property
    def module_name(self) -> str:
        if self.config is not None:
            return sanitize_binary_name(self.config.project_name)
        return sanitize_binary_name(self.entry_path.stem)

    @property
    def binary_name(self) -> str:
        return self.module_name


class _Loader:
    def __init__(self, root: Path, config: Optional[ProjectConfig]) -> None:
        self.root = root.resolve()
        self.config = config
        self.src = self.root / SRC_DIR
        self.libs = self.root / LIBS_DIR
        self.c_dir = self.root / C_DIR
        self.packages_by_dir: Dict[Path, Package] = {}
        self.packages: List[Package] = []
        self.stack: List[Tuple[Path, str]] = []
        self._next_index = 1

    # -- public entry points ------------------------------------------------
    def load_project(self) -> LoadedProject:
        if not self.src.is_dir():
            raise NovaError(f"project has no '{SRC_DIR}' directory in '{self.root}'")
        main = self._load_package(self.src, TOP_LEVEL_PACKAGE, is_main=True)
        c_sources, c_include_dirs = self._discover_c_sources()
        return self._link(main, c_sources, c_include_dirs)

    def load_standalone(self, path: Path) -> LoadedProject:
        path = path.resolve()
        if not path.is_file():
            raise NovaError(f"source file not found: '{path}'")
        source = _read_text(path)
        program = parse(tokenize(source, str(path)), str(path))
        if program.package != TOP_LEVEL_PACKAGE:
            raise NovaError(
                "a standalone program must use 'package main'",
                path=str(path),
                line=1,
                col=1,
            )

        package = Package(
            directory=path.parent,
            import_path=TOP_LEVEL_PACKAGE,
            name=program.package,
            is_main=True,
            index=0,
        )
        file = SourceFile(path=path, program=program, package=package)
        package.files.append(file)
        self.packages_by_dir[path.parent] = package
        self.packages.append(package)

        self.stack.append((path.parent, TOP_LEVEL_PACKAGE))
        try:
            self._collect_functions(package)
            self._resolve_imports(package)
        finally:
            self.stack.pop()
        return self._link(package, [], [])

    def _discover_c_sources(self) -> Tuple[List[Path], List[Path]]:
        """Return ``c/**/*.c`` and the include directories for a project."""
        if not self.c_dir.is_dir():
            return [], []
        sources = sorted(
            path.resolve() for path in self.c_dir.rglob("*.c") if path.is_file()
        )
        include_dirs: List[Path] = [self.c_dir.resolve()]
        include = self.c_dir / "include"
        if include.is_dir():
            include_dirs.append(include.resolve())
        for source in sources:
            parent = source.parent.resolve()
            if parent not in include_dirs:
                include_dirs.append(parent)
        return sources, include_dirs

    # -- loading ------------------------------------------------------------
    def _load_package(
        self,
        directory: Path,
        import_path: str,
        is_main: bool,
        origin: Optional[ast.ImportDecl] = None,
        origin_file: Optional[Path] = None,
    ) -> Package:
        resolved = directory.resolve()

        for index, (stack_path, _) in enumerate(self.stack):
            if stack_path == resolved:
                chain = [name for _, name in self.stack[index:]] + [import_path]
                self._error(
                    "import cycle: " + " -> ".join(chain),
                    origin,
                    origin_file,
                )

        cached = self.packages_by_dir.get(resolved)
        if cached is not None:
            return cached

        if not resolved.is_dir():
            self._error(
                f"package '{import_path}' not found (looked in '{resolved}')",
                origin,
                origin_file,
            )

        files = sorted(p for p in resolved.glob("*.nv") if p.is_file())
        if not files:
            self._error(
                f"package '{import_path}' contains no .nv files",
                origin,
                origin_file,
            )

        sources: List[SourceFile] = []
        for path in files:
            program = parse(tokenize(_read_text(path), str(path)), str(path))
            sources.append(SourceFile(path=path, program=program))

        names = {source.program.package for source in sources}
        if len(names) != 1:
            details = ", ".join(
                f"{source.path.name}: {source.program.package}" for source in sources
            )
            first_path = sources[1].path if len(sources) > 1 else resolved
            raise NovaError(
                f"files in package directory '{resolved}' declare different package names ({details})",
                path=str(first_path),
            )
        name = next(iter(names))
        if is_main and name != TOP_LEVEL_PACKAGE:
            raise NovaError(
                "the entry package must be named 'main'",
                path=str(sources[0].path),
                line=1,
                col=1,
            )
        if not is_main and name == TOP_LEVEL_PACKAGE:
            raise NovaError(
                "library packages cannot be named 'main'",
                path=str(sources[0].path),
                line=1,
                col=1,
            )

        package = Package(
            directory=resolved,
            import_path=import_path,
            name=name,
            is_main=is_main,
            files=sources,
            index=0 if is_main else self._next_index,
        )
        if not is_main:
            self._next_index += 1
        for source in sources:
            source.package = package

        self.packages_by_dir[resolved] = package
        self.packages.append(package)
        self.stack.append((resolved, import_path))
        try:
            self._collect_functions(package)
            self._resolve_imports(package)
        finally:
            self.stack.pop()
        return package

    # -- package contents ---------------------------------------------------
    def _collect_functions(self, package: Package) -> None:
        for source in package.files:
            for decl in source.program.statements:
                if isinstance(decl, ast.VarDecl):
                    if decl.name in package.variables:
                        raise NovaError(f"variable '{decl.name}' is already defined in package '{package.name}'", path=str(source.path), line=decl.line, col=decl.col, length=len(decl.name))
                    decl.symbol = f"nova_global_{package.index}_{decl.name}"
                    package.variables[decl.name] = decl
                    continue
                if not isinstance(decl, ast.FuncDecl):
                    continue
                if decl.name.startswith("nova_"):
                    raise NovaError(
                        f"function name '{decl.name}' is reserved for the compiler",
                        path=str(source.path),
                        line=decl.line,
                        col=decl.col,
                        length=len(decl.name),
                    )
                if not package.is_main and decl.name == "main":
                    raise NovaError(
                        "'main' is only allowed in the entry package",
                        path=str(source.path),
                        line=decl.line,
                        col=decl.col,
                        length=len(decl.name),
                        note="library packages must not define 'main'",
                    )

                if decl.external:
                    if len(decl.return_types) > 1:
                        raise NovaError(
                            "extern functions cannot return multiple values",
                            path=str(source.path),
                            line=decl.line,
                            col=decl.col,
                            length=len(decl.name),
                        )
                    c_name = decl.c_name or decl.name
                    if not C_IDENT_RE.fullmatch(c_name):
                        raise NovaError(
                            f"invalid C function name '{c_name}'",
                            path=str(source.path),
                            line=decl.line,
                            col=decl.col,
                            length=len(decl.name),
                        )
                    if c_name == "main":
                        raise NovaError(
                            "the C entry point 'main' cannot be declared as extern",
                            path=str(source.path),
                            line=decl.line,
                            col=decl.col,
                            length=len(decl.name),
                        )
                    if c_name.startswith("nova_"):
                        raise NovaError(
                            f"C function name '{c_name}' is reserved for the compiler",
                            path=str(source.path),
                            line=decl.line,
                            col=decl.col,
                            length=len(decl.name),
                        )

                previous = package.functions.get(decl.name)
                if previous is not None:
                    raise NovaError(
                        f"function '{decl.name}' is already defined in package '{package.name}'",
                        path=str(source.path),
                        line=decl.line,
                        col=decl.col,
                        length=len(decl.name),
                        note=(
                            f"first defined at {previous.source_path}:"
                            f"{previous.line}:{previous.col}"
                        ),
                    )

                decl.source_path = str(source.path)
                decl.package_name = package.name
                package.functions[decl.name] = decl

    def _resolve_imports(self, package: Package) -> None:
        for source in package.files:
            for decl in source.program.imports:
                target = self._import_target(decl, source.path)
                imported = self._load_package(
                    target,
                    decl.path,
                    is_main=False,
                    origin=decl,
                    origin_file=source.path,
                )
                alias = decl.alias or imported.name
                if not alias.isidentifier():
                    self._error(
                        f"invalid import alias '{alias}'",
                        decl,
                        source.path,
                    )
                if alias == TOP_LEVEL_PACKAGE:
                    self._error(
                        "import alias 'main' is reserved",
                        decl,
                        source.path,
                    )
                if alias in source.aliases:
                    self._error(
                        f"duplicate import alias '{alias}'; use 'as' to disambiguate",
                        decl,
                        source.path,
                    )
                source.aliases[alias] = imported

    def _import_target(self, decl: ast.ImportDecl, source_path: Path) -> Path:
        if not decl.path:
            self._error("import path must not be empty", decl, source_path)
        if (
            not IMPORT_PATH_RE.fullmatch(decl.path)
            or any(segment in (".", "..") for segment in decl.path.split("/"))
        ):
            self._error(
                f"invalid import path '{decl.path}'; use 'vendor/package' segments",
                decl,
                source_path,
            )
        relative = self._internal_relative(decl.path)
        if relative is not None:
            if not relative:
                self._error(
                    f"cannot import the project root '{decl.path}'; "
                    f"import a package below '{SRC_DIR}/'",
                    decl,
                    source_path,
                )
            target = (self.src / relative).resolve()
            if not _within(target, self.src):
                self._error(
                    f"import path '{decl.path}' escapes the src directory",
                    decl,
                    source_path,
                )
            return target

        target = (self.libs / decl.path).resolve()
        if not _within(target, self.libs):
            self._error(
                f"import path '{decl.path}' escapes the libs directory",
                decl,
                source_path,
            )
        return target

    def _internal_relative(self, import_path: str) -> Optional[str]:
        """Return the path below ``src/`` for project-prefixed imports.

        A project named ``me/app`` owns imports such as ``me/app/utils``; the
        remainder (``utils``) is looked up as ``src/utils``.  Imports outside
        that prefix are external packages and live in ``libs/``.
        """
        if self.config is None:
            return None
        project = self.config.project_name
        if import_path == project:
            return ""
        prefix = project + "/"
        if import_path.startswith(prefix):
            return import_path[len(prefix):]
        return None

    # -- linking ------------------------------------------------------------
    def _link(
        self,
        main_package: Package,
        c_sources: Optional[List[Path]] = None,
        c_include_dirs: Optional[List[Path]] = None,
    ) -> LoadedProject:
        entry = main_package.functions.get("main")
        if entry is None:
            path = main_package.files[0].path if main_package.files else main_package.directory
            raise NovaError(
                "package main must define 'func main() -> void'",
                path=str(path),
            )
        if entry.external:
            raise NovaError(
                "func main cannot be extern",
                path=entry.source_path,
                line=entry.line,
                col=entry.col,
                length=len(entry.name),
            )
        if entry.public:
            raise NovaError(
                "func main must not be public",
                path=entry.source_path,
                line=entry.line,
                col=entry.col,
                length=len(entry.name),
            )
        if entry.params or entry.return_types:
            raise NovaError(
                "func main must have no parameters and return void",
                path=entry.source_path,
                line=entry.line,
                col=entry.col,
                length=len(entry.name),
            )

        c_symbols: Dict[str, ast.FuncDecl] = {}
        for package in self.packages:
            for decl in package.functions.values():
                if decl.external:
                    decl.symbol = decl.c_name or decl.name
                    previous = c_symbols.get(decl.symbol)
                    if previous is not None:
                        raise NovaError(
                            f"C function '{decl.symbol}' is declared more than once",
                            path=decl.source_path,
                            line=decl.line,
                            col=decl.col,
                            length=len(decl.name),
                            note=(
                                f"first declared at {previous.source_path}:"
                                f"{previous.line}:{previous.col}"
                            ),
                        )
                    c_symbols[decl.symbol] = decl
                else:
                    decl.symbol = f"nova_{package.index}_{decl.name}"
                if package.is_main:
                    decl.display_name = decl.name
                else:
                    decl.display_name = f"{package.name}.{decl.name}"

        for package in self.packages:
            for source in package.files:
                for decl in source.program.statements:
                    if isinstance(decl, ast.FuncDecl) and not decl.external:
                        self._rewrite_statement(decl.body, source, package)
                    elif isinstance(decl, ast.VarDecl):
                        self._rewrite_expression(decl.init, source, package)

        functions = [
            decl
            for package in self.packages
            for source in package.files
            for decl in source.program.statements
            if isinstance(decl, ast.FuncDecl)
        ]
        globals_ = [
            decl for package in self.packages for source in package.files
            for decl in source.program.statements if isinstance(decl, ast.VarDecl)
        ]
        program = ast.Program(
            package=TOP_LEVEL_PACKAGE,
            statements=[*globals_, *functions],
            entry_symbol=entry.symbol,
            function_names={decl.name for decl in functions},
            line=1,
            col=1,
        )
        return LoadedProject(
            root=self.root if self.config is not None else None,
            config=self.config,
            program=program,
            main_package=main_package,
            packages=self.packages,
            entry_path=Path(entry.source_path) if entry.source_path else main_package.directory,
            c_sources=list(c_sources or []),
            c_include_dirs=list(c_include_dirs or []),
        )

    # -- AST rewriting ------------------------------------------------------
    def _rewrite_statement(self, node: ast.Node, source: SourceFile, package: Package) -> None:
        if isinstance(node, ast.Block):
            for statement in node.statements:
                self._rewrite_statement(statement, source, package)
        elif isinstance(node, ast.VarDecl):
            self._rewrite_expression(node.init, source, package)
        elif isinstance(node, ast.VarDeclMulti):
            self._rewrite_expression(node.init, source, package)
        elif isinstance(node, ast.Assign):
            declaration = package.variables.get(node.name)
            if declaration is not None:
                node.symbol = declaration.symbol
            self._rewrite_expression(node.value, source, package)
        elif isinstance(node, ast.PrintStmt):
            for arg in node.args:
                self._rewrite_expression(arg, source, package)
        elif isinstance(node, ast.ExprStmt):
            self._rewrite_expression(node.expr, source, package)
        elif isinstance(node, ast.ReturnStmt):
            for value in node.values:
                self._rewrite_expression(value, source, package)
        elif isinstance(node, ast.IfStmt):
            self._rewrite_expression(node.condition, source, package)
            self._rewrite_statement(node.then_branch, source, package)
            if node.else_branch is not None:
                self._rewrite_statement(node.else_branch, source, package)
        elif isinstance(node, ast.WhileStmt):
            self._rewrite_expression(node.condition, source, package)
            self._rewrite_statement(node.body, source, package)
        elif isinstance(node, ast.ForStmt):
            if node.init is not None:
                self._rewrite_statement(node.init, source, package)
            if node.condition is not None:
                self._rewrite_expression(node.condition, source, package)
            if node.increment is not None:
                self._rewrite_statement(node.increment, source, package)
            self._rewrite_statement(node.body, source, package)
        elif isinstance(node, ast.IndexAssign):
            self._rewrite_expression(node.target, source, package)
            self._rewrite_expression(node.index, source, package)
            self._rewrite_expression(node.value, source, package)

    def _rewrite_expression(self, node: ast.Node, source: SourceFile, package: Package) -> None:
        if node is None:
            return
        if isinstance(node, ast.Var):
            declaration = package.variables.get(node.name)
            if declaration is not None:
                node.symbol = declaration.symbol
            return
        if isinstance(node, ast.Call):
            if node.receiver is None:
                self._resolve_call(node, source, package)
            else:
                self._rewrite_expression(node.receiver, source, package)
            for arg in node.args:
                self._rewrite_expression(arg, source, package)
        elif isinstance(node, ast.QualifiedVar):
            target = source.aliases.get(node.module)
            if target is None:
                self._error(f"unknown package alias '{node.module}'; import it in this file", node, source.path)
            declaration = target.variables.get(node.name)
            if declaration is None:
                self._error(f"package '{node.module}' has no variable '{node.name}'", node, source.path)
            if not declaration.public:
                self._error(f"variable '{node.module}.{node.name}' is private in package '{target.name}'", node, source.path)
            node.symbol = declaration.symbol
            node.type_name = declaration.type_name
        elif isinstance(node, ast.Unary):
            self._rewrite_expression(node.operand, source, package)
        elif isinstance(node, ast.Binary):
            self._rewrite_expression(node.left, source, package)
            self._rewrite_expression(node.right, source, package)
        elif isinstance(node, ast.ArrayLit):
            for element in node.elements:
                self._rewrite_expression(element, source, package)
        elif isinstance(node, ast.Index):
            self._rewrite_expression(node.target, source, package)
            self._rewrite_expression(node.index, source, package)
        elif isinstance(node, ast.TypeAssert):
            self._rewrite_expression(node.target, source, package)

    def _resolve_call(self, node: ast.Call, source: SourceFile, package: Package) -> None:
        # ``len``, ``type`` and ``gc`` are built-ins.  They are not ordinary
        # package functions, so the loader must not try to resolve them.
        if node.module is None and node.name in ("len", "type", "gc"):
            node.symbol = node.name
            node.display_name = node.name
            return

        # Error construction and Error.Message() are built-ins as well.  The
        # latter is resolved by the type checker because its receiver is a
        # local variable rather than a package alias.
        if node.module == "errors" and node.name == "New":
            node.symbol = "errors.New"
            node.display_name = "errors.New"
            return
        if node.module is not None and node.name == "Message":
            node.symbol = "error.Message"
            node.display_name = f"{node.module}.Message"
            return

        if node.module is not None:
            target = source.aliases.get(node.module)
            if target is None:
                self._error(
                    f"unknown package alias '{node.module}'; import it in this file",
                    node,
                    source.path,
                )
            decl = target.functions.get(node.name)
            if decl is None:
                self._error(
                    f"package '{node.module}' has no function '{node.name}'",
                    node,
                    source.path,
                )
            if not decl.public:
                self._error(
                    f"function '{node.module}.{node.name}' is private in package '{target.name}'",
                    node,
                    source.path,
                )
            node.symbol = decl.symbol
            node.display_name = f"{node.module}.{node.name}"
            return

        decl = package.functions.get(node.name)
        if decl is None:
            hints = [
                alias
                for alias, imported in source.aliases.items()
                if node.name in imported.functions and imported.functions[node.name].public
            ]
            hint = f"; did you mean '{hints[0]}.{node.name}'?" if hints else ""
            self._error(
                f"undefined function '{node.name}'{hint}",
                node,
                source.path,
            )
        node.symbol = decl.symbol
        node.display_name = node.name

    # -- diagnostics --------------------------------------------------------
    def _error(
        self,
        message: str,
        node: Optional[ast.Node],
        path: Optional[Path],
    ) -> None:
        if node is None:
            raise NovaError(message, path=str(path) if path else None)
        raise NovaError(
            message,
            path=str(path) if path else None,
            line=node.line,
            col=node.col,
            length=getattr(node, "length", 1),
        )


def load_project(root: Path) -> LoadedProject:
    root = root.resolve()
    config = load_config(root)
    return _Loader(root, config).load_project()


def load_standalone(path: Path) -> LoadedProject:
    path = path.resolve()
    return _Loader(path.parent, None).load_standalone(path)
