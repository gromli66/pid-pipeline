# -*- coding: utf-8 -*-
"""П48, red-team: вкладки «Трубы» / «Перекрёстки» после переноса подготовки
листа в поток загрузчика.

Что ломаем:

* закрытие вкладки, пока лист ГОТОВИТСЯ (а не качается — это 1.x17);
* двойное открытие этапа, пока первая вкладка готовит лист;
* смена листа (закрыл, открыл заново) — подготовленное для первой вкладки
  не должно доехать ни до кого;
* ошибка ЗАПИСИ сохранения — флаг «сохранено» не ставится, на сервер не
  уходит старый файл прошлого сохранения;
* флаг «сохранено» после правки / отмены после сохранения;
* QImage из mask_prep не держит ссылку на освобождённый numpy-буфер
  (класс крашей 0xC0000005);
* ползунок затемнения: протяжка = один пересчёт подложки, последним значением;
* квадратная маска: правка перекрашивает плитки 512 под правкой, не лист.

Задержка — `threading.Event`, а не стенные часы (PROTOCOL §3).
"""
import gc
import os
import threading

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np                                               # noqa: E402
import pytest                                                    # noqa: E402

pytest.importorskip("PySide6")

from PySide6.QtCore import QEvent, Qt                            # noqa: E402
from PySide6.QtGui import QImage                                 # noqa: E402
from PySide6.QtWidgets import QApplication                       # noqa: E402

from tests.ui.test_tab_close_stops_threads import (             # noqa: E402
    HOLD_S, TABS, _back, _join, _open, bench, blobs, qapp,       # noqa: F401
)
from tests.ui.test_mask_tabs_download_failure import (           # noqa: E402
    _junction_server, _pipe_server, dialogs, open_junction,      # noqa: F401
    open_pipe, rasters,                                          # noqa: F401
)

MASK_TABS = ("pipe", "junction")
PREP = {
    "pipe": ("ui.editors.polyline_mask_editor", "prepare_pipe_load"),
    "junction": ("ui.editors.square_mask_editor", "prepare_junction_load"),
}


class HeldPrepare:
    """Подмена подготовки листа: первый вызов стоит на затворе.

    Помечает результат первого вызова (маска залита сплошняком), чтобы его
    можно было узнать, если он доедет не туда.
    """

    def __init__(self, monkeypatch, key):
        import importlib
        mod_name, fn_name = PREP[key]
        self.mod = importlib.import_module(mod_name)
        self.orig = getattr(self.mod, fn_name)
        self.entered = threading.Event()
        self.gate = threading.Event()
        self.calls = 0
        self.done = 0
        self.lock = threading.Lock()
        monkeypatch.setattr(self.mod, fn_name, self)

    def __call__(self, *a, **kw):
        with self.lock:
            self.calls += 1
            first = self.calls == 1
        if first:
            self.entered.set()
            self.gate.wait(HOLD_S)
        data = self.orig(*a, **kw)
        if first and data is not None:
            key = "mask_image" if "mask_image" in data else "mask1_image"
            data[key].fill(0xFFFFFFFF)                # метка «первый лист»
        with self.lock:
            self.done += 1
        return data


def _mask_of(tab):
    ed = tab._editor
    img = ed.mask_image if hasattr(ed, "mask_image") else ed.mask1_image
    return img.convertToFormat(QImage.Format.Format_ARGB32)


def _is_marker(img: QImage) -> bool:
    arr = np.frombuffer(img.constBits(), dtype=np.uint8)
    return bool((arr == 255).all())


def _finish(thread):
    assert _join(thread), "поток загрузки пережил свою вкладку"
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


# ── закрытие / двойное открытие / смена листа во время ПОДГОТОВКИ ────────


