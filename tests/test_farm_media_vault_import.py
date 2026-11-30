"""The checker must resolve the vault without depending on ambient PYTHONPATH.

Regression: ``from app.vault import get_vault`` only worked when the autopilot
root happened to be on sys.path. When it was not, the import raised, creds came
back {}, and every video reported ``on_s3=unknown`` -- which reads like an auth
failure but is really a packaging bug. A silent unknown is the exact failure
mode that previously hid a real defect for a whole session.
"""

import builtins
import sys

import pytest

import farm_media_ingested as m


@pytest.fixture(autouse=True)
def _isolate_imports():
    """Stop one test's sys.path/sys.modules pollution reaching the next."""
    path_before = list(sys.path)
    mods_before = {
        k: v for k, v in sys.modules.items() if k == "app" or k.startswith("app.")
    }
    yield
    sys.path[:] = path_before
    for gone in [k for k in sys.modules if k == "app" or k.startswith("app.")]:
        sys.modules.pop(gone, None)
    sys.modules.update(mods_before)


def _fake_root(tmp_path, key_value="'v-'"):
    root = tmp_path / "autopilot"
    (root / "app").mkdir(parents=True)
    (root / "app" / "__init__.py").write_text("")
    (root / "app" / "vault.py").write_text(
        "def get_vault():\n"
        "    class V:\n"
        "        def get_value(self, k):\n"
        f"            return {key_value} + k\n"
        "    return V()\n"
    )
    return root


def test_import_get_vault_returns_working_import_untouched(tmp_path, monkeypatch):
    """When app.vault already imports, the resolver returns it and leaves sys.path alone.

    Guards against the resolver gratuitously mutating sys.path, which would make
    module resolution depend on call order.
    """
    import types

    monkeypatch.setenv("TRUESIGHT_AUTOPILOT_ROOT", str(tmp_path))
    monkeypatch.setattr(m.os.path, "exists", lambda p: True)
    path_before = list(sys.path)

    fake_pkg = types.ModuleType("app")
    fake_pkg.__path__ = []
    fake_vault = types.ModuleType("app.vault")
    fake_vault.get_vault = lambda: "SENTINEL"
    sys.modules["app"] = fake_pkg
    sys.modules["app.vault"] = fake_vault

    assert m._import_get_vault()() == "SENTINEL"
    assert sys.path == path_before


def test_import_get_vault_injects_root_when_import_is_blocked(tmp_path, monkeypatch):
    """If the plain import fails, the resolved root is put on sys.path."""
    import types

    monkeypatch.setenv("TRUESIGHT_AUTOPILOT_ROOT", str(tmp_path))
    monkeypatch.setattr(m.os.path, "exists", lambda p: True)
    sys.path[:] = [p for p in sys.path if p != str(tmp_path)]
    sys.modules.pop("app", None)
    sys.modules.pop("app.vault", None)

    real_import = builtins.__import__
    calls = {"n": 0}

    def _blocked(name, *a, **kw):
        # Fail the FIRST attempt, then let the real (sentinel) module resolve.
        if name == "app.vault" and calls["n"] == 0:
            calls["n"] += 1
            raise ImportError("blocked once")
        return real_import(name, *a, **kw)

    fake_pkg = types.ModuleType("app")
    fake_pkg.__path__ = []
    fake_vault = types.ModuleType("app.vault")
    fake_vault.get_vault = lambda: "SENTINEL"
    sys.modules["app"] = fake_pkg
    sys.modules["app.vault"] = fake_vault

    monkeypatch.setattr(builtins, "__import__", _blocked)

    assert m._import_get_vault()() == "SENTINEL"
    assert str(tmp_path) in sys.path


def test_import_get_vault_raises_when_nothing_found(tmp_path, monkeypatch):
    """An unimportable vault must raise, not silently return None."""
    monkeypatch.setenv("TRUESIGHT_AUTOPILOT_ROOT", str(tmp_path / "nope"))
    real_import = builtins.__import__

    def _blocked(name, *a, **kw):
        if name == "app.vault" or name.startswith("app."):
            raise ImportError("blocked for test")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _blocked)
    monkeypatch.setattr(m.os.path, "exists", lambda p: False)

    with pytest.raises(ImportError):
        m._import_get_vault()


def test_s3_credentials_returns_empty_dict_on_import_failure(monkeypatch):
    """A missing vault degrades to {} (missing) rather than raising."""

    def _boom():
        raise ImportError("nope")

    monkeypatch.setattr(m, "_import_get_vault", _boom)

    assert m._s3_credentials() == {}


def test_s3_credentials_strips_whitespace(monkeypatch):
    """Keys are stripped -- a trailing newline would break the S3 client."""

    class V:
        def get_value(self, name):
            return "  val  \n"

    monkeypatch.setattr(m, "_import_get_vault", lambda: lambda: V())

    creds = m._s3_credentials()

    assert creds["aws_access_key_id"] == "val"
    assert creds["aws_secret_access_key"] == "val"
