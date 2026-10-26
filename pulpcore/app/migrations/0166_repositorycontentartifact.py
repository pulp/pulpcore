import django.db.models.deletion
import django_lifecycle.mixins
import pulpcore.app.models.base
import pulpcore.app.util
from django.db import migrations, models


# When the content artifact at a path is displaced (an add upserts a new one via
# INSERT ... ON CONFLICT DO UPDATE), delete the displaced content's RepositoryContent row, unless
# that content is still live at another path in the repository. Enforced in the database so no
# writer of the slot table can leave the membership inconsistent.
DISPLACED_TRIGGER_UP = """
CREATE FUNCTION rca_remove_displaced()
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

CREATE TRIGGER rca_remove_displaced_trigger
  AFTER UPDATE OF content_artifact_id
  ON core_repositorycontentartifact
  FOR EACH ROW
  WHEN (OLD.content_artifact_id IS DISTINCT FROM NEW.content_artifact_id)
  EXECUTE FUNCTION rca_remove_displaced()
;
"""

DISPLACED_TRIGGER_DOWN = """
DROP TRIGGER rca_remove_displaced_trigger ON core_repositorycontentartifact;
DROP FUNCTION rca_remove_displaced;
"""

# Maintain refcounted directory rows for the path index. On a new file (leaf) row, walk the
# ancestor directories and increment each one's child_count, creating the directory row when it is
# first seen and continuing upward only through newly created rows (an existing ancestor already
# counts the subtree). On a file removal, decrement up the chain and delete any directory row whose
# child_count reaches zero. All of it runs in the database so no writer can desynchronize the
# directory rows from the file rows. The trigger fires only for file rows (is_dir = false); the
# directory rows it writes (is_dir = true) do not re-fire it.
DIRECTORY_TRIGGER_UP = r"""
CREATE FUNCTION rca_maintain_dirs()
  RETURNS TRIGGER
  LANGUAGE plpgsql
  AS $$
    DECLARE
      cur text;
      grand text;
      gchild text;
      was_inserted boolean;
      remaining integer;
    BEGIN
      IF TG_OP = 'INSERT' THEN
        cur := NEW.parent_dir;
        WHILE cur <> '' LOOP
          grand := coalesce(substring(cur from '^(.*/)[^/]+/$'), '');
          gchild := substring(cur from '([^/]+/)$');
          INSERT INTO core_repositorycontentartifact
            (pulp_id, pulp_created, pulp_last_updated, repository_id, pulp_domain_id,
             content_artifact_id, relative_path, parent_dir, child_name, is_dir, size,
             child_count, last_modified)
          VALUES
            (gen_random_uuid(), now(), now(), NEW.repository_id, NEW.pulp_domain_id,
             NULL, cur, grand, gchild, true, NULL, 1, NEW.last_modified)
          ON CONFLICT (pulp_domain_id, repository_id, relative_path)
          DO UPDATE SET
            child_count = core_repositorycontentartifact.child_count + 1,
            last_modified = GREATEST(
              core_repositorycontentartifact.last_modified, EXCLUDED.last_modified)
          RETURNING (xmax = 0) INTO was_inserted;
          -- Stop at the first ancestor that already existed. This bounds child_count
          -- correctly (an existing ancestor already counts this subtree as one child, so
          -- ancestors above it must not be incremented). It also means a directory's
          -- last_modified reflects the most recent change to its *direct* child set, not a
          -- max over the whole subtree: a file added deep under an existing tree bumps only
          -- its nearest existing ancestor, not every ancestor up to the root. This is
          -- deliberate. Propagating last_modified all the way to the root would make every
          -- file add anywhere in the repository update the root (and near-root) directory
          -- rows, turning them into hot rows that serialize otherwise-independent concurrent
          -- adds -- the exact lock-free concurrency this index exists to preserve. The
          -- O(depth) extra single-row updates are cheap; the root-row contention is not. If
          -- subtree-accurate directory timestamps are ever required, do the child_count walk
          -- as now but continue a last_modified-only GREATEST update past this point, and
          -- accept that concurrent adds then contend on the upper directory rows.
          EXIT WHEN NOT was_inserted;
          cur := grand;
        END LOOP;
        RETURN NULL;
      ELSIF TG_OP = 'DELETE' THEN
        cur := OLD.parent_dir;
        WHILE cur <> '' LOOP
          UPDATE core_repositorycontentartifact
             SET child_count = child_count - 1
           WHERE pulp_domain_id = OLD.pulp_domain_id
             AND repository_id = OLD.repository_id
             AND relative_path = cur
             AND is_dir = true
          RETURNING child_count INTO remaining;
          IF remaining IS NULL OR remaining > 0 THEN
            EXIT;
          END IF;
          DELETE FROM core_repositorycontentartifact
           WHERE pulp_domain_id = OLD.pulp_domain_id
             AND repository_id = OLD.repository_id
             AND relative_path = cur
             AND is_dir = true;
          cur := coalesce(substring(cur from '^(.*/)[^/]+/$'), '');
        END LOOP;
        RETURN NULL;
      END IF;
      RETURN NULL;
    END;
  $$
;

CREATE TRIGGER rca_maintain_dirs_insert_trigger
  AFTER INSERT
  ON core_repositorycontentartifact
  FOR EACH ROW
  WHEN (NEW.is_dir = false)
  EXECUTE FUNCTION rca_maintain_dirs()
;

CREATE TRIGGER rca_maintain_dirs_delete_trigger
  AFTER DELETE
  ON core_repositorycontentartifact
  FOR EACH ROW
  WHEN (OLD.is_dir = false)
  EXECUTE FUNCTION rca_maintain_dirs()
;
"""

