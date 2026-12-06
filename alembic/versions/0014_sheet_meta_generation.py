"""Sheet metadata and sheet generation (nullable columns only)

Revision ID: 0014_sheet_meta_generation
Revises: 0013_add_prtx

План работ: Ф1-Д.4 (метаданные листа, red-team С14 15.10) + В4 16.10 (поколение
листа, п. 25). Только колонки, допускающие NULL, в таблице `diagrams`:

- station, station_profile_version — станция листа и версия её профиля (В10:
  в фазе 1 версия профиля остаётся NULL);
- verified_detection / verified_graph / verified_binding — флаги «лист проверен
  полностью» по этапам (Ф1-Д.3; ставит оператор);
- sheet_type, designation_type — тип листа (скан/растр/вектор) и тип обозначений
  (KKS/станционные теги/ISA) СТРОКОЙ, не перечислением (В9 16.10);
- generation — поколение листа (В4): растёт при откате, переоткрытии CVAT,
  сохранении рамки; задача, начавшая работу в старом поколении, свои записи
  не коммитит (`worker/utils/generation_guard.py`).

⛔ Без новых значений перечислений и без `ALTER TYPE`: откат релиза безопасен —
старый код новые колонки просто не читает, а `downgrade` их снимает целиком.

Downgrade на данных (red-team п. 25): отметки «проверено» ставит оператор руками,
снять их молча — потерять его труд. Поэтому перед снятием колонок непустые
значения копируются в `diagrams_meta_0014_backup` (WARNING с числом листов), а
повторный `upgrade` их возвращает и таблицу-копию удаляет. Нет данных — нет и
таблицы-копии: на чистой БД миграция ведёт себя как прежде.
"""

import logging

import sqlalchemy as sa
from alembic import op

logger = logging.getLogger("alembic.runtime.migration")

revision = "0014_sheet_meta_generation"
down_revision = "0013_add_prtx"
branch_labels = None
depends_on = None

# (имя, тип) — один список на upgrade и downgrade, чтобы они не разъехались.
COLUMNS = (
    ("station", sa.String(length=100)),
    ("station_profile_version", sa.Integer()),
    ("verified_detection", sa.Boolean()),
    ("verified_graph", sa.Boolean()),
    ("verified_binding", sa.Boolean()),
    ("sheet_type", sa.String(length=32)),
    ("designation_type", sa.String(length=32)),
    ("generation", sa.Integer()),
)


#: Таблица-копия значений новых колонок на время отката миграции.
BACKUP = "diagrams_meta_0014_backup"


def _has_backup(bind) -> bool:
    return BACKUP in sa.inspect(bind).get_table_names()


def upgrade() -> None:
    for name, type_ in COLUMNS:
        op.add_column("diagrams", sa.Column(name, type_, nullable=True))
    bind = op.get_bind()
    if not _has_backup(bind):
        return
    # Вернуть то, что сохранил downgrade (коррелированный UPDATE — один и тот же
    # SQL на Postgres и SQLite).
    for name, _type in COLUMNS:
        op.execute(
            f"UPDATE diagrams SET {name} = "
            f"(SELECT b.{name} FROM {BACKUP} b WHERE b.uid = diagrams.uid) "
            f"WHERE uid IN (SELECT uid FROM {BACKUP})"
        )
    restored = bind.execute(sa.text(f"SELECT count(*) FROM {BACKUP}")).scalar()
    op.drop_table(BACKUP)
    logger.warning("0014 upgrade: restored sheet metadata of %s sheets from %s", restored, BACKUP)


def downgrade() -> None:
    bind = op.get_bind()
    names = [name for name, _type in COLUMNS]
    any_set = " OR ".join(f"{name} IS NOT NULL" for name in names)
    keep = bind.execute(sa.text(f"SELECT count(*) FROM diagrams WHERE {any_set}")).scalar()
    if _has_backup(bind):
        # Прежняя копия старше текущих колонок (upgrade её не вернул) — заменяем.
        logger.warning("0014 downgrade: replacing stale %s", BACKUP)
        op.drop_table(BACKUP)
    if keep:
        op.execute(
            f"CREATE TABLE {BACKUP} AS SELECT uid, {', '.join(names)} FROM diagrams WHERE {any_set}"
        )
        logger.warning(
            "0014 downgrade: sheet metadata of %s sheets copied to %s "
            "(upgrade restores it; drop the table to discard)", keep, BACKUP,
        )
    # batch: на Postgres — обычный ALTER TABLE DROP COLUMN; на SQLite (тест
    # миграции без Postgres) — пересборка таблицы, иначе DROP COLUMN не везде есть.
    with op.batch_alter_table("diagrams") as batch:
        for name, _type in reversed(COLUMNS):
            batch.drop_column(name)
