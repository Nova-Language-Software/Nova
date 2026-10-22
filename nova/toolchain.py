"""Detection and invocation of the native LLVM toolchain (clang/lld)."""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from .diagnostics import ToolchainError

RUNTIME_SOURCE = Path(__file__).with_name("runtime.c")


@dataclass
class Toolchain:
    clang: Path
    triple: Optional[str] = None
    target_flags: List[str] = field(default_factory=list)
    compile_flags: List[str] = field(default_factory=list)
    link_flags: List[str] = field(default_factory=list)
    description: str = "clang"

    def _run(self, args: List[str], what: str) -> None:
        command = [str(self.clang)] + args
        try:
            process = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except FileNotFoundError as exc:  # pragma: no cover - defensive
            raise ToolchainError(f"could not start clang: {exc}") from exc

        if process.returncode != 0:
            details = (process.stderr or process.stdout).strip()
            raise ToolchainError(
                f"{what} failed (exit code {process.returncode})\n\n"
                f"command: {' '.join(command)}\n\n{details}"
            )

    def compile_ir(self, ir_path: Path, object_path: Path, opt: str) -> None:
        self._run(
            [*self.target_flags, f"-O{opt}", "-c", str(ir_path), "-o", str(object_path)],
            "LLVM IR compilation",
        )

    def compile_runtime(self, object_path: Path, opt: str) -> None:
        self._run(
            [
                *self.target_flags,
                *self.compile_flags,
                f"-O{opt}",
                "-c",
                str(RUNTIME_SOURCE),
                "-o",
                str(object_path),
            ],
            "runtime compilation",
        )

    def compile_c(
        self,
        source_path: Path,
        object_path: Path,
        opt: str,
        include_dirs: Optional[List[Path]] = None,
        extra_flags: Optional[List[str]] = None,
    ) -> None:
        """Compile a user C source that is linked into the Nova program."""
        self._run(
            [
                *self.target_flags,
                *self.compile_flags,
                *[f"-I{directory}" for directory in (include_dirs or [])],
                *(extra_flags or []),
                f"-O{opt}",
                "-c",
                str(source_path),
                "-o",
                str(object_path),
            ],
            f"C compilation of {source_path.name}",
        )

    def link(
        self,
        objects: List[Path],
        output: Path,
        extra_flags: Optional[List[str]] = None,
    ) -> None:
        self._run(
            [
                *self.target_flags,
                *self.link_flags,
                *[str(o) for o in objects],
                *(extra_flags or []),
                "-o",
                str(output),
            ],
            "linking",
        )


def _bundled_home() -> Optional[Path]:
    """Return the root of a self-contained Nova installation, if any.

    The MSI installs ``python/``, ``toolchain/`` and ``bin/`` side by side.
    ``nova.cmd`` sets ``NOVA_HOME`` explicitly, but looking at the running
    interpreter also makes ``python -m nova`` work from the bundled runtime.
    """
    override = os.environ.get("NOVA_HOME")
    if override:
        return Path(override)

    executable = Path(sys.executable).resolve()
    if executable.parent.name.lower() == "python":
        root = executable.parent.parent
        if (root / "toolchain" / "llvm" / "bin" / "clang.exe").exists():
            return root
    return None


def _find_clang() -> Path:
    override = os.environ.get("NOVA_CLANG")
    if override:
        path = Path(override)
        if path.exists():
            return path
        raise ToolchainError(f"NOVA_CLANG points to a missing file: {override}")

    home = _bundled_home()
    if home is not None:
        candidate = home / "toolchain" / "llvm" / "bin" / "clang.exe"
        if candidate.exists():
            return candidate

    on_path = shutil.which("clang")
    if on_path:
        return Path(on_path)

    if os.name == "nt":
        candidates: List[Path] = []
        for variable in ("ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(variable)
            if base:
                candidates.append(Path(base) / "LLVM" / "bin" / "clang.exe")
        candidates.extend(sorted(Path("C:/").glob("Program Files/LLVM*/bin/clang.exe")))
        for candidate in candidates:
            if candidate.exists():
                return candidate

    raise ToolchainError(
        "clang was not found.\n"
        "Install LLVM (https://releases.llvm.org/) or set NOVA_CLANG to clang(.exe)."
    )


def _find_mingw() -> Optional[Path]:
    override = os.environ.get("NOVA_MINGW")
    candidates: List[Path] = []
    if override:
        candidates.append(Path(override))

    home = _bundled_home()
    if home is not None:
        candidates.append(home / "toolchain" / "mingw64")

    candidates.extend(
        [
            Path("C:/msys64/mingw64"),
            Path("C:/msys64/ucrt64"),
            Path("C:/mingw64"),
            Path("C:/msys64/clang64"),
        ]
    )

    gcc = shutil.which("gcc")
    if gcc:
        candidates.append(Path(gcc).resolve().parent.parent)

    for root in candidates:
        if (root / "include" / "stdio.h").exists() and (root / "lib").exists():
            return root
    return None


def _gcc_library_dir(root: Path) -> Optional[Path]:
    base = root / "lib" / "gcc"
    if not base.exists():
        return None
    for target_dir in sorted(base.iterdir()):
        if not target_dir.is_dir():
            continue
        for version_dir in sorted(target_dir.iterdir(), reverse=True):
            if (version_dir / "libgcc.a").exists():
                return version_dir
    return None


def detect_toolchain() -> Toolchain:
    clang = _find_clang()

    if os.name == "nt":
        root = _find_mingw()
        if root is None:
            raise ToolchainError(
                "MinGW-w64 libraries were not found (needed to link with LLVM's lld).\n"
                "Install MSYS2/MinGW-w64 or set NOVA_MINGW to the toolchain root."
            )

        triple = "x86_64-w64-windows-gnu"
        target_flags = [f"--target={triple}"]
        compile_flags = [f"-isystem{root / 'include'}", f"-L{root / 'lib'}"]
        link_flags = [f"-L{root / 'lib'}"]

        # Prefer the lld that ships next to clang.  The self-contained
        # installer deliberately does not ship MinGW's ld.exe and its DLLs.
        if (clang.parent / "ld.lld.exe").exists():
            link_flags.insert(0, "-fuse-ld=lld")

        gcc_lib = _gcc_library_dir(root)
        if gcc_lib is not None:
            compile_flags.append(f"-L{gcc_lib}")
            link_flags.append(f"-L{gcc_lib}")

        return Toolchain(
            clang=clang,
            triple=triple,
            target_flags=target_flags,
            compile_flags=compile_flags,
            link_flags=link_flags,
            description=f"clang {clang.name} + MinGW-w64 ({root})",
        )

    return Toolchain(clang=clang, description=f"clang ({clang})")


def runtime_object(toolchain: Toolchain, opt: str = "2") -> Path:
    """Compile (and cache) the runtime library for the current toolchain."""
    source = RUNTIME_SOURCE.read_bytes()
    key = hashlib.sha256(
        source
        + str(toolchain.clang).encode()
        + toolchain.description.encode()
        + opt.encode()
    ).hexdigest()[:20]

    cache_dir = Path(tempfile.gettempdir()) / "nova-cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached = cache_dir / f"runtime-{key}.o"

    if not cached.exists():
        temporary = cache_dir / f"runtime-{key}.{os.getpid()}.tmp.o"
        toolchain.compile_runtime(temporary, opt)
        temporary.replace(cached)

    return cached
