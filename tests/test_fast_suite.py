# -*- coding: utf-8 -*-
"""Быстрый режим гейта: `suite_baseline.py --check --fast` (пункт 55 плана работ 17.10).

Полный прогон одним процессом идёт ~19 мин, из них ~17.5 — UI-наборы, которые
в одном процессе замедляют друг друга; не-UI часть — 70 с, каждый файл
`tests/ui` своим процессом ×8 — 61–64 с при том же составе красных (замер
2026-10-17, `MEASUREMENTS §152`). Режим режет прогон на части — и получает
свои способы солгать: часть потерялась, повисла или умерла, а склейка
выглядит здоровой. Тесты чистые: pytest подменён, внутрь себя его не зовут.
"""
import sys

import pytest

from tools import suite_baseline as sb

COLLECT = """\
tests/test_alpha.py::test_one
tests/test_beta.py::TestX::test_two
tests/ui/test_gamma.py::test_three
tests/ui/test_delta.py::test_four

4 tests collected in 1.00s
"""

ALPHA = "tests/test_alpha.py::test_one"
GAMMA = "tests/ui/test_gamma.py::test_three"

NON_UI_RUN = (f"FAILED {ALPHA} - AssertionError\n1 failed, 1 passed in 1.00s\n", 1)
# ⛔ Часть, в которой ВСЕ тесты упали ошибкой, закрывается строкой без слов
# `passed`/`failed` — `1 error in 0.50s`. Полному прогону такое не грозит
# (зелёные есть всегда), а прогону по файлу грозит, и разбор итоговой строки
# полного режима счёл бы такую часть оборванной.
GAMMA_RUN = (f"ERROR {GAMMA} - ValueError\n1 error in 0.50s\n", 1)
DELTA_RUN = ("1 passed in 0.40s\n", 0)

BASE = {
    "recorded": "2026-10-17",
    "platform": "win32",
    "collected": 4,
    "min_collected": 1,
    "totals": {"failed": 1, "passed": 2, "errors": 1},
    "red": [ALPHA, GAMMA],
}


def _stand(monkeypatch, parts=None, base=BASE):
    """pytest подменён: сбор — `COLLECT`, части — по файлу в аргументах.

    Возвращает список аргументов всех вызовов: по нему видно, какие части
    реально пошли отдельными процессами.
    """
    runs = {"--ignore=tests/ui": NON_UI_RUN,
            "tests/ui/test_gamma.py": GAMMA_RUN,
            "tests/ui/test_delta.py": DELTA_RUN}
    runs.update(parts or {})
    calls = []

    def fake_pytest(args, timeout=None):
        calls.append(list(args))
        if "--collect-only" in args:
            return COLLECT, 0
        for key, result in runs.items():
            if key in args:
                return result
        raise AssertionError(f"неожиданная часть: {args}")

    monkeypatch.setattr(sb, "_pytest", fake_pytest)
    monkeypatch.setattr(sb, "_load_baseline", lambda: dict(base))
    monkeypatch.setattr(sb, "local_corpus_uids", lambda: set())
    return calls


def test_red_lists_of_all_processes_are_merged(monkeypatch, capsys):
    """Красные и счётчики всех частей сводятся в один прогон без потерь.

    Не-UI — ОДНИМ процессом (там 70 с, резать незачем), каждый UI-файл —
    своим: ровно это и снимает взаимное торможение UI-наборов.
    """
    calls = _stand(monkeypatch)

    red, totals, run_text, run_rc = sb.run_fast(COLLECT)
    assert red == {ALPHA, GAMMA}
    assert totals == {"failed": 1, "passed": 2, "errors": 1}
    assert run_rc == 1
    assert sb.verdict(red, totals, run_rc) == []

    runs = [c for c in calls if "--collect-only" not in c]
    assert sum("--ignore=tests/ui" in c for c in runs) == 1, "не-UI часть обязана идти одним процессом"
    assert sorted(a for c in runs for a in c if a.startswith("tests/ui/")) == [
        "tests/ui/test_delta.py", "tests/ui/test_gamma.py"], "каждый UI-файл — своим процессом"

    assert sb.cmd_check(fast=True) == 0
    assert "[OK] новых красных нет" in capsys.readouterr().out


def test_new_red_in_a_ui_part_is_a_regression(monkeypatch, capsys):
    """Обратная полярность: новый красный в отдельной части — это 1, а не 2."""
    _stand(monkeypatch, {"tests/ui/test_delta.py": (
        "FAILED tests/ui/test_delta.py::test_four - AssertionError\n1 failed in 0.40s\n", 1)})

    assert sb.cmd_check(fast=True) == 1
    out = capsys.readouterr().out
    assert "[ПРОВАЛ] новые красные" in out and "tests/ui/test_delta.py::test_four" in out


