"""Record audited credit support resolutions."""
import sqlalchemy as sa
from alembic import op

revision = "c5d6e7f8a9b0"
down_revision = "b4c5d6e7f8a9"
branch_labels = None
depends_on = None


def upgrade():
    # Explicit fresh PostgreSQL bootstrap creates current ORM tables before upgrading.
    op.create_table(
        "credit_support_resolutions",
        sa.Column("analysis_id", sa.String(36), sa.ForeignKey("credit_analyses.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("operator", sa.String(100), nullable=False),
        sa.Column("reason", sa.String(500), nullable=False),
        sa.Column("credits", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        if_not_exists=True,
    )


def downgrade():
    raise RuntimeError("Credit support history is financial evidence and must be retained")
