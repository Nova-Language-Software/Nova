"""Command-line interface for the Nova compiler."""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import List, Optional, Tuple

from . import __version__
from .checker import check
from .codegen import generate_ir
from .diagnostics import NovaError, ToolchainError
from .project import (
    LoadedProject,
    find_project_root,
    init_project,
    load_project,
    load_standalone,
)
from .toolchain import detect_toolchain, runtime_object


def _within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _default_output(path: Path) -> Path:
    suffix = ".exe" if os.name == "nt" else ""
    return path.with_name(path.stem + suffix)


def _load_for_path(input_path: Optional[str]) -> LoadedProject:
    if input_path is None:
        root = find_project_root(Path.cwd())
        if root is None:
            raise NovaError(
                "no nova.pro found; run 'nova project init <name>' or pass a .nv file"
            )
        return load_project(root)

    path = Path(input_path).resolve()
    if path.is_dir():
        root = path if (path / "nova.pro").is_file() else find_project_root(path)
        if root is None:
            raise NovaError(f"no nova.pro found in '{path}'")
        return load_project(root)

    if not path.exists():
        raise NovaError(f"source file not found: '{path}'")

    root = find_project_root(path.parent)
    if root is not None and _within(path, root):
        return load_project(root)

    return load_standalone(path)


def _project_output(loaded: LoadedProject) -> Path:
    assert loaded.root is not None
    suffix = ".exe" if os.name == "nt" else ""
    return loaded.root / "build" / (loaded.binary_name + suffix)


def _collect_c_sources(
    loaded: LoadedProject,
    extra_sources: Optional[List[str]] = None,
) -> Tuple[List[Path], List[Path]]:
    sources = list(loaded.c_sources)
    include_dirs = list(loaded.c_include_dirs)
    for raw in extra_sources or []:
        path = Path(raw).resolve()
        if not path.is_file():
            raise NovaError(f"C source file not found: '{path}'")
        if path.suffix.lower() != ".c":
            raise NovaError(f"expected a .c file, got '{path}'")
        if path not in sources:
            sources.append(path)
        parent = path.parent.resolve()
        if parent not in include_dirs:
            include_dirs.append(parent)
        include = parent / "include"
        if include.is_dir() and include.resolve() not in include_dirs:
            include_dirs.append(include.resolve())
    return sources, include_dirs


def _compile_loaded(
    loaded: LoadedProject,
    output: Path,
    opt: str,
    show_ir: bool = False,
    save_ir: Optional[Path] = None,
    verbose: bool = False,
    c_sources: Optional[List[str]] = None,
    c_flags: Optional[List[str]] = None,
    link_flags: Optional[List[str]] = None,
) -> Tuple[float, int]:
    started = time.perf_counter()
    check(loaded.program, str(loaded.entry_path))

    toolchain = detect_toolchain()
    ir_text = generate_ir(
        loaded.program,
        module_name=loaded.module_name,
        triple=toolchain.triple,
    )
    ir_lines = ir_text.count("\n") + 1

    c_files, c_include_dirs = _collect_c_sources(loaded, c_sources)

    if verbose:
        print(f"  project: {loaded.root or loaded.entry_path.parent}")
        print(f"  packages: {len(loaded.packages)}")
        print(f"  frontend: OK, LLVM IR: {ir_lines} lines")
        print(f"  C sources: {len(c_files)}")
        print(f"  toolchain: {toolchain.description}")

    if show_ir:
        print(ir_text)

    with tempfile.TemporaryDirectory(prefix="nova-build-") as directory:
        build_dir = Path(directory)
        build_dir.mkdir(parents=True, exist_ok=True)
        ir_path = save_ir or (build_dir / (loaded.module_name + ".ll"))
        ir_path.parent.mkdir(parents=True, exist_ok=True)
        ir_path.write_text(ir_text, encoding="utf-8")

        object_path = build_dir / (loaded.module_name + ".o")
        executable = build_dir / (loaded.module_name + (".exe" if os.name == "nt" else ""))

        if verbose:
            print(f"  LLVM IR -> object: {object_path.name}")

        toolchain.compile_ir(ir_path, object_path, opt)

        c_objects: List[Path] = []
        for index, source in enumerate(c_files):
            c_object = build_dir / f"c_{index}_{source.stem}.o"
            if verbose:
                print(f"  C -> object: {source.name}")
            toolchain.compile_c(
                source,
                c_object,
                opt,
                include_dirs=c_include_dirs,
                extra_flags=c_flags,
            )
            c_objects.append(c_object)

        runtime_path = runtime_object(toolchain, opt)
        output.parent.mkdir(parents=True, exist_ok=True)
        toolchain.link(
            [object_path, *c_objects, runtime_path],
            executable,
            extra_flags=link_flags,
        )

        if executable != output:
            if output.exists():
                output.unlink()
            shutil.move(str(executable), str(output))

    elapsed = time.perf_counter() - started
    return elapsed, ir_lines


