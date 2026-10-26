from django.db import migrations, models


class Migration(migrations.Migration):
    """Add the unique constraint on unversioned membership without blocking the table."""

    atomic = False  # CREATE/DROP INDEX CONCURRENTLY cannot run in a transaction.

    dependencies = [
        ("core", "0164_repository_versioned"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddConstraint(
                    model_name="repositorycontent",
                    constraint=models.UniqueConstraint(
                        condition=models.Q(("version_added__isnull", True)),
                        fields=("repository", "content"),
                        name="unique_unversioned_repository_content",
                    ),
                ),
            ],
            database_operations=[
                # An interrupted concurrent build leaves an invalid index behind, drop it first
                migrations.RunSQL(
                    sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS "unique_unversioned_repository_content"'
                    ),
                    reverse_sql=migrations.RunSQL.noop,
                ),
                # The constraint is a partial unique index in PostgreSQL. Built concurrently, so
                # core_repositorycontent stays readable and writable during the build. The build
                # waits for every open transaction on core_repositorycontent, so the migration can
                # sit behind long-running tasks; it blocks nothing while it waits.
                migrations.RunSQL(
                    sql=(
                        "CREATE UNIQUE INDEX CONCURRENTLY "
                        '"unique_unversioned_repository_content" '
                        'ON "core_repositorycontent" ("repository_id", "content_id") '
                        'WHERE "version_added_id" IS NULL'
                    ),
                    reverse_sql=(
                        'DROP INDEX CONCURRENTLY IF EXISTS "unique_unversioned_repository_content"'
                    ),
                ),
            ],
        ),
    ]
