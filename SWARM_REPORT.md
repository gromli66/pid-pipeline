# SWARM_REPORT — road/sw-small (облачная проверка 06.12)

## Что сделано
- п. 7: умолчания загрузчика сегментации `use_tta`/`binarize` = False (`app/services/project_loader.py`).
- п. 33: shapely в `requirements/ui.txt` и в обе спеки PyInstaller.
- п. 53: один `opencv-contrib-python-headless==4.11.0.86` в `requirements/worker.lock.txt`; `Dockerfile.worker` снимает лишние opencv и ставит contrib заново с проверкой `cv2.ximgproc`.
- WIP b777fc5 разобран и ПРИНЯТ: чинит реальный баг — в RUN-строке Dockerfile стояли буквальные `\n` вместо переносов (sh дал бы `pip install ... n` — сборка падает); тест-страж в `tests/test_requirements_pins.py` ловит буквальный `\n` и проверяет перенос «\».

## Как проверено
- Чтение диффа; тесты веток — см. раздел «Результаты» ниже (дописано по факту прогона).
- `cv2.ximgproc` при установке по lock: см. «Результаты».

## Риск
- Низкий: умолчания и упаковка. Если кто-то полагался на неявный `use_tta=True` — поведение меняется (это и есть цель п. 7).

## Как откатить
- `git revert` нужного коммита (4518b3a п.7, f869d78 п.33, 89e1ea4 п.53, b777fc5 исправление Dockerfile).

## Что осталось
- Реальная сборка образа `docker build -f Dockerfile.worker` в облаке не выполнялась (нет docker) — проверить на машине с docker.
- `tools/suite_baseline.py --check --fast` не прогнан: в облаке нет полного окружения и срок 00:50 МСК.

## Результаты (облако, 06.12 ~21:45 UTC)
- `pytest tests/test_requirements_pins.py tests/test_project_loader_defaults.py tests/test_client_spec.py`: 11 passed, 2 skipped (нет `vendor/adaptagrams/linux` — платформенный пропуск).
- Установка по lock (`opencv-contrib-python-headless==4.11.0.86`, `numpy==1.26.4`) в чистое окружение: `cv2.__version__ == 4.11.0`, `cv2.ximgproc.thinning` доступен.
- WIP-коммит b777fc5 проверен и оставлен (не WIP по сути: тест-страж зелёный).
