"""Add log_data_source table and data_source_id columns for multi-datasource support.

Revision ID: 20261209_01
Revises: 20260811_01
"""

import sqlalchemy as sa
from alembic import op

revision = "20261209_01"
down_revision = "20260811_01"
branch_labels = None
depends_on = None


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {item["name"] for item in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade() -> None:
    tables = _tables()

    if "log_data_source" not in tables:
        op.create_table(
            "log_data_source",
            sa.Column("id", sa.String(36), primary_key=True, nullable=False),
            sa.Column("tenant_id", sa.String(36), sa.ForeignKey("tenant.id"), nullable=False),
            sa.Column("name", sa.String(100), nullable=False),
            sa.Column("description", sa.Text(), nullable=False, server_default=""),
            sa.Column("source_type", sa.String(30), nullable=False, server_default="es_direct"),
            sa.Column("hosts", sa.String(1000), nullable=False),
            sa.Column("kibana_space", sa.String(100), nullable=False, server_default=""),
            sa.Column("username", sa.String(200), nullable=False, server_default=""),
            sa.Column("encrypted_password", sa.Text(), nullable=False, server_default=""),
            sa.Column("verify_certs", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("request_timeout", sa.Integer(), nullable=False, server_default="30"),
            sa.Column("is_default", sa.Boolean(), nullable=False, server_default=sa.false()),
            sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_log_data_source_tenant_id", "log_data_source", ["tenant_id"])

    if "business_line" in tables and "data_source_id" not in _columns("business_line"):
        op.add_column(
            "business_line",
            sa.Column("data_source_id", sa.String(36), nullable=True),
        )
        op.create_index("ix_business_line_data_source_id", "business_line", ["data_source_id"])

    if "discovered_index" in tables and "data_source_id" not in _columns("discovered_index"):
        op.add_column(
            "discovered_index",
            sa.Column("data_source_id", sa.String(36), nullable=True),
        )


def downgrade() -> None:
    tables = _tables()

    if "discovered_index" in tables and "data_source_id" in _columns("discovered_index"):
        op.drop_column("discovered_index", "data_source_id")

    if "business_line" in tables and "data_source_id" in _columns("business_line"):
        op.drop_index("ix_business_line_data_source_id", table_name="business_line")
        op.drop_column("business_line", "data_source_id")

    if "log_data_source" in tables:
        op.drop_index("ix_log_data_source_tenant_id", table_name="log_data_source")
        op.drop_table("log_data_source")
