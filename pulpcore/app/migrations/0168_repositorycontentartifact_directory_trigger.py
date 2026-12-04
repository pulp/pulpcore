from django.db import migrations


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
        ("core", "0167_repositorycontentartifact_tombstone_trigger"),
    ]

    operations = [
        migrations.RunSQL(sql=DIRECTORY_TRIGGER_UP, reverse_sql=DIRECTORY_TRIGGER_DOWN),
    ]
