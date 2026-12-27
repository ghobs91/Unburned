import importlib.util
from pathlib import Path

import pytest


def _load_module():
    path = Path(__file__).resolve().parents[1] / "unburned.py"
    spec = importlib.util.spec_from_file_location("unburned_drives_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_discos_externos_detects_writable_drives(tmp_path, monkeypatch):
    mod = _load_module()
    raiz = tmp_path / "drives"
    raiz.mkdir()
    disco = raiz / "Seagate 4TB"
    disco.mkdir()
    (raiz / ".hidden").mkdir()
    (raiz / "Recovery").mkdir()
    (raiz / "lost+found").mkdir()
    (raiz / "suelto.txt").write_text("x")
    (raiz / "Macintosh HD").symlink_to(tmp_path, target_is_directory=True)
    monkeypatch.setenv("UNBURNED_DRIVES_DIR", str(raiz))
    monkeypatch.setattr(mod, "config", lambda: {"carpeta": str(disco / "Unburned")})

    r = mod.discos_externos()

    assert [d["name"] for d in r["drives"]] == ["Seagate 4TB"]
    d = r["drives"][0]
    assert d["path"] == str(disco)
    assert d["target"] == str(disco / "Unburned")
    assert d["writable"] is True
    assert d["selected"] is True
    assert r["configured"] == str(disco / "Unburned")
    assert r["configured_present"] is True  # la carpeta se crea al primer libro; el disco ya existe


def test_discos_externos_missing_configured_drive(tmp_path, monkeypatch):
    mod = _load_module()
    raiz = tmp_path / "drives"
    raiz.mkdir()
    monkeypatch.setenv("UNBURNED_DRIVES_DIR", str(raiz))
    monkeypatch.setattr(mod, "config", lambda: {"carpeta": str(tmp_path / "desconectado" / "Unburned")})

    r = mod.discos_externos()

    assert r["drives"] == []
    assert r["configured_present"] is False


def test_discos_externos_multiple_roots_and_selected_detection(tmp_path, monkeypatch):
    mod = _load_module()
    r1, r2 = tmp_path / "uno", tmp_path / "dos"
    d1, d2 = r1 / "Disco A", r2 / "Disco B"
    d1.mkdir(parents=True)
    d2.mkdir(parents=True)
    (d2 / "Unburned").mkdir()
    monkeypatch.setenv("UNBURNED_DRIVES_DIR", f"{r1}:{r2}")
    monkeypatch.setattr(mod, "config", lambda: {"carpeta": str(d2 / "Unburned")})

    r = mod.discos_externos()

    assert [d["name"] for d in r["drives"]] == ["Disco A", "Disco B"]
    assert [d["selected"] for d in r["drives"]] == [False, True]
    assert r["configured_present"] is True


@pytest.mark.skipif(not hasattr(__import__("os"), "chmod"), reason="POSIX permissions only")
def test_discos_externos_marks_read_only_drive(tmp_path, monkeypatch):
    mod = _load_module()
    raiz = tmp_path / "drives"
    solo = raiz / "Solo Lectura"
    solo.mkdir(parents=True)
    solo.chmod(0o555)
    try:
        if __import__("os").access(solo, __import__("os").W_OK):
            pytest.skip("running as root; write access is always granted")
        monkeypatch.setenv("UNBURNED_DRIVES_DIR", str(raiz))
        monkeypatch.setattr(mod, "config", lambda: {})
        r = mod.discos_externos()
        assert r["drives"][0]["writable"] is False
    finally:
        solo.chmod(0o755)