@pytest.mark.parametrize("key", MASK_TABS)
def test_close_tab_during_prepare(bench, monkeypatch, capfd, key):
    held = HeldPrepare(monkeypatch, key)
    ws, api = bench(TABS[key], hold=False)
    tab = _open(ws, key)
    thread = tab._download_thread
    assert held.entered.wait(HOLD_S), "подготовка не началась"
    capfd.readouterr()

    _back(ws)
    assert ws._active_tab is None
    held.gate.set()
    _finish(thread)
    err = capfd.readouterr().err
    assert "already deleted" not in err, err


@pytest.mark.parametrize("key", MASK_TABS)
def test_close_during_prepare_stops_without_delivering(bench, monkeypatch, key):
    """Ушёл во время подготовки → загрузчик не отдаёт результат никому
    (ни `finished`, ни `error`): получателя нет, как у остановки при
    скачивании (`Stopped`)."""
    from ui.services import artifact_downloader as ad
    held = HeldPrepare(monkeypatch, key)
    emitted = []
    orig_run = ad.ArtifactDownloader.run

    def run(self):
        self.finished.connect(lambda *_: emitted.append("finished"),
                              Qt.ConnectionType.DirectConnection)
        self.error.connect(lambda *_: emitted.append("error"),
                           Qt.ConnectionType.DirectConnection)
        return orig_run(self)

    monkeypatch.setattr(ad.ArtifactDownloader, "run", run)
    ws, api = bench(TABS[key], hold=False)
    tab = _open(ws, key)
    thread = tab._download_thread
    assert held.entered.wait(HOLD_S)
    _back(ws)
    held.gate.set()
    _finish(thread)
    assert emitted == [], f"закрытая вкладка: загрузчик всё равно испустил {emitted}"


@pytest.mark.parametrize("key", MASK_TABS)
def test_double_open_during_prepare(bench, monkeypatch, key):
    """Второй клик по этапу, пока первая вкладка готовит лист: первая
    закрывается, её поток кончается, вторая открывает СВОЙ лист."""
    held = HeldPrepare(monkeypatch, key)
    ws, api = bench(TABS[key], hold=False)
    first = _open(ws, key)
    t1 = first._download_thread
    assert held.entered.wait(HOLD_S)

    second = _open(ws, key)                       # второй клик
    QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    t2 = second._download_thread
    assert ws._active_tab is second
    _finish(t2)
    held.gate.set()
    _finish(t1)
    QApplication.sendPostedEvents(second, QEvent.Type.MetaCall)
    QApplication.processEvents()
    assert second._editor is not None, "вторая вкладка не открыла лист"
    assert not _is_marker(_mask_of(second)), "во вторую вкладку доехал лист первой"
    assert ws._active_tab is second


@pytest.mark.parametrize("key", MASK_TABS)
def test_reopen_during_prepare_gets_own_sheet(bench, monkeypatch, key):
    """Закрыл во время подготовки, открыл снова (смена листа и обратно):
    подготовленное для первой вкладки не доезжает до второй."""
    held = HeldPrepare(monkeypatch, key)
    ws, api = bench(TABS[key], hold=False)
    first = _open(ws, key)
    t1 = first._download_thread
    assert held.entered.wait(HOLD_S)
    _back(ws)

    second = _open(ws, key)
    t2 = second._download_thread
    held.gate.set()
    _finish(t1)
    _finish(t2)
    QApplication.processEvents()
    assert second._editor is not None
    assert not _is_marker(_mask_of(second))


# ── ошибка записи сохранения ─────────────────────────────────────────────


def _edit(tab, key):
    ed = tab._editor
    if key == "pipe":
        from PySide6.QtCore import QPointF
        ed._rect_start = QPointF(30, 30)
        ed._finish_rect_erase(QPointF(390, 290))
    else:
        ed.current_class = 1
        ed.add_square(300, 150)


def _open_tab(key, api_factory, open_pipe, open_junction, rasters):
    if key == "pipe":
        api = _pipe_server(rasters)
        tab, err = open_pipe(api)
    else:
        api = _junction_server(rasters)
        tab, err = open_junction(api)
    assert err is None and tab is not None, err
    return tab, api


