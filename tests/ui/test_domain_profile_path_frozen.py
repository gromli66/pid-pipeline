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
