"""Durable plan ledger and revision-controlled steering/reset actions."""
from alembic import op

from backend.competition.schema import PLAN_SCHEMA

revision = "20261114_0020"
down_revision = "20261113_0019"
branch_labels = None
depends_on = None


def upgrade():
    for statement in PLAN_SCHEMA:
        op.execute(statement)
    op.execute("ALTER TABLE competition_control_operations DROP CONSTRAINT IF EXISTS competition_control_operations_action_check")
    op.execute("ALTER TABLE competition_control_operations ADD CONSTRAINT competition_control_operations_action_check CHECK(action IN ('pause','resume','stop','refresh','reset_exhausted'))")


def downgrade():
    op.execute("DELETE FROM competition_control_operations WHERE action='reset_exhausted'")
    op.execute("ALTER TABLE competition_control_operations DROP CONSTRAINT IF EXISTS competition_control_operations_action_check")
    op.execute("ALTER TABLE competition_control_operations ADD CONSTRAINT competition_control_operations_action_check CHECK(action IN ('pause','resume','stop','refresh'))")
    op.execute("DROP TABLE IF EXISTS competition_plans")