DIRECTORY_TRIGGER_DOWN = """
DROP TRIGGER rca_maintain_dirs_insert_trigger ON core_repositorycontentartifact;
DROP TRIGGER rca_maintain_dirs_delete_trigger ON core_repositorycontentartifact;
DROP FUNCTION rca_maintain_dirs;
"""


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0165_unique_unversioned_repository_content"),
    ]

    operations = [
        migrations.CreateModel(
            name="RepositoryContentArtifact",
            fields=[
                (
                    "pulp_id",
                    models.UUIDField(
                        default=pulpcore.app.models.base.pulp_uuid,
                        editable=False,
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                ("pulp_created", models.DateTimeField(auto_now_add=True)),
                ("pulp_last_updated", models.DateTimeField(auto_now=True, null=True)),
                ("relative_path", models.TextField()),
                ("parent_dir", models.TextField()),
                ("child_name", models.TextField()),
                ("is_dir", models.BooleanField(default=False)),
                ("size", models.BigIntegerField(null=True)),
                ("last_modified", models.DateTimeField(null=True)),
                ("child_count", models.PositiveIntegerField(default=0)),
                (
                    "content_artifact",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="+",
                        to="core.contentartifact",
                    ),
                ),
                (
                    "pulp_domain",
                    models.ForeignKey(
                        default=pulpcore.app.util.get_domain_pk,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="core.domain",
                    ),
                ),
                (
                    "repository",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="content_paths",
                        to="core.repository",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["repository", "parent_dir"], name="core_rca_parent_dir_idx"
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("pulp_domain", "repository", "relative_path"),
                        name="unique_repository_content_artifact_path",
                    )
                ],
            },
            bases=(django_lifecycle.mixins.LifecycleModelMixin, models.Model),
        ),
        migrations.RunSQL(sql=DISPLACED_TRIGGER_UP, reverse_sql=DISPLACED_TRIGGER_DOWN),
        migrations.RunSQL(sql=DIRECTORY_TRIGGER_UP, reverse_sql=DIRECTORY_TRIGGER_DOWN),
    ]