@pytest.mark.parametrize("key", MASK_TABS)
def test_png_write_failure_is_not_saved(key, rasters, open_pipe, open_junction,
                                        dialogs, monkeypatch):
    """PNG не записался (диск, права) → сохранение — отказ: на сервер не
    уходит НИЧЕГО (в том числе файл прошлого удачного сохранения), флаг
    «сохранено» не стоит, при закрытии спросят."""
    tab, api = _open_tab(key, None, open_pipe, open_junction, rasters)
    save = tab._save_mask if key == "pipe" else tab._save_masks
    _edit(tab, key)
    assert save() is True                         # прошлое удачное сохранение
    before = dict(api.blobs)
    api.saves.clear()

    _edit(tab, key)                               # новая правка
    monkeypatch.setattr(QImage, "save", lambda self, *a, **kw: False)
    assert save() is False, "незаписанный PNG сочтён сохранением"
    assert api.saves == [], f"на сервер ушло {api.saves} — старый файл прошлого раза"
    assert api.blobs == before
    assert tab._saved is False
    assert tab.has_unsaved_changes() is True


@pytest.mark.parametrize("key", MASK_TABS)
def test_edit_after_save_is_unsaved(key, rasters, open_pipe, open_junction, dialogs):
    tab, api = _open_tab(key, None, open_pipe, open_junction, rasters)
    save = tab._save_mask if key == "pipe" else tab._save_masks
    assert tab.has_unsaved_changes() is False
    _edit(tab, key)
    assert tab.has_unsaved_changes() is True
    assert save() is True
    assert tab.has_unsaved_changes() is False
    _edit(tab, key)
    assert tab.has_unsaved_changes() is True, "правка после сохранения не видна"


@pytest.mark.parametrize("key", MASK_TABS)
def test_undo_after_save_is_unsaved(key, rasters, open_pipe, open_junction, dialogs):
    """Сохранил, Ctrl+Z → на сервере не то, что на экране → спросить."""
    tab, api = _open_tab(key, None, open_pipe, open_junction, rasters)
    save = tab._save_mask if key == "pipe" else tab._save_masks
    _edit(tab, key)
    assert save() is True
    tab._editor.undo()
    assert tab.has_unsaved_changes() is True, "отмена после сохранения не видна"


# ── буфер QImage ─────────────────────────────────────────────────────────


def _churn():
    """Перезаписать освобождённую память: мусорные массивы того же размера."""
    gc.collect()
    junk = [np.full((173, 257, 4), 7, dtype=np.uint8) for _ in range(64)]
    del junk
    gc.collect()


def test_mask_prep_images_own_their_buffers(qapp):
    from ui.editors import mask_prep as mp
    rng = np.random.default_rng(5)
    arr = rng.integers(0, 256, size=(173, 257, 4), dtype=np.uint8)
    expect = arr.copy()
    img = mp.bgra_to_qimage(arr)
    g = rng.integers(0, 256, size=(173, 257), dtype=np.uint8)
    g_expect = g.copy()
    gimg = mp.gray8_to_qimage(g[:, :])           # не-contiguous путь тоже
    gslice = mp.gray8_to_qimage(np.asfortranarray(g))
    src = mp.bgra_to_qimage(expect)
    rgba = mp.mask_to_rgba(src, 1, 2, 3)
    rgba_expect = mp.qimage_to_bgra(rgba)
    del arr, g, src
    _churn()
    assert (mp.qimage_to_bgra(img) == expect).all()
    for gi in (gimg, gslice):
        got = np.frombuffer(gi.constBits(), dtype=np.uint8).reshape(173, gi.bytesPerLine())
        assert (got[:, :257] == g_expect).all()
    assert (mp.qimage_to_bgra(rgba) == rgba_expect).all()


