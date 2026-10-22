#!/usr/bin/env python3
"""Build the self-contained Nova Windows MSI.

The installer bundles:

* the embeddable CPython distribution,
* llvmlite and the Nova package,
* clang and lld from an LLVM installation,
* the MinGW-w64 headers and the libraries needed by clang/lld.

Everything is staged outside the repository (under %TEMP% by default) so the
source tree stays small.  The resulting MSI is written to ``installer/dist``.

Typical use from the repository root::

    python installer/build_installer.py

Optional environment variables:

    NOVA_LLVM_DIR    LLVM installation root (default: C:\\Program Files\\LLVM)
    NOVA_MINGW_DIR   MinGW-w64 sysroot (default: C:\\msys64\\mingw64)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

INSTALLER_DIR = Path(__file__).resolve().parent
ROOT = INSTALLER_DIR.parent
VERSION = "0.2.0"
PYTHON_VERSION = "3.10.11"
LLVMLITE_VERSION = "0.50.0"
UI_EXTENSION = f"WixToolset.UI.wixext/6.0.2"

# Libraries needed by the compiler runtime and by typical C FFI code.  The
# complete MinGW lib directory is close to a gigabyte, so only the useful
# import libraries are bundled.
MINGW_LIBS = [
    "crt2.o",
    "crtbegin.o",
    "crtend.o",
    "libmingw32.a",
    "libmingwex.a",
    "libmingwthrd.a",
    "libmoldname.a",
    "libmsvcrt.a",
    "libm.a",
    "libpthread.a",
    "libpthread.dll.a",
    "libwinpthread.a",
    "libwinpthread.dll.a",
    "libgcc_s.a",
    "libquadmath.a",
    "libssp.a",
    "libkernel32.a",
    "libadvapi32.a",
    "libshell32.a",
    "libuser32.a",
    "libgdi32.a",
    "libcomdlg32.a",
    "libcomctl32.a",
    "libws2_32.a",
    "libwinmm.a",
    "libshlwapi.a",
    "libversion.a",
    "libcrypt32.a",
    "libbcrypt.a",
    "libntdll.a",
    "libole32.a",
    "liboleaut32.a",
    "libuuid.a",
]


def log(message: str) -> None:
    print(message, flush=True)


def download(url: str, destination: Path) -> Path:
    if destination.exists() and destination.stat().st_size > 0:
        log(f"  using cached {destination.name}")
        return destination

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".part")
    log(f"  downloading {url}")
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "nova-installer-builder/1.0"},
    )
    with urllib.request.urlopen(request, timeout=120) as response, temporary.open("wb") as output:
        shutil.copyfileobj(response, output)
    temporary.replace(destination)
    return destination


def extract_zip(archive: Path, destination: Path) -> None:
    destination.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        bundle.extractall(destination)


def copy_tree(source: Path, destination: Path, ignore=None) -> None:
    shutil.copytree(source, destination, dirs_exist_ok=True, ignore=ignore)


def ignore_python_cache(path: str, names: list[str]) -> set[str]:
    return {name for name in names if name in {"__pycache__", ".pytest_cache"} or name.endswith(".pyc")}


def find_llvm() -> Path:
    candidates: list[Path] = []
    override = os.environ.get("NOVA_LLVM_DIR")
    if override:
        candidates.append(Path(override))

    program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
    candidates.append(program_files / "LLVM")
    candidates.extend(sorted(program_files.glob("LLVM*")))

    clang = shutil.which("clang")
    if clang:
        candidates.append(Path(clang).resolve().parent.parent)

    for candidate in candidates:
        if (candidate / "bin" / "clang.exe").exists() and (candidate / "bin" / "ld.lld.exe").exists():
            return candidate

    raise RuntimeError(
        "LLVM was not found.  Set NOVA_LLVM_DIR to the LLVM installation "
        "directory containing bin\\clang.exe and bin\\ld.lld.exe."
    )


def find_mingw() -> Path:
    candidates: list[Path] = []
    override = os.environ.get("NOVA_MINGW_DIR")
    if override:
        candidates.append(Path(override))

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

    for candidate in candidates:
        if (candidate / "include" / "stdio.h").exists() and (candidate / "lib").is_dir():
            return candidate

    raise RuntimeError(
        "MinGW-w64 was not found.  Set NOVA_MINGW_DIR to the MinGW root "
        "containing include\\stdio.h and lib\\."
    )


def gcc_library_dir(root: Path) -> Path | None:
    base = root / "lib" / "gcc"
    if not base.is_dir():
        return None
    for target in sorted(base.iterdir()):
        if not target.is_dir():
            continue
        for version in sorted(target.iterdir(), reverse=True):
            if (version / "libgcc.a").exists():
                return version
    return None


def llvmlite_wheel(cache: Path) -> Path:
    package_url = f"https://pypi.org/pypi/llvmlite/{LLVMLITE_VERSION}/json"
    log(f"  resolving llvmlite {LLVMLITE_VERSION}")
    with urllib.request.urlopen(
        urllib.request.Request(package_url, headers={"User-Agent": "nova-installer-builder/1.0"}),
        timeout=60,
    ) as response:
        metadata = json.load(response)

    wanted = f"llvmlite-{LLVMLITE_VERSION}-cp310-cp310-win_amd64.whl"
    for item in metadata["urls"]:
        if item["filename"] == wanted:
            return download(item["url"], cache / wanted)

    raise RuntimeError(f"PyPI does not provide {wanted}")


def python_archive(cache: Path) -> Path:
    url = (
        f"https://www.python.org/ftp/python/{PYTHON_VERSION}/"
        f"python-{PYTHON_VERSION}-embed-amd64.zip"
    )
    return download(url, cache / f"python-{PYTHON_VERSION}-embed-amd64.zip")


def stage_python(staging: Path, cache: Path) -> None:
    log("Staging Python and Nova")
    python_dir = staging / "python"
    if python_dir.exists():
        shutil.rmtree(python_dir)
    extract_zip(python_archive(cache), python_dir)

    # The embeddable distribution starts in isolated mode.  Enable site and
    # add the bundled site-packages directory so `python -m nova` works.
    (python_dir / "python310._pth").write_text(
        "python310.zip\n.\nLib\\site-packages\nimport site\n",
        encoding="ascii",
        newline="\r\n",
    )

    site_packages = python_dir / "Lib" / "site-packages"
    site_packages.mkdir(parents=True, exist_ok=True)

    copy_tree(
        ROOT / "nova",
        site_packages / "nova",
        ignore=ignore_python_cache,
    )

    wheel = llvmlite_wheel(cache)
    log(f"  extracting {wheel.name}")
    with zipfile.ZipFile(wheel) as bundle:
        members = [
            name
            for name in bundle.namelist()
            if name.startswith("llvmlite/") or name.startswith("llvmlite.libs/")
        ]
        for member in members:
            bundle.extract(member, site_packages)

    # Keep the legacy entry point available in the installation root too.
    shutil.copy2(ROOT / "novac.py", staging / "novac.py")


def stage_toolchain(staging: Path) -> tuple[Path, Path]:
    llvm = find_llvm()
    mingw = find_mingw()
    log(f"Staging LLVM from {llvm}")
    log(f"Staging MinGW-w64 from {mingw}")

    llvm_destination = staging / "toolchain" / "llvm"
    (llvm_destination / "bin").mkdir(parents=True, exist_ok=True)
    for executable in ("clang.exe", "ld.lld.exe"):
        shutil.copy2(llvm / "bin" / executable, llvm_destination / "bin" / executable)

    resource_base = llvm / "lib" / "clang"
    resource_versions = [
        item for item in resource_base.iterdir() if item.is_dir() and (item / "include").is_dir()
    ]
    if not resource_versions:
        raise RuntimeError(f"no clang resource headers found under {resource_base}")
    resource = sorted(resource_versions, key=lambda item: item.name)[-1]
    copy_tree(
        resource / "include",
        llvm_destination / "lib" / "clang" / resource.name / "include",
    )

    mingw_destination = staging / "toolchain" / "mingw64"
    copy_tree(mingw / "include", mingw_destination / "include")

    for name in MINGW_LIBS:
        source = mingw / "lib" / name
        if source.exists():
            destination = mingw_destination / "lib" / name
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)

    gcc_lib = gcc_library_dir(mingw)
    if gcc_lib is not None:
        relative = gcc_lib.relative_to(mingw / "lib" / "gcc")
        destination = mingw_destination / "lib" / "gcc" / relative
        destination.mkdir(parents=True, exist_ok=True)
        for name in ("libgcc.a", "libgcc_eh.a", "crtbegin.o", "crtend.o"):
            source = gcc_lib / name
            if source.exists():
                shutil.copy2(source, destination / name)

    return llvm, mingw


def stage_bin(staging: Path) -> None:
    log("Staging launcher")
    bin_dir = staging / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    launcher = r"""@echo off
