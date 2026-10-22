# Windows MSI installer

`build_installer.py` creates a self-contained per-machine MSI for Nova.  It
does not require Python, LLVM or MinGW on the target machine: everything is
packed into the MSI.

## What the MSI installs

The default installation directory is `C:\Program Files\Nova`:

```text
Nova/
  bin/nova.cmd          launcher added to the system PATH
  python/               Python 3.10 embeddable + Nova + llvmlite
  toolchain/llvm/       clang.exe, ld.lld.exe and clang resource headers
  toolchain/mingw64/    MinGW-w64 headers and import libraries
  icons/nova.ico        generated from nova.svg
  icons/nova.svg
  licenses/
  novac.py              legacy entry point
```

The launcher sets `NOVA_HOME`, `NOVA_CLANG` and `NOVA_MINGW`, so `nova` works
from a new console without any manual environment setup.  The MSI adds the
`bin` directory to the machine `PATH` and removes it again on uninstall.

The `.nv` extension is registered as `Nova.SourceFile` with:

* default type name: `Исходный файл nova`;
* `FriendlyTypeName`: `Исходный файл nova`;
* default icon: `<install dir>\icons\nova.ico,0`.

The MSI deliberately does not choose a default editor.  Use *Open with* to
pick one; VS Code is a good choice if the bundled extension is installed.

## Build requirements

On the build machine:

* Python 3.10+
* LLVM with `clang.exe` and `ld.lld.exe` (tested with LLVM 23)
* MinGW-w64 with headers and import libraries (MSYS2 `mingw64` is tested)
* .NET SDK 8
* WiX 6.0.2 and the UI extension:

```console
dotnet tool install --global wix --version 6.0.2
wix extension add -g WixToolset.UI.wixext/6.0.2
```

If LLVM or MinGW are installed elsewhere:

```console
set NOVA_LLVM_DIR=C:\path\to\llvm
set NOVA_MINGW_DIR=C:\path\to\mingw64
```

## Build

From the repository root:

```console
make msi
```

This invokes the installer builder for the current source tree.  You can pass
its optional arguments through `MSI_ARGS`, for example:

```console
make msi MSI_ARGS="--skip-build"
```

The direct command remains available:

```console
python installer\build_installer.py
```

The script downloads the Python embeddable archive and the llvmlite wheel into
`%TEMP%\nova-msi-cache`, stages the payload in
`%TEMP%\nova-msi-build\staging`, and writes:

```text
installer\dist\Nova-0.2.0-x64.msi
installer\dist\Nova-0.2.0-x64.msi.sha256
```

The MSI is about 109 MiB (the staged payload is about 467 MiB).

Useful options:

```console
python installer\build_installer.py --skip-build
python installer\build_installer.py --staging-dir C:\short\path\staging
python installer\build_installer.py --output C:\path\Nova.msi
```

The output directory is ignored by git; the MSI is a release artifact, not
source.

## Test without installing

An administrative install extracts the MSI payload without touching the
registry or `PATH`:

```console
msiexec /a installer\dist\Nova-0.2.0-x64.msi /qn TARGETDIR=C:\Temp\NovaImage
C:\Temp\NovaImage\PFiles64\Nova\bin\nova.cmd --version
```

The real installation requires administrator rights because it writes to
`Program Files`, `HKLM\Software\Classes` and the machine `PATH`.

## Notes

* The MSI is not code-signed.  Windows SmartScreen may show a warning when it
  is downloaded from the internet.
* The bundled third-party licenses are copied into the `licenses` folder.
  `licenses\THIRD_PARTY_NOTICES.txt` lists the components.
* The icon file is kept in `assets/nova.ico` so a normal build does not need
  an SVG renderer.  It was generated from the repository's `nova.svg`.
