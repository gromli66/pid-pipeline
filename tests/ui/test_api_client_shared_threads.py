"""Red-team п. 42: общий `httpx.Client` у нити опроса и GUI-потока.

После п. 42 `APIClient` зовут из двух потоков сразу: нить опроса статуса
(`StatusProvider`) и GUI-поток (сохранение, «Подтвердить», списки). При
обрыве связи `_send` пересоздаёт клиент: закрывает старый и ставит новый.
Раньше так делал один поток, теперь — любой из двух, и:

* другой поток в окно «старый закрыт, новый ещё не поставлен» брал закрытый
  клиент и получал `RuntimeError` — не `APIError`, вызывающие его не ловят;
* оба потока, поймав один и тот же обрыв, пересоздавали клиент дважды:
  второй закрывал СВЕЖИЙ клиент первого посреди его повтора.
"""

from __future__ import annotations

import threading

import httpx
import pytest

import ui.services.api_client as api_mod
from ui.services.api_client import APIClient


class _Clients:
    """Подменяет `httpx.Client` в модуле клиента: каждый — свой номер и
    свой обработчик запросов; `on_create` вызывается при создании."""

    def __init__(self, handler, on_create=None):
        self.made: list[httpx.Client] = []
        self.handler = handler
        self.on_create = on_create
        self.real = httpx.Client

    def __call__(self, *args, **kwargs):
        index = len(self.made)
        if self.on_create is not None:
            self.on_create(index)
        kwargs["transport"] = httpx.MockTransport(
            lambda request, i=index: self.handler(i, request))
        client = self.real(*args, **kwargs)
        self.made.append(client)
        return client


def _client(monkeypatch, clients: _Clients) -> APIClient:
    monkeypatch.setattr(api_mod.httpx, "Client", clients)
    return APIClient("http://fake", timeout=5.0, max_retries=2, retry_delay=0.01)


def test_other_thread_never_gets_a_closed_client(monkeypatch):
    """Опрос поймал обрыв и пересоздаёт клиент; ровно в этот момент
    GUI-поток шлёт свой запрос — он доходит, а не падает `RuntimeError`."""
    gui_done = threading.Event()
    gui_result: dict = {}
    failed_once = threading.Event()

    def handler(index, request):
        if request.url.path == "/poll" and not failed_once.is_set():
            failed_once.set()
            raise httpx.ConnectError("обрыв", request=request)
        return httpx.Response(200, json={"ok": index})

    def gui_request():
        try:
            gui_result["response"] = client._send("GET", "/gui")
        except BaseException as exc:  # noqa: BLE001 — тест смотрит, что вылетело
            gui_result["exc"] = exc
        finally:
            gui_done.set()

    def on_create(index):
        # Пересоздание клиента после обрыва: в этот миг приходит GUI-поток.
        if index == 1:
            threading.Thread(target=gui_request, daemon=True).start()
            assert gui_done.wait(5), "запрос GUI-потока повис"

    clients = _Clients(handler, on_create)
    client = _client(monkeypatch, clients)
    assert client._send("GET", "/poll").status_code == 200
    assert "exc" not in gui_result, f"GUI-поток получил {gui_result.get('exc')!r}"
    assert gui_result["response"].status_code == 200
    client.close()


def test_one_break_renews_the_client_once(monkeypatch):
    """Оба потока стояли на одном соединении и оба поймали обрыв: клиент
    пересоздаётся один раз, свежий клиент первого потока второй не закрывает."""
    both_in = threading.Barrier(2, timeout=5)
    results: dict = {}

    def handler(index, request):
        if index == 0:
            both_in.wait()           # оба запроса в полёте на старом клиенте
            raise httpx.ReadError("обрыв", request=request)
        return httpx.Response(200, json={"client": index})

    clients = _Clients(handler)
    client = _client(monkeypatch, clients)

    def worker(name):
        try:
            results[name] = client._send("GET", f"/{name}").json()["client"]
        except BaseException as exc:  # noqa: BLE001
            results[name] = exc

    threads = [threading.Thread(target=worker, args=(n,)) for n in ("poll", "gui")]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results == {"poll": 1, "gui": 1}, results
    assert len(clients.made) == 2, f"клиент пересоздан {len(clients.made) - 1} раз"
    assert not clients.made[1].is_closed, "свежий клиент закрыт другим потоком"
    client.close()


def test_closed_client_after_close_is_an_error_not_a_retry(monkeypatch):
    """`close()` на выходе — настоящее закрытие: запрос после него не
    пересоздаёт клиент молча."""
    clients = _Clients(lambda i, r: httpx.Response(200, json={}))
    client = _client(monkeypatch, clients)
    client.close()
    with pytest.raises(RuntimeError):
        client._send("GET", "/late")
    assert len(clients.made) == 1
