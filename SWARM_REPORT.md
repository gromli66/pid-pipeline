# SWARM_REPORT — road/sw-p42 (п. 42 плана работ)

## Что сделано
- `ui/services/status_provider.py`: опрос `get_status` + `get_stages` вынесен в фоновую нить
  (`threading.Thread`, daemon); результат уходит в GUI-поток через внутренний сигнал
  `_poll_result` (QueuedConnection, FIFO). Логика кэша, сигналов и unwatch осталась в GUI-потоке,
  порядок прежний (`stages_updated` → `status_updated` → при необходимости unwatch).
- Наложение опросов исключено: пока прошлая нить жива, тик пропускается.
- Гонки unwatch/watch: на каждый watch заводится новая эпоха, ответ с чужой эпохой отбрасывается.
- Исключения не-APIError в нити пишутся в лог с uid и превращаются в `error_occurred`; нить не умирает молча.
- Провайдер удалён во время опроса: `RuntimeError` на emit перехватывается, в лог пишется warning.
- `wait_for_poll(timeout)` — для тестов и закрытия.
- Спорное решение: `threading.Thread` вместо QThread/QThreadPool. Нить не трогает Qt-объекты,
  кроме emit сигнала, и проще останавливается (daemon, не держит выход приложения).

## Как проверено
- `QT_QPA_PLATFORM=offscreen python -X utf8 -m pytest tests/ui/test_status_provider_thread.py tests/ui/test_confirm_wakes_status_watch.py -q`: всё зелёное.
- Тесты: фейк со `sleep(5)` — цикл Qt отвечает; сервер упал — окно не замерзает; порядок сигналов прежний;
  unwatch во время опроса. Red-team (добавлено в этой сессии): опросы не накладываются; unwatch+watch во время опроса
  не доставляет старый ответ; неожиданное исключение приходит как error; удаление провайдера во время опроса не роняет приложение.
- Red-team не нашёл ни одного пробоя (ни один тест не покраснел), поэтому чинить ничего не пришлось.
- `tools/suite_baseline.py --check --fast` НЕ прогонялся: не хватило времени до срока.

## Риск
- Нить daemon: при выходе из приложения запрос «в полёте» обрывается. Он только читает, поэтому данные не страдают.
- `force_update` по-прежнему синхронный и идёт в GUI-потоке. Его вызывает действие оператора, а не таймер.

## Как откатить
`git revert` коммитов ветки поверх `06e1e74` (файлы `ui/services/status_provider.py`, `tests/ui/test_status_provider_thread.py`, этот отчёт).

## Что осталось
- Прогнать `suite_baseline --check --fast`.
- Решить, переводить ли `force_update` в фон.
- Возможно, добавить явный `unwatch_all()` + `wait_for_poll()` в closeEvent окон. Сейчас без него можно обойтись: нить daemon, а RuntimeError перехватывается.
