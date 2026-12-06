"""Make ``stop_abandoned`` a first-class competition_instances state.

The stop-retry guard has written ``state='stop_abandoned'`` since the first
stop_retry_limit fix, but the table never declared a legal state set. A few
"live instance" queries counted the abandoned row as an occupied platform
slot forever, and a drain timeout could leave a row nothing would ever sweep.
This migration documents the full set with a CHECK constraint (``NOT VALID``
so rows written by older builds are grandfathered) and normalizes rows a
previous build already gave up on.
"""

from alembic import op

revision = "20261113_0018"
down_revision = "20261113_0017"
branch_labels = None
depends_on = None

INSTANCE_STATES = (
    "ready",
    "running",
    "active",
    "start_pending",
    "stop_pending",
    "stopped",
    "expired",
    "stop_abandoned",
)


def upgrade():
    states = ", ".join(f"'{state}'" for state in INSTANCE_STATES)
    op.execute(
        "ALTER TABLE competition_instances "
        "DROP CONSTRAINT IF EXISTS competition_instances_state_check"
    )
    op.execute(
        f"""
        ALTER TABLE competition_instances
        ADD CONSTRAINT competition_instances_state_check
        CHECK (state IN ({states})) NOT VALID
        """
    )
    # A row whose stop budget was already exhausted would be retried once more
    # by the old code; classify it now so the new read predicates see it.
    op.execute(
        """
        UPDATE competition_instances
           SET state = 'stop_abandoned',
               updated_at = now(),
               metadata = metadata || '{"stop_abandoned_reason": "migration:stop_retry_limit"}'::jsonb
         WHERE state = 'stop_pending'
           AND (metadata->>'stop_attempts') ~ '^[0-9]+$'
           AND (metadata->>'stop_attempts')::int >= 3
        """
    )


def downgrade():
    op.execute(
        "ALTER TABLE competition_instances "
        "DROP CONSTRAINT IF EXISTS competition_instances_state_check"
    )