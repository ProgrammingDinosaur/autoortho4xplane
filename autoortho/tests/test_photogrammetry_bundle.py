"""Packaging checks without importing PyInstaller or starting AutoOrtho."""
from pathlib import Path
import sys

import pytest

import build_pyinstaller as build


@pytest.mark.parametrize("system,suffix", [("win32", ".dll"), ("linux", ".so"), ("darwin", ".dylib")])
def test_bundle_must_preserve_plugin_and_both_helpers(tmp_path, system, suffix):
    src = tmp_path/"input"
    dst = tmp_path/"photogrammetry"
    src.mkdir()
    dst.mkdir()
    names = ["AutoOrthoPhoto.xpl", "aophotonight"+suffix, "aophotomesh"+suffix]
    for name in names:
        (src/name).write_bytes(name.encode())
        (dst/name).write_bytes(name.encode())
    files = build.photo_files(src, system)
    assert [f.name for f in files] == names
    build.verify_photo_bundle(dst, files, system)
    for name in names:
        (dst/name).unlink()
        with pytest.raises(FileNotFoundError, match=name):
            build.verify_photo_bundle(dst, files, system)
        (dst/name).write_bytes(b"changed")
        with pytest.raises(ValueError, match=name):
            build.verify_photo_bundle(dst, files, system)
        (dst/name).write_bytes(name.encode())


def test_executable_alone_is_an_incomplete_build(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    folder = Path("dist/autoortho")
    folder.mkdir(parents=True)
    (folder/("autoortho.exe" if sys.platform == "win32" else "autoortho")).write_bytes(b"executable")
    assert not build.verify_build()
