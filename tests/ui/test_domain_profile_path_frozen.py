# -*- coding: utf-8 -*-
"""П. 39: профиль привязки во вкладке текста — только явный ocr.domain_profile_path.

До п. 39 рядом с thermohydraulics.yaml лежал domain_profile.yaml (байтовая
копия _kks), и клиент подхватывал его автопоиском. В собранном клиенте это
было единственное, что работало: configs/ кладётся РЯДОМ с exe
(build_client.ps1), а рабочий каталог — `_internal`/_MEIPASS (client_main.py),
и относительный путь из YAML от cwd не разрешался. Теперь путь разрешается от
корня, где лежит configs/, — тот же _kks, что раньше был под именем копии.
"""
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from ui.tabs.ocr_binding_tab import OcrBindingTab

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "configs" / "projects" / "thermohydraulics"


def _tab(project_yaml):
    fake = SimpleNamespace(_project_config_path=str(project_yaml))
    fake._resolve_profile_path = lambda d: OcrBindingTab._resolve_profile_path(fake, d)
    return fake


@pytest.fixture
def frozen_layout(tmp_path, monkeypatch):
    """<exe>/configs/projects/thermohydraulics/…, cwd = <exe>/_internal."""
    exe = tmp_path / "PID_Client"
    dst = exe / "configs" / "projects" / "thermohydraulics"
    shutil.copytree(SRC, dst)
    internal = exe / "_internal"
    internal.mkdir()
    monkeypatch.chdir(internal)
    return dst


def test_profile_found_in_frozen_layout(frozen_layout):
    tab = _tab(frozen_layout / "thermohydraulics.yaml")
    cfg = OcrBindingTab._try_load_domain_binding_config(tab)
    assert cfg is not None, "профиль из ocr.domain_profile_path не найден рядом с exe"
    assert "equipment_code" in cfg.code_types
    p = OcrBindingTab._resolve_profile_path(
        tab, "configs/projects/thermohydraulics/domain_profile_kks.yaml")
    assert p.resolve() == (frozen_layout / "domain_profile_kks.yaml").resolve()


def test_profile_found_from_repo_cwd(monkeypatch):
    monkeypatch.chdir(ROOT)
    cfg = OcrBindingTab._try_load_domain_binding_config(_tab(SRC / "thermohydraulics.yaml"))
    assert cfg is not None and "equipment_code" in cfg.code_types


def test_no_autodetect_without_key(tmp_path, monkeypatch):
    """Ключа нет — лишний domain_profile.yaml рядом не подхватывается."""
    d = tmp_path / "configs" / "projects" / "p"
    d.mkdir(parents=True)
    (d / "p.yaml").write_text("ocr:\n  enabled: true\n", encoding="utf-8")
    shutil.copy(SRC / "domain_profile_kks.yaml", d / "domain_profile.yaml")
    monkeypatch.chdir(tmp_path)
    assert OcrBindingTab._try_load_domain_binding_config(_tab(d / "p.yaml")) is None


def test_missing_profile_is_none(tmp_path, monkeypatch):
    d = tmp_path / "configs" / "projects" / "p"
    d.mkdir(parents=True)
    (d / "p.yaml").write_text(
        "ocr:\n  domain_profile_path: configs/projects/p/nope.yaml\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    assert OcrBindingTab._try_load_domain_binding_config(_tab(d / "p.yaml")) is None
    assert os.getcwd() == str(tmp_path)


def _link_dir(link, target):
    """configs → каталог с другим именем: junction на Windows, symlink иначе."""
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(target), str(link))
    else:
        os.symlink(target, link, target_is_directory=True)


@pytest.fixture
def linked_layout(tmp_path, monkeypatch):
    """<exe>/configs — junction/symlink на <tmp>/shared_cfg, cwd = <exe>/_internal.

    resolve() раскрыл бы ссылку, и предка `configs` в пути project YAML не стало бы.
    """
    shared = tmp_path / "shared_cfg"
    shutil.copytree(SRC, shared / "projects" / "thermohydraulics")
    exe = tmp_path / "PID_Client"
    exe.mkdir()
    try:
        _link_dir(exe / "configs", shared)
    except OSError as e:
        pytest.skip(f"не удалось создать junction/symlink: {e}")
    internal = exe / "_internal"
    internal.mkdir()
    monkeypatch.chdir(internal)
    yield exe
    os.rmdir(exe / "configs") if os.name == "nt" else os.unlink(exe / "configs")


