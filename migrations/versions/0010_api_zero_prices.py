"""API prices answered as 0 (priceQty 0, no unit, no error code) are no price: the first release
stored them as a 0 EUR price. They become ``error_code = 'no_price'`` with no price.

Data only, backward compatible.

Revision ID: 0010
Revises: 0009
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE api_price_observations
        SET unit_price = NULL, error_code = 'no_price', error_message = 'no price returned (unit price 0)'
        WHERE error_code IS NULL AND (unit_price IS NULL OR unit_price = 0)
        """
    )


def downgrade() -> None:
    pass  # the 0 prices were wrong: they are not restored
