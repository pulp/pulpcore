from django.db import migrations, models


# Same as rca_remove_displaced from 0166, but the displaced content's live RepositoryContent row is
# kept as a tombstone instead of being deleted, so the removal shows up in changes.
DISPLACED_TRIGGER_UP = """
CREATE OR REPLACE FUNCTION rca_remove_displaced()
  RETURNS TRIGGER
  LANGUAGE plpgsql
  AS $$
    DECLARE
      displaced_content uuid;
      still_live boolean;
    BEGIN
      SELECT content_id INTO displaced_content
        FROM core_contentartifact WHERE pulp_id = OLD.content_artifact_id;
      IF displaced_content IS NULL THEN
        RETURN NULL;
      END IF;
      SELECT EXISTS (
        SELECT 1
          FROM core_repositorycontentartifact rca
          JOIN core_contentartifact ca ON ca.pulp_id = rca.content_artifact_id
         WHERE rca.repository_id = OLD.repository_id
           AND rca.is_dir = false
           AND ca.content_id = displaced_content
      ) INTO still_live;
      IF NOT still_live THEN
        UPDATE core_repositorycontent
           SET removed_seq = nextval('core_repositorycontent_change_seq')
         WHERE repository_id = OLD.repository_id
           AND content_id = displaced_content
           AND version_added_id IS NULL
           AND removed_seq IS NULL;
      END IF;
      RETURN NULL;
    END;
  $$
;
"""

DISPLACED_TRIGGER_DOWN = """
CREATE OR REPLACE FUNCTION rca_remove_displaced()
  RETURNS TRIGGER
  LANGUAGE plpgsql
  AS $$
    DECLARE
      displaced_content uuid;
      still_live boolean;
    BEGIN
      SELECT content_id INTO displaced_content
        FROM core_contentartifact WHERE pulp_id = OLD.content_artifact_id;
      IF displaced_content IS NULL THEN
        RETURN NULL;
      END IF;
      SELECT EXISTS (
        SELECT 1
          FROM core_repositorycontentartifact rca
          JOIN core_contentartifact ca ON ca.pulp_id = rca.content_artifact_id
         WHERE rca.repository_id = OLD.repository_id
           AND rca.is_dir = false
           AND ca.content_id = displaced_content
      ) INTO still_live;
      IF NOT still_live THEN
        DELETE FROM core_repositorycontent
         WHERE repository_id = OLD.repository_id
           AND content_id = displaced_content
           AND version_added_id IS NULL;
      END IF;
      RETURN NULL;
    END;
  $$
;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0166_repositorycontentartifact"),
    ]

    operations = [
        migrations.RunSQL(
            "CREATE SEQUENCE core_repositorycontent_change_seq",
            reverse_sql="DROP SEQUENCE core_repositorycontent_change_seq",
        ),
        migrations.RemoveConstraint(
            model_name="repositorycontent",
            name="unique_unversioned_repository_content",
        ),
        migrations.AddField(
            model_name="repositorycontent",
            name="added_seq",
            field=models.BigIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="repositorycontent",
            name="removed_seq",
            field=models.BigIntegerField(null=True),
        ),
        migrations.AddIndex(
            model_name="repositorycontent",
            index=models.Index(
                condition=models.Q(("added_seq__isnull", False)),
                fields=["repository", "added_seq"],
                name="core_rc_added_seq_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="repositorycontent",
            index=models.Index(
                condition=models.Q(("removed_seq__isnull", False)),
                fields=["repository", "removed_seq"],
                name="core_rc_removed_seq_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="repositorycontent",
            constraint=models.UniqueConstraint(
                condition=models.Q(("removed_seq__isnull", True), ("version_added__isnull", True)),
                fields=("repository", "content"),
                name="unique_unversioned_repository_content",
            ),
        ),
        migrations.RunSQL(sql=DISPLACED_TRIGGER_UP, reverse_sql=DISPLACED_TRIGGER_DOWN),
    ]