def test_profile_found_via_linked_configs(linked_layout):
    y = linked_layout / "configs" / "projects" / "thermohydraulics" / "thermohydraulics.yaml"
    assert y.resolve().parts[-4] == "shared_cfg"  # ссылка действительно раскрывается
    tab = _tab(y)
    cfg = OcrBindingTab._try_load_domain_binding_config(tab)
    assert cfg is not None, "профиль не найден за junction/symlink configs"
    assert "equipment_code" in cfg.code_types
    p = OcrBindingTab._resolve_profile_path(
        tab, "configs/projects/thermohydraulics/domain_profile_kks.yaml")
    assert p == linked_layout / "configs" / "projects" / "thermohydraulics" / "domain_profile_kks.yaml"


def test_profile_found_from_exe_dir_when_frozen(linked_layout, monkeypatch, tmp_path):
    """Project YAML вне configs/ (нет предка `configs`) — ищется от каталога exe."""
    import sys
    other = tmp_path / "elsewhere"
    other.mkdir()
    shutil.copy(SRC / "thermohydraulics.yaml", other / "thermohydraulics.yaml")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(linked_layout / "PID_Client.exe"))
    p = OcrBindingTab._resolve_profile_path(
        _tab(other / "thermohydraulics.yaml"),
        "configs/projects/thermohydraulics/domain_profile_kks.yaml")
    assert p == linked_layout / "configs" / "projects" / "thermohydraulics" / "domain_profile_kks.yaml"


REL = Path("configs/projects/p/nope.yaml")
_MOD_ROOT = Path(os.path.abspath(sys.modules[OcrBindingTab.__module__].__file__)).parents[2]


@pytest.fixture
def nested_layout(tmp_path, monkeypatch):
    """YAML под двумя предками `configs` (ближний — inner), cwd отдельно."""
    monkeypatch.delattr(sys, "frozen", raising=False)
    inner = tmp_path / "outer" / "configs" / "inner"
    d = inner / "configs" / "projects" / "p"
    d.mkdir(parents=True)
    y = d / "p.yaml"
    y.write_text(f"ocr:\n  domain_profile_path: {REL.as_posix()}\n", encoding="utf-8")
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    return SimpleNamespace(yaml=y, inner=inner, cwd=cwd, exe=tmp_path / "exe")


def test_candidates_order(nested_layout):
    """Ближний корень configs → каталог YAML → cwd → корень репо (не frozen)."""
    n = nested_layout
    got = OcrBindingTab._profile_candidates(_tab(n.yaml), str(REL))
    assert got == [n.inner / REL, n.yaml.parent / REL, n.cwd / REL, _MOD_ROOT / REL]


def test_candidates_order_frozen(nested_layout, monkeypatch):
    """В собранном клиенте каталог exe — после каталога YAML, до cwd."""
    n = nested_layout
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(n.exe / "PID_Client.exe"))
    got = OcrBindingTab._profile_candidates(_tab(n.yaml), str(REL))
    assert got == [n.inner / REL, n.yaml.parent / REL, n.exe / REL,
                   n.cwd / REL, _MOD_ROOT / REL]


def test_candidates_absolute_only(nested_layout):
    a = nested_layout.cwd / "abs" / "prof.yaml"
    assert OcrBindingTab._profile_candidates(_tab(nested_layout.yaml), str(a)) == [a]


def test_missing_profile_warns_with_candidates(nested_layout, caplog):
    """В warning — ровно список опробованных путей (не только путь YAML)."""
    n = nested_layout
    with caplog.at_level("WARNING", logger="ui.tabs.ocr_binding_tab"):
        assert OcrBindingTab._try_load_domain_binding_config(_tab(n.yaml)) is None
    msgs = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(msgs) == 1 and "nope.yaml" in msgs[0], msgs
    tried = msgs[0].split("пробовал: ", 1)[1].split(")", 1)[0]
    expected = [n.inner / REL, n.yaml.parent / REL, n.cwd / REL, _MOD_ROOT / REL]
    assert tried == "; ".join(str(c) for c in expected)