#: Дамп `faulthandler` повисшего теста: имя стоит в начале блока, следом —
#: внутренности pytest, которых больше, чем длина хвоста.
HUNG_DUMP = (
    "Timeout (0:02:00)!\n"
    "Thread 0x00000b48 (most recent call first):\n"
    '  File "C:\\...\\socket.py", line 294 in accept\n'
    '  File "tests/ui/test_gamma.py", line 7 in test_three\n'
    + "".join('  File "_pytest/runner.py", line %d in pytest_runtest_call\n' % i
             for i in range(30))
)
#: Живой, но медленный тест в другой части тоже печатает дамп и идёт дальше.
SLOW_BUT_ALIVE = (
    "Timeout (0:02:00)!\n"
    '  File "tests/ui/test_delta.py", line 3 in test_four\n'
    "1 passed in 130.00s\n"
)


def test_hung_file_returns_2_with_its_name(monkeypatch, capsys):
    """Повисшая часть — «судить нечем» (2) с ИМЕНЕМ повисшего теста.

    ⛔ Маркеров `Timeout (` в склейке может быть несколько: живой, но
    медленный тест соседней части печатает свой дамп. Окно `crash_excerpt`
    берёт ПОСЛЕДНИЙ маркер, поэтому части с отказом обязаны стоять в склейке
    последними, иначе стенд назовёт не тот тест.
    """
    _stand(monkeypatch, {"tests/ui/test_gamma.py": (HUNG_DUMP, sb.RC_HUNG),
                         "tests/ui/test_delta.py": (SLOW_BUT_ALIVE, 0)})

    assert sb.cmd_check(fast=True) == 2
    out = capsys.readouterr().out
    assert "[СУДИТЬ НЕЧЕМ]" in out and sb.MARK_UNJUDGED_HANG in out
    assert "tests/ui/test_gamma.py" in out and "test_three" in out
    assert f"{sb.FAST_PART_TIMEOUT} с" in out, "назван чужой потолок — у части свой"
    assert "[ПРОВАЛ]" not in out


@pytest.mark.parametrize("run_rc", [3221225477, 2])
def test_crashed_file_returns_2(monkeypatch, capsys, run_rc):
    """Умершая часть (access violation) или сломанный сбор файла — 2, состав не сравнивается.

    Её красные не разобраны, поэтому без короткого замыкания они выглядели бы
    «позеленевшими» — та же ложь, что GATE-8 снял у полного прогона.
    """
    _stand(monkeypatch, {"tests/ui/test_gamma.py": (
        "tests/ui/test_gamma.py Windows fatal exception: access violation\n", run_rc)})

    assert sb.cmd_check(fast=True) == 2
    out = capsys.readouterr().out
    assert "[СУДИТЬ НЕЧЕМ]" in out and str(run_rc) in out and "tests/ui/test_gamma.py" in out
    assert "[позеленело]" not in out and "[ПРОВАЛ]" not in out


def test_collected_equals_collect_only(monkeypatch, capsys):
    """Части покрывают весь сбор, а прогнано не меньше, чем собрано.

    Своя ложь режима: файл, который в отдельном процессе не собрал ничего
    (`no tests ran`, код 5), не даёт ни красных, ни счётчиков — склейка
    выглядит здоровой. Ловится только сверкой «прогнано против собрано».
    """
    assert sb.fast_parts(COLLECT) == [["tests", "--ignore=tests/ui"],
                                      ["tests/ui/test_delta.py"], ["tests/ui/test_gamma.py"]]

    _stand(monkeypatch, {"tests/ui/test_delta.py": ("no tests ran in 0.01s\n", 5)})
    assert sb.cmd_check(fast=True) == 2
    out = capsys.readouterr().out
    assert "[СУДИТЬ НЕЧЕМ]" in out and "прогнано 3 из собранных 4" in out


def test_part_timeout_sits_between_one_test_and_the_full_run():
    """Окно одного теста < потолок части < потолок полного прогона.

    Левое — чтобы дамп успел назвать кадр (как у полного режима), правое —
    чтобы зависание в быстром режиме стоило минуты, а не полчаса.
    """
    assert sb.TEST_TIMEOUT < sb.FAST_PART_TIMEOUT < sb.RUN_TIMEOUT


def test_baseline_is_written_by_the_full_run_only(monkeypatch):
    """`--check --fast` доходит до быстрого режима, а база — только полным прогоном.

    Быстрый не видит крахов Qt «в компании» (1-42, 1-46), поэтому эталоном
    служить не может — он с эталоном только сверяется.
    """
    seen = []

    def fake_check(fast=False):
        seen.append(fast)
        return 0

    monkeypatch.setattr(sb, "cmd_check", fake_check)
    monkeypatch.setattr(sys, "argv", ["suite_baseline.py", "--check", "--fast"])
    assert sb.main() == 0 and seen == [True]

    monkeypatch.setattr(sys, "argv", ["suite_baseline.py", "--write-baseline", "--fast"])
    with pytest.raises(SystemExit):
        sb.main()
