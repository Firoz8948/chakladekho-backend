"""Detach rows that reference a product so the product row can be removed."""

from sqlalchemy import delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CartItem, OrderItem


async def clear_product_references(db: AsyncSession, product_id: int) -> None:
    """Remove cart lines; keep order history but drop the product FK."""
    await db.execute(delete(CartItem).where(CartItem.product_id == product_id))
    await db.execute(
        update(OrderItem)
        .where(OrderItem.product_id == product_id)
        .values(product_id=None)
    )