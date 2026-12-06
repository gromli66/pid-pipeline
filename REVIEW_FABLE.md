править нечего

# Ревью Fable — ветка `road/sw-small`

Независимое ревью модели Fable (субагент). База `06e1e74`. Предварительно проверена вершина `f9b8a26`, финально — `17035de`, полный дифф.

## Итог
Блокирующих, 🟡 и старых дефектов не найдено.

## Что проверено
- Тесты отчёта: `tests/test_requirements_pins.py`, `tests/test_project_loader_defaults.py` и `tests/test_client_spec.py`. На `17035de` 16 passed, 2 skipped (в облаке нет `vendor/adaptagrams/linux`). Пять новых red-team тестов второго захода зелёные.
- Снятие `opencv-python` и `opencv-python-headless` из `requirements/worker.lock.txt` проверено сухим прогоном `pip install --dry-run -r requirements/worker.txt -c requirements/worker.lock.txt` (cp311/manylinux). Резолв проходит примерно за 1,5 мин, без resolution-too-deep. Транзитивные пакеты встают на 4.11.0.86, их снимает RUN в `Dockerfile.worker:69-71`.
- `-c worker.lock.txt` в слоях ensemble-boxes (`Dockerfile.worker:78`) и flower (`:146`) работает: lock копируется раньше, на `:61`, а flower наследует его через `FROM worker`. Lock не пинит numba, llvmlite, pandas, ensemble-boxes и tornado, поэтому конфликта с пинами слоя нет. numpy 1.26.4, celery 5.6.3 и kombu 5.6.2 удерживаются.
- Умолчания `use_tta`/`binarize`: единственный проектный YAML с секцией `segmentation` (thermohydraulics) задаёт оба ключа явно `false`.
- Пин shapely в клиенте совпадает с `worker.txt`, `dev.txt` и `constraints-ci.txt`.
- Гейт `suite_baseline.py --check --fast` на `17035de` дал тот же вывод, что прогон базы в той же облачной среде; новых красных нет.

## Не проверено
- Настоящий `docker build` и резолв pip для новых слоёв с `-c`: в облаке нет docker. Здесь полагаемся на имитацию автора.
- Сборка PyInstaller: спеки исполнялись только с заглушками.