def test_prepared_load_images_survive_gc(qapp, tmp_path):
    """Подготовленное в потоке (и отданное в GUI) держит свои буферы."""
    from ui.editors.polyline_mask_editor import prepare_pipe_load
    from ui.editors import mask_prep as mp
    rng = np.random.default_rng(6)
    orig = rng.integers(0, 256, size=(173, 257, 4), dtype=np.uint8)
    orig[:, :, 3] = 255
    p = tmp_path / "o.png"
    assert mp.bgra_to_qimage(orig).save(str(p))
    box = {}
    t = threading.Thread(target=lambda: box.setdefault("d", prepare_pipe_load(str(p), "")))
    t.start()
    t.join(HOLD_S)
    data = box["d"]
    snap = {k: mp.qimage_to_bgra(v) for k, v in data.items() if isinstance(v, QImage)}
    del box, t
    _churn()
    for k, v in data.items():
        if isinstance(v, QImage):
            assert (mp.qimage_to_bgra(v) == snap[k]).all(), k


# ── ползунок затемнения ──────────────────────────────────────────────────


def test_darkness_slider_debounced(qapp, rasters, open_pipe, dialogs, monkeypatch):
    """Протяжка ползунка (20 тиков) → подложка пересчитана один раз,
    последним значением; значение в настройках — сразу."""
    import time
    from ui.services.ui_settings import UISettings
    from ui.widgets import appearance_panel as apm
    tab, _ = open_pipe(_pipe_server(rasters))
    calls = []
    monkeypatch.setattr(tab._editor, "set_background_darkness",
                        lambda d: calls.append(round(d, 2)))
    sliders = []

    class _P:
        def add_slider(self, title, lo, hi, cur, cb):
            sliders.append(cb)

    tab._add_bg_darkness_slider(_P())
    on_change = sliders[0]
    for v in range(40, 60):
        on_change(v)
    assert UISettings.instance().get_appearance(tab.uid, "bg_darkness", 0) == 59.0
    assert calls == [], "пересчёт на каждом тике"
    deadline = time.monotonic() + 5
    while not calls and time.monotonic() < deadline:
        QApplication.processEvents()
        time.sleep(0.01)
    assert calls == [0.59]
    assert apm.BG_DARKNESS_DEBOUNCE_MS > 0


# ── плитки квадратной маски ──────────────────────────────────────────────