def _compile_to(
    path: Path,
    output: Path,
    opt: str,
    show_ir: bool = False,
    save_ir: Optional[Path] = None,
    verbose: bool = False,
    c_sources: Optional[List[str]] = None,
    c_flags: Optional[List[str]] = None,
    link_flags: Optional[List[str]] = None,
) -> Tuple[float, int]:
    loaded = _load_for_path(str(path))
    return _compile_loaded(
        loaded,
        output,
        opt,
        show_ir=show_ir,
        save_ir=save_ir,
        verbose=verbose,
        c_sources=c_sources,
        c_flags=c_flags,
        link_flags=link_flags,
    )


def _add_build_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "-O",
        dest="opt",
        choices=["0", "1", "2", "3"],
        default="2",
        help="LLVM optimization level (default: 2)",
    )
    parser.add_argument("-v", "--verbose", action="store_true", help="show build details")


def _add_ffi_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--c-source",
        action="append",
        default=[],
        metavar="PATH",
        help="extra C source to compile and link (repeatable)",
    )
    parser.add_argument(
        "--c-flag",
        action="append",
        default=[],
        metavar="FLAG",
        help="extra clang flag when compiling C sources (repeatable)",
    )
    parser.add_argument(
        "--link-arg",
        action="append",
        default=[],
        metavar="ARG",
        help="extra linker argument, e.g. -lm or -lfoo (repeatable)",
    )