setlocal
for %%I in ("%~dp0..") do set "NOVA_HOME=%%~fI"
set "NOVA_CLANG=%NOVA_HOME%\toolchain\llvm\bin\clang.exe"
set "NOVA_MINGW=%NOVA_HOME%\toolchain\mingw64"
set "PATH=%NOVA_HOME%\toolchain\llvm\bin;%PATH%"
"%NOVA_HOME%\python\python.exe" -m nova %*
exit /b %ERRORLEVEL%
"""
    (bin_dir / "nova.cmd").write_text(launcher, encoding="ascii", newline="\r\n")


def stage_icons(staging: Path) -> None:
    icons = staging / "icons"
    icons.mkdir(parents=True, exist_ok=True)
    shutil.copy2(INSTALLER_DIR / "assets" / "nova.ico", icons / "nova.ico")
    shutil.copy2(ROOT / "nova.svg", icons / "nova.svg")


def stage_licenses(staging: Path, mingw: Path, wheel: Path) -> None:
    licenses = staging / "licenses"
    licenses.mkdir(parents=True, exist_ok=True)

    python_license = staging / "python" / "LICENSE.txt"
    if python_license.exists():
        shutil.copy2(python_license, licenses / "Python-LICENSE.txt")

    shutil.copy2(INSTALLER_DIR / "assets" / "LLVM-LICENSE.txt", licenses / "LLVM-LICENSE.txt")

    with zipfile.ZipFile(wheel) as bundle:
        for name in bundle.namelist():
            if name.startswith("llvmlite-") and "/LICENSE" in name:
                target = licenses / Path(name).name.replace("LICENSE", "llvmlite-LICENSE", 1)
                target.write_bytes(bundle.read(name))

    for package in ("gcc-libs", "mingw-w64-libraries", "mingw-w64-tools", "binutils"):
        source = mingw / "share" / "licenses" / package
        if source.is_dir():
            copy_tree(source, licenses / package)

    (licenses / "THIRD_PARTY_NOTICES.txt").write_text(
        "Nova bundles the following third-party components:\n"
        "\n"
        f"* CPython {PYTHON_VERSION} (PSF License) - https://www.python.org/\n"
        f"* llvmlite {LLVMLITE_VERSION} (BSD 2-Clause) - https://llvmlite.readthedocs.io/\n"
        "* LLVM/Clang and lld (Apache-2.0 WITH LLVM-exception) - https://llvm.org/\n"
        "  Full text: LLVM-LICENSE.txt.\n"
        "* MinGW-w64 headers, import libraries and GCC runtime\n"
        "  (permissive licenses; see the gcc-libs, mingw-w64-* and binutils\n"
        "  directories in this folder).\n"
        "\n"
        "See the individual license files in this folder for the full texts.\n",
        encoding="utf-8",
    )


def find_wix() -> str:
    on_path = shutil.which("wix")
    if on_path:
        return on_path
    candidate = Path.home() / ".dotnet" / "tools" / "wix.exe"
    if candidate.exists():
        return str(candidate)
    raise RuntimeError(
        "WiX was not found.  Install it with:\n"
        "    dotnet tool install --global wix --version 6.0.2\n"
        "    wix extension add -g WixToolset.UI.wixext/6.0.2"
    )


def ensure_ui_extension(wix: str) -> None:
    extension = Path.home() / ".wix" / "extensions" / "WixToolset.UI.wixext" / "6.0.2"
    if extension.exists():
        return
    log("Installing the WiX UI extension")
    result = subprocess.run(
        [wix, "extension", "add", "-g", UI_EXTENSION],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode != 0:
        log(result.stdout or "")
        log(result.stderr or "")
        raise RuntimeError("could not install WixToolset.UI.wixext")


def build_msi(staging: Path, output: Path) -> Path:
    wix = find_wix()
    ensure_ui_extension(wix)
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists():
        output.unlink()

    command = [
        wix,
        "build",
        str(INSTALLER_DIR / "NovaSetup.wxs"),
        "-arch",
        "x64",
        "-ext",
        UI_EXTENSION,
        "-d",
        f"Version={VERSION}",
        "-d",
        f"StagingDir={staging}",
        "-dcl",
        "high",
        "-o",
        str(output),
    ]
    log("Running WiX:")
    log("  " + " ".join(command))
    started = time.monotonic()
    result = subprocess.run(
        command,
        cwd=INSTALLER_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if result.stdout:
        log(result.stdout.rstrip())
    if result.returncode != 0:
        if result.stderr:
            log(result.stderr.rstrip())
        raise RuntimeError(f"WiX failed with exit code {result.returncode}")

    elapsed = time.monotonic() - started
    log(f"Built {output} in {elapsed:.1f}s")
    return output


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--staging-dir",
        type=Path,
        default=Path(tempfile.gettempdir()) / "nova-msi-build" / "staging",
        help="directory used to assemble the MSI payload",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=Path(tempfile.gettempdir()) / "nova-msi-cache",
        help="directory used for downloaded Python/llvmlite archives",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=INSTALLER_DIR / "dist" / f"Nova-{VERSION}-x64.msi",
        help="output MSI path",
    )
    parser.add_argument(
        "--skip-build",
        action="store_true",
        help="stage the payload but do not invoke WiX",
    )
    parser.add_argument(
        "--keep-staging",
        action="store_true",
        help="do not delete an existing staging directory first",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    staging = args.staging_dir.resolve()
    cache = args.cache_dir.resolve()
    output = args.output.resolve()

    log(f"Nova {VERSION} MSI builder")
    log(f"  staging: {staging}")
    log(f"  cache:   {cache}")
    log(f"  output:  {output}")

    if staging.exists() and not args.keep_staging:
        log("Removing old staging directory")
        shutil.rmtree(staging)
    staging.mkdir(parents=True, exist_ok=True)

    stage_python(staging, cache)
    _llvm, mingw = stage_toolchain(staging)
    stage_bin(staging)
    stage_icons(staging)
    stage_licenses(staging, mingw, llvmlite_wheel(cache))

    total = sum(path.stat().st_size for path in staging.rglob("*") if path.is_file())
    count = sum(1 for path in staging.rglob("*") if path.is_file())
    log(f"Staged {count} files, {total / (1024 * 1024):.1f} MiB")

    if args.skip_build:
        log("Skipping WiX build (--skip-build)")
        return 0

    msi = build_msi(staging, output)
    checksum = sha256(msi)
    (msi.with_suffix(msi.suffix + ".sha256")).write_text(
        f"{checksum}  {msi.name}\n",
        encoding="ascii",
    )
    log(f"SHA-256: {checksum}")
    log(f"MSI size: {msi.stat().st_size / (1024 * 1024):.1f} MiB")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as error:
        print(f"error: {error}", file=sys.stderr)
        raise SystemExit(1)
