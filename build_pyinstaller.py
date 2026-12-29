#!/usr/bin/env python3
"""
Build script for AutoOrtho using PyInstaller.

Usage:
    python build_pyinstaller.py [--onefile] [--debug]

Options:
    --onefile   Create a single executable (slower startup, easier distribution)
    --debug     Include debug symbols and console output
"""

import subprocess
import sys
import os
import shutil
from pathlib import Path


def photo_files(directory, platform=sys.platform):
    """Require one complete build for the target. Never combine separate builds."""
    suffix = {"win32": ".dll", "linux": ".so", "darwin": ".dylib"}[platform]
    files = tuple(Path(directory)/name for name in
                  ("AutoOrthoPhoto.xpl", "aophotonight"+suffix, "aophotomesh"+suffix))
    for path in files:
        if not path.is_file() or not path.stat().st_size:
            raise FileNotFoundError(f"Missing {path}. Run tools/photogrammetry/build_plugin.py first.")
    return files


def verify_photo_bundle(directory, original=None, platform=sys.platform):
    """Check the actual output, including both slices of universal Mac builds."""
    files = photo_files(directory, platform)
    if (Path(directory) / "surface-hints-v1.bin").exists():
        raise ValueError("Surface hints must not be bundled")
    if original:
        for path, source in zip(files, original, strict=True):
            if path.read_bytes() != source.read_bytes():
                raise ValueError(f"Packaged photogrammetry binary changed: {path.name}")


def verify_windows_package(app, collected):
    """Compare the executable's actual worker code and native inputs to this build."""
    from filecmp import cmp
    import marshal
    from PyInstaller.archive.readers import CArchiveReader

    app = Path(app)
    archive = CArchiveReader(str(app / "autoortho.exe"))
    modules = archive.open_embedded_archive("PYZ.pyz")
    source = Path("autoortho")
    entry = marshal.loads(archive.extract("__main__"))
    if entry != compile((source / "__main__.py").read_bytes(), entry.co_filename, "exec"):
        raise ValueError("Wrong application entry point")
    count = 0
    for path in sorted((source / "photogrammetry").rglob("*.py")):
        parts = path.relative_to(source).with_suffix("").parts
        name = ".".join(parts[:-1] if path.stem == "__init__" else parts)
        code = modules.extract(name) if name in modules.toc else None
        if code is None or code != compile(path.read_bytes(), code.co_filename, "exec"):
            raise ValueError(f"Missing or stale embedded module: {name}")
        count += 1
    print(f"Matched entry point and {count} photogrammetry modules")

    files = app / "ao_files"
    for forbidden in ("surface-hints-v1.bin", "XPLM_64.dll"):
        if any(app.rglob(forbidden)):
            raise ValueError(f"Unexpected file in package: {forbidden}")
    for name in ("sqlite3.dll", "_sqlite3.pyd", "_zstd.pyd"):
        if not (files / name).is_file():
            raise FileNotFoundError(f"Missing packaged dependency: {name}")
    native = {Path(dest): src for dest, src, kind in collected
              if kind != "EXECUTABLE" and Path(dest).suffix.lower() in {".exe", ".dll", ".pyd", ".xpl"}}
    for dest, src in native.items():
        if not cmp(src, files / dest, shallow=False):
            raise ValueError(f"Packaged native file changed: {dest}")
    print(f"Matched {len(native)} native files")


def check_dependencies():
    """Check that required build tools are installed."""
    try:
        import PyInstaller
        print(f"✓ PyInstaller {PyInstaller.__version__} found")
    except ImportError:
        print("✗ PyInstaller not found. Install with: pip install pyinstaller")
        return False
    
    # Check that autoortho directory exists
    if not os.path.isdir('autoortho'):
        print("✗ autoortho directory not found. Run from project root.")
        return False
    print("✓ autoortho directory found")
    
    return True


def clean_build():
    """Remove previous build artifacts."""
    # build/photogrammetry holds inputs built before PyInstaller starts.
    dirs_to_clean = ['build/autoortho', 'dist']
    for d in dirs_to_clean:
        if os.path.isdir(d):
            print(f"Cleaning {d}/...")
            shutil.rmtree(d)
    
    # Remove .pyc files
    for pyc in Path('.').rglob('*.pyc'):
        pyc.unlink()
    for pycache in Path('.').rglob('__pycache__'):
        if pycache.is_dir():
            shutil.rmtree(pycache)
    
    print("✓ Build directory cleaned")


def build(onefile=False, debug=False):
    """Run PyInstaller build."""
    cmd = ['pyinstaller']
    
    if onefile:
        # Modify spec for onefile mode
        cmd.extend(['--onefile'])
        cmd.extend(['--name', 'autoortho'])
        cmd.extend(['autoortho/__main__.py'])
        
        # Add all the binaries and data manually for onefile
        # This is more complex, so we recommend using the spec file
        print("Note: --onefile mode may require manual adjustment of binaries")
    else:
        # Use the spec file (recommended)
        cmd.append('autoortho.spec')
    
    if debug:
        cmd.append('--debug=all')
    
    cmd.append('--noconfirm')  # Don't ask for confirmation
    
    print(f"Running: {' '.join(cmd)}")
    result = subprocess.run(cmd)
    
    return result.returncode == 0


def verify_build():
    """Verify the build output."""
    if sys.platform == 'win32':
        exe_path = Path('dist/autoortho/autoortho.exe')
    elif sys.platform == 'darwin':
        exe_path = Path('dist/autoortho/autoortho')
        app_path = Path('dist/AutoOrtho.app')
    else:
        exe_path = Path('dist/autoortho/autoortho')
    
    if exe_path.is_file():
        try:
            verify_photo_bundle(exe_path.parent/"ao_files"/"photogrammetry")
            if sys.platform == "darwin":
                verify_photo_bundle(app_path/"Contents"/"Frameworks"/"photogrammetry")
        except (OSError, ValueError) as exc:
            print(exc)
            return False
        print(f"✓ Executable created: {exe_path}")
        print(f"  Size: {exe_path.stat().st_size / (1024*1024):.1f} MB")
        return True
    else:
        print(f"✗ Executable not found at {exe_path}")
        return False


def main():
    import argparse
    parser = argparse.ArgumentParser(description='Build AutoOrtho with PyInstaller')
    parser.add_argument('--onefile', action='store_true', 
                        help='Create single executable')
    parser.add_argument('--debug', action='store_true',
                        help='Include debug symbols')
    parser.add_argument('--no-clean', action='store_true',
                        help='Skip cleaning previous builds')
    args = parser.parse_args()
    
    print("=" * 60)
    print("AutoOrtho PyInstaller Build")
    print("=" * 60)
    print()
    
    # Check dependencies
    if not check_dependencies():
        sys.exit(1)
    
    # Clean previous builds
    if not args.no_clean:
        clean_build()
    
    print()
    print("Building...")
    print("-" * 40)
    
    # Build
    if not build(onefile=args.onefile, debug=args.debug):
        print()
        print("✗ Build failed!")
        sys.exit(1)
    
    print()
    print("-" * 40)
    
    # Verify
    if verify_build():
        print()
        print("=" * 60)
        print("✓ Build completed successfully!")
        print("=" * 60)
        print()
        print("Output location: dist/autoortho/")
        if sys.platform == 'darwin':
            print("macOS App Bundle: dist/AutoOrtho.app/")
    else:
        sys.exit(1)


if __name__ == '__main__':
    main()