def test_square_mask_tiles(qapp, rasters, open_junction, dialogs, monkeypatch):
    """Правка квадратной маски перекрашивает плитки под правкой, а не лист;
    сложенные плитки == маска."""
    from PySide6.QtGui import QPainter
    from ui.editors import square_mask_editor as sme
    tab, _ = open_junction(_junction_server(rasters))
    ed = tab._editor
    assert hasattr(ed, "_mask_tiles"), "у квадратной маски нет плиток"
    ts = sme.MASK_TILE_SIZE
    assert ts == 512
    painted = []
    for cls in (1, 2):
        for row in ed._mask_tiles[cls]:
            for item in row:
                orig = item.setPixmap

                def spy(pm, _o=orig, _i=item):
                    painted.append(_i)
                    return _o(pm)
                item.setPixmap = spy
    blob = next(b for b in ed._blobs if b["cls"] == 1)
    ed.flood_fill_delete((blob["x1"] + blob["x2"]) // 2, (blob["y1"] + blob["y2"]) // 2)
    n_tiles = sum(len(r) for r in ed._mask_tiles[1])
    assert 0 < len(painted) <= 4, f"перекрашено {len(painted)} плиток из {n_tiles}"
    # сложить плитки → маска
    for cls, mask in ((1, ed.mask1_image), (2, ed.mask2_image)):
        canvas = QImage(mask.size(), QImage.Format.Format_ARGB32)
        canvas.fill(0)
        p = QPainter(canvas)
        for row in ed._mask_tiles[cls]:
            for item in row:
                p.drawPixmap(item.pos().toPoint(), item.pixmap())
        p.end()
        assert canvas == mask.convertToFormat(QImage.Format.Format_ARGB32)


# ── сохранение в рабочем потоке ──────────────────────────────────────────


@pytest.mark.parametrize("key", MASK_TABS)
@pytest.mark.parametrize("autosave", [False, True], ids=["manual", "autosave"])
def test_save_runs_off_gui_thread(key, autosave, rasters, open_pipe, open_junction,
                                  dialogs):
    """Кодирование PNG и выгрузка — не в GUI-потоке, а GUI-цикл в это время
    крутится: выгрузка ждёт события, которое ставит таймер GUI-потока. Будь
    сохранение в GUI-потоке (или GUI заблокирован), таймер не сработал бы."""
    from PySide6.QtCore import QTimer
    tab, api = _open_tab(key, None, open_pipe, open_junction, rasters)
    save = tab._save_mask if key == "pipe" else tab._save_masks
    gui = threading.get_ident()
    seen = []
    gate = threading.Event()
    orig = api.upload_validated_mask

    def upload(uid, mask_type, file_path):
        seen.append(threading.get_ident())
        assert gate.wait(HOLD_S), "GUI-цикл стоял, пока шла выгрузка"
        return orig(uid, mask_type, file_path)

    api.upload_validated_mask = upload
    _edit(tab, key)
    QTimer.singleShot(0, gate.set)
    if autosave:
        with tab.non_interactive_save():
            ok = save()
    else:
        ok = save()
    assert ok is True
    assert seen and gui not in seen, "выгрузка шла в GUI-потоке"
    assert tab.has_unsaved_changes() is False


@pytest.mark.parametrize("key", MASK_TABS)
def test_autosave_tick_during_save_does_not_reenter(key, rasters, open_pipe,
                                                    open_junction, dialogs):
    """Тик автосейва (таймер, не ввод) приходит, пока идёт сохранение:
    второе сохранение не начинается поверх первого."""
    from PySide6.QtCore import QTimer
    tab, api = _open_tab(key, None, open_pipe, open_junction, rasters)
    save = tab._save_mask if key == "pipe" else tab._save_masks
    gate = threading.Event()
    reentry = []
    orig = api.upload_validated_mask

    def upload(uid, mask_type, file_path):
        assert gate.wait(HOLD_S)
        return orig(uid, mask_type, file_path)

    def tick():
        with tab.non_interactive_save():
            reentry.append(save())
        gate.set()

    api.upload_validated_mask = upload
    _edit(tab, key)
    QTimer.singleShot(0, tick)
    assert save() is True
    assert reentry == [False], f"повторный вход: {reentry}"


@pytest.mark.parametrize("key", MASK_TABS)
def test_operator_save_during_save_is_refused_aloud(key, rasters, open_pipe,
                                                   open_junction, dialogs):
    """Ревью 07.12: второе сохранение по жесту оператора (не тик автосейва) —
    например «Сохранить» в вопросе при закрытии окна, пока идёт первое, —
    отказывает не молча: строка статуса говорит, что сохранение уже идёт."""
    from PySide6.QtCore import QTimer
    tab, api = _open_tab(key, None, open_pipe, open_junction, rasters)
    save = tab._save_mask if key == "pipe" else tab._save_masks
    gate = threading.Event()
    reentry = []
    orig = api.upload_validated_mask

    def upload(uid, mask_type, file_path):
        assert gate.wait(HOLD_S)
        return orig(uid, mask_type, file_path)

    def second():
        reentry.append((save(), tab.status_label.text()))
        gate.set()

    api.upload_validated_mask = upload
    _edit(tab, key)
    QTimer.singleShot(0, second)
    assert save() is True
    assert len(reentry) == 1 and reentry[0][0] is False, reentry
    assert "уже идёт" in reentry[0][1], reentry