def _add_input(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "input",
        nargs="?",
        help="Nova source file (.nv); omit it inside a project",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="nova",
        description="Nova compiler: typed source -> LLVM IR -> native executable.",
    )
    parser.add_argument("--version", action="version", version=f"nova {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    build = subparsers.add_parser("build", help="compile a project or .nv file")
    _add_input(build)
    _add_build_options(build)
    _add_ffi_options(build)
    build.add_argument("-o", "--output", help="output executable path")
    build.add_argument("--emit-ir", action="store_true", help="print generated LLVM IR")
    build.add_argument("--save-ir", help="also save LLVM IR to this path")

    run = subparsers.add_parser("run", help="compile and immediately run a project or .nv file")
    _add_input(run)
    _add_build_options(run)
    _add_ffi_options(run)
    run.add_argument("program_args", nargs=argparse.REMAINDER, help="arguments for the program")

    check_cmd = subparsers.add_parser("check", help="parse and type-check without compiling")
    _add_input(check_cmd)

    ir = subparsers.add_parser("ir", help="print LLVM IR")
    _add_input(ir)

    project = subparsers.add_parser("project", help="project management")
    project_sub = project.add_subparsers(dest="project_command", required=True)
    init = project_sub.add_parser("init", help="create a project in the current directory")
    init.add_argument("name", help="project name (a module path such as 'me/app')")

    lsp = subparsers.add_parser(
        "lsp",
        help="run the Nova language server over stdin/stdout (used by editors)",
    )
    lsp.add_argument(
        "--stdio",
        action="store_true",
        help=argparse.SUPPRESS,
    )

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "lsp":
        from .lsp import run_stdio

        return run_stdio()

    if args.command == "project":
        if args.project_command == "init":
            try:
                created = init_project(Path.cwd(), args.name)
            except NovaError as exc:
                return _report(exc)
            print(f"Initialized Nova project '{args.name}' in {Path.cwd()}")
            for path in created:
                print(f"  {path}")
            return 0
        parser.error(f"unknown project command {args.project_command}")
        return 2  # pragma: no cover

    if args.command == "build":
        try:
            loaded = _load_for_path(args.input)
            if args.output:
                output = Path(args.output)
            elif loaded.root is not None:
                output = _project_output(loaded)
            else:
                output = _default_output(Path(args.input) if args.input else loaded.entry_path)
            save_ir = Path(args.save_ir) if args.save_ir else None
            elapsed, ir_lines = _compile_loaded(
                loaded,
                output,
                args.opt,
                show_ir=args.emit_ir,
                save_ir=save_ir,
                verbose=args.verbose,
                c_sources=args.c_source,
                c_flags=args.c_flag,
                link_flags=args.link_arg,
            )
        except (NovaError, ToolchainError) as exc:
            return _report(exc)
        print(f"Built: {output}  (LLVM -O{args.opt}, {ir_lines} IR lines, {elapsed:.2f}s)")
        return 0

    if args.command == "run":
        program_args = [a for a in args.program_args if a != "--"]
        try:
            loaded = _load_for_path(args.input)
            with tempfile.TemporaryDirectory(prefix="nova-run-") as directory:
                suffix = ".exe" if os.name == "nt" else ""
                executable = Path(directory) / (loaded.binary_name + suffix)
                _compile_loaded(
                    loaded,
                    executable,
                    args.opt,
                    verbose=args.verbose,
                    c_sources=args.c_source,
                    c_flags=args.c_flag,
                    link_flags=args.link_arg,
                )
                process = subprocess.run([str(executable), *program_args])
                return process.returncode
        except (NovaError, ToolchainError) as exc:
            return _report(exc)

    if args.command == "check":
        try:
            loaded = _load_for_path(args.input)
            check(loaded.program, str(loaded.entry_path))
        except NovaError as exc:
            return _report(exc)
        label = loaded.root if loaded.root is not None else loaded.entry_path
        print(f"OK: {label}")
        return 0

    if args.command == "ir":
        try:
            loaded = _load_for_path(args.input)
            check(loaded.program, str(loaded.entry_path))
            try:
                triple = detect_toolchain().triple
            except ToolchainError:
                triple = None
            print(
                generate_ir(
                    loaded.program,
                    module_name=loaded.module_name,
                    triple=triple,
                )
            )
        except NovaError as exc:
            return _report(exc)
        return 0

    parser.error(f"unknown command {args.command}")
    return 2  # pragma: no cover


def entrypoint() -> int:
    """Console-script wrapper; keeps pipelines such as ``nova ir | head`` quiet."""
    try:
        return main()
    except BrokenPipeError:
        return 0
    except (NovaError, ToolchainError) as exc:
        return _report(exc)
    except Exception as exc:  # noqa: BLE001 - never expose a traceback by default
        if os.environ.get("NOVA_DEBUG"):
            import traceback

            traceback.print_exc()
        else:
            print(f"error: internal compiler error: {exc}", file=sys.stderr)
            print(
                "  note: set NOVA_DEBUG=1 to print a traceback",
                file=sys.stderr,
            )
        return 1


def _report(error: Exception) -> int:
    if isinstance(error, NovaError):
        source = getattr(error, "source", None)
        if source is None and error.path:
            try:
                source = Path(error.path).read_text(encoding="utf-8-sig")
            except OSError:
                source = None
        print(error.render(source), file=sys.stderr)
    else:
        print(f"error: {error}", file=sys.stderr)
    return 1
