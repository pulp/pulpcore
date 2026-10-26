import time

import django.db.models.deletion
from django.db import OperationalError, migrations, models, transaction

LOCK_NOT_AVAILABLE = "55P03"


def drop_not_null(apps, schema_editor):
    # DROP NOT NULL is instant but needs ACCESS EXCLUSIVE on a hot table. Each attempt is its own
    # short transaction that gives up after lock_timeout, so nothing queues behind a waiting ALTER
    # and no transaction stays open across the sleeps.
    for _ in range(60):
        try:
            with transaction.atomic(using=schema_editor.connection.alias):
                with schema_editor.connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '500ms'")
                    cursor.execute(
                        'ALTER TABLE "core_repositorycontent" '
                        'ALTER COLUMN "version_added_id" DROP NOT NULL'
                    )
            return
        except OperationalError as e:
            if getattr(e.__cause__, "sqlstate", None) != LOCK_NOT_AVAILABLE:
                raise
            time.sleep(5)
    raise RuntimeError("Could not acquire the lock on core_repositorycontent.")


def set_not_null(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            'ALTER TABLE "core_repositorycontent" ALTER COLUMN "version_added_id" SET NOT NULL'
        )


class Migration(migrations.Migration):
    # Not wrapped in a transaction, so each attempt in drop_not_null gets its own.
    atomic = False

    dependencies = [
        ("core", "0162_contentartifact_relative_path_pattern_index"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AlterField(
                    model_name="repositorycontent",
                    name="version_added",
                    field=models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.RESTRICT,
                        related_name="added_memberships",
                        to="core.repositoryversion",
                    ),
                ),
            ],
            database_operations=[
                # Only the nullability changes in the database. AlterField would also drop and
                # re-add the foreign key, re-validating every row under an ACCESS EXCLUSIVE lock.
                migrations.RunPython(drop_not_null, reverse_code=set_not_null),
            ],
        ),
    ]
