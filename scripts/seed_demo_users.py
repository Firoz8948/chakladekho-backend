"""
Local-only demo users + orders for admin Users page UI testing.

Run manually:
  python scripts/seed_demo_users.py

Skipped when ENVIRONMENT=production (unless SEED_DEMO_USERS_FORCE=1).
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import func, select

from app.config import settings
from app.database import AsyncSessionLocal
from app.models import Order, OrderItem, User
from app.orders.models import generate_order_id

DEMO_PHONE_PREFIX = "99999000"
DEMO_USERS = [
    ("Local Demo User 1", f"{DEMO_PHONE_PREFIX}01", 1),
    ("Local Demo User 2", f"{DEMO_PHONE_PREFIX}02", 2),
    ("Local Demo User 3", f"{DEMO_PHONE_PREFIX}03", 3),
    ("Local Demo User 4", f"{DEMO_PHONE_PREFIX}04", 0),
    ("Local Demo User 5", f"{DEMO_PHONE_PREFIX}05", 0),
    ("Local Demo User 6", f"{DEMO_PHONE_PREFIX}06", 0),
]


def _guard_environment() -> None:
    import os

    if settings.ENVIRONMENT == "production" and os.environ.get("SEED_DEMO_USERS_FORCE") != "1":
        print("Refusing to run: ENVIRONMENT=production. Set SEED_DEMO_USERS_FORCE=1 to override.")
        sys.exit(1)


async def _upsert_user(db, name: str, phone: str) -> User:
    result = await db.execute(select(User).where(User.phone == phone))
    user = result.scalar_one_or_none()
    if user:
        user.name = name
        return user
    user = User(
        name=name,
        phone=phone,
        email=f"demo{phone[-2:]}@local.test",
        address_line1="12 Demo Street",
        address_city="Pune",
        address_state="Maharashtra",
        address_pincode="411001",
        role="customer",
        is_active=True,
    )
    db.add(user)
    await db.flush()
    return user


async def _create_order(db, user: User, seq: int) -> None:
    order = Order(
        order_id=f"{generate_order_id()}-L{user.id}-{seq}",
        customer_name=user.name or "Demo",
        customer_phone=user.phone or "",
        customer_email=user.email,
        address_line1=user.address_line1 or "Demo address",
        address_city=user.address_city or "Pune",
        address_state=user.address_state or "Maharashtra",
        address_pincode=user.address_pincode or "411001",
        subtotal=499.0,
        shipping_charge=0.0,
        discount_amount=0.0,
        total=499.0,
        payment_method="cod",
        payment_status="pending",
        order_status="processing",
        user_id=user.id,
    )
    db.add(order)
    await db.flush()
    db.add(
        OrderItem(
            order_id=order.id,
            name="Demo Chakla",
            price=499.0,
            quantity=1,
        )
    )


async def seed_demo_users() -> None:
    _guard_environment()

    async with AsyncSessionLocal() as db:
        created_users = 0
        created_orders = 0

        for name, phone, order_count in DEMO_USERS:
            user = await _upsert_user(db, name, phone)
            created_users += 1

            have = (
                await db.execute(
                    select(func.count(Order.id)).where(Order.user_id == user.id)
                )
            ).scalar() or 0

            for n in range(int(have) + 1, order_count + 1):
                await _create_order(db, user, n)
                created_orders += 1

        await db.commit()
        print(
            f"Demo users ready ({created_users} users, {created_orders} new orders this run)."
        )
        print("Phones 9999900001–9999900006 — users 1–3 have 1/2/3 orders; 4–6 have none.")


if __name__ == "__main__":
    asyncio.run(seed_demo_users())