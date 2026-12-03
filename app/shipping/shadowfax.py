"""Shadowfax forward (warehouse) order push + webhook handling."""

import logging
import re

import httpx
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.common import serialize_shipment, utcnow
from app.config import settings
from app.database import AsyncSessionLocal
from app.models import Order, Shipment
from app.orders.statuses import (
    SHADOWFAX_EVENT_TO_STATUS,
    should_apply_status,
)

logger = logging.getLogger("shipping.shadowfax")


def shadowfax_configured() -> bool:
    return bool((settings.SHADOWFAX_API_TOKEN or "").strip())


def _auth_header() -> dict[str, str]:
    token = (settings.SHADOWFAX_API_TOKEN or "").strip()
    return {
        "Authorization": f"Token {token}",
        "Content-Type": "application/json",
    }


def _base_url() -> str:
    return (settings.SHADOWFAX_BASE_URL or "https://dale.shadowfax.in/api").rstrip("/")


def _digits(phone: str | None) -> str:
    d = re.sub(r"\D", "", str(phone or ""))
    if len(d) >= 10:
        return d[-10:]
    return d


def _pincode(pin: str | None) -> int:
    d = re.sub(r"\D", "", str(pin or ""))[:6]
    if len(d) != 6 or d[0] == "0":
        raise HTTPException(
            status_code=400,
            detail=f"Invalid delivery pincode: {pin}",
        )
    return int(d)


def _warehouse_block() -> dict:
    pin = _pincode(settings.SHADOWFAX_WAREHOUSE_PINCODE)
    return {
        "pickup_type": "seller",
        "name": (settings.SHADOWFAX_WAREHOUSE_NAME or "ChaklaDekho").strip(),
        "contact": _digits(settings.SHADOWFAX_WAREHOUSE_PHONE),
        "address_line_1": (settings.SHADOWFAX_WAREHOUSE_ADDRESS_LINE1 or "").strip(),
        "city": (settings.SHADOWFAX_WAREHOUSE_CITY or "").strip(),
        "state": (settings.SHADOWFAX_WAREHOUSE_STATE or "").strip(),
        "pincode": pin,
    }


def _build_forward_payload(order: Order) -> dict:
    phone = _digits(order.customer_phone)
    if len(phone) != 10:
        raise HTTPException(
            status_code=400,
            detail=f"Order {order.order_id} needs a valid 10-digit phone.",
        )
    pin = _pincode(order.address_pincode)
    line1 = (order.address_line1 or "").strip()
    if not line1:
        raise HTTPException(status_code=400, detail="Order address line 1 is missing.")

    is_cod = (order.payment_method or "").lower() == "cod"
    product_value = float(order.total or order.subtotal or 0)
    cod_amount = product_value if is_cod else 0.0
    payment_mode = "cod" if is_cod and cod_amount > 0 else "prepaid"

    warehouse = _warehouse_block()
    products = []
    for idx, item in enumerate(order.items or [], start=1):
        sku_id = f"SKU-{order.order_id}-{idx}"
        products.append(
            {
                "sku_name": (item.name or "Item")[:200],
                "sku_id": sku_id[:100],
                "price": float(item.price or 0),
                "category": "Kitchen",
            }
        )
    if not products:
        products.append(
            {
                "sku_name": "Kitchen essentials",
                "sku_id": f"SKU-{order.order_id}-1",
                "price": product_value,
                "category": "Kitchen",
            }
        )

    return {
        "order_type": "warehouse",
        "customer_details": {
            "name": (order.customer_name or "Customer").strip()[:100],
            "contact": phone,
            "address_line_1": line1[:250],
            "address_line_2": (order.address_line2 or order.address_landmark or "")[:250]
            or None,
            "city": (order.address_city or "").strip()[:80],
            "state": (order.address_state or "").strip()[:80],
            "pincode": pin,
        },
        "order_details": {
            "client_order_id": order.order_id[:100],
            "product_value": round(product_value, 2),
            "payment_mode": payment_mode,
            "cod_amount": round(cod_amount, 2),
            "order_service": (settings.SHADOWFAX_ORDER_SERVICE or "Regular").strip(),
        },
        "pickup_details": warehouse,
        "return_details": {
            "return_type": "origin",
            **warehouse,
        },
        "product_details": products,
    }


async def _api_post(path: str, body: dict) -> dict:
    url = f"{_base_url()}{path}"
    async with httpx.AsyncClient(timeout=60) as client:
        resp = await client.post(url, json=body, headers=_auth_header())
    try:
        data = resp.json()
    except Exception:
        data = {"raw": resp.text}
    if resp.status_code >= 400:
        logger.error("Shadowfax HTTP %s %s", resp.status_code, data)
        detail = data.get("message") or data.get("detail") or resp.text
        raise HTTPException(status_code=502, detail=f"Shadowfax: {detail}")
    return data


def _extract_awb(api_result: dict) -> str | None:
    if not isinstance(api_result, dict):
        return None
    msg = str(api_result.get("message", "")).lower()
    if msg and msg not in ("success", "ok"):
        errors = api_result.get("errors") or api_result.get("message")
        raise HTTPException(
            status_code=502,
            detail=f"Shadowfax rejected order: {errors}",
        )
    data = api_result.get("data") or api_result
    for key in ("awb_number", "awb", "AWB"):
        val = data.get(key) if isinstance(data, dict) else None
        if val:
            return str(val)
    return None


async def _load_order(db: AsyncSession, order_id: str) -> Order | None:
    result = await db.execute(
        select(Order)
        .options(selectinload(Order.items), selectinload(Order.shipment))
        .where(Order.order_id == order_id)
    )
    return result.scalar_one_or_none()


async def push_order_to_shadowfax(
    order_id: str, *, raise_on_error: bool = True
) -> dict | None:
    if not shadowfax_configured():
        if raise_on_error:
            raise HTTPException(
                status_code=503,
                detail="Shadowfax is not configured (SHADOWFAX_API_TOKEN).",
            )
        return None

    if not (settings.SHADOWFAX_WAREHOUSE_ADDRESS_LINE1 or "").strip():
        if raise_on_error:
            raise HTTPException(
                status_code=503,
                detail="Set SHADOWFAX_WAREHOUSE_* address fields in backend env.",
            )
        return None

    async with AsyncSessionLocal() as db:
        order = await _load_order(db, order_id)
        if not order:
            raise HTTPException(status_code=404, detail="Order not found")

        payload = _build_forward_payload(order)
        logger.info("Shadowfax create order %s pin=%s", order.order_id, payload["customer_details"]["pincode"])
        api_result = await _api_post("/v3/clients/orders/", payload)
        logger.info("Shadowfax response %s: %s", order.order_id, api_result)

        awb = _extract_awb(api_result)
        shipment = order.shipment
        if not shipment:
            shipment = Shipment(order_db_id=order.id, order_id=order.order_id)
            db.add(shipment)

        if awb:
            shipment.awb_code = awb
            shipment.courier_name = "Shadowfax"
            shipment.shadowfax_awb = awb
            shipment.tracking_url = shipment.tracking_url or f"https://tracker.shadowfax.in/#/{awb}"

        shipment.status = "sent_to_shadowfax"
        shipment.updated_at = utcnow()

        if order.order_status not in ("cancelled", "delivered"):
            order.order_status = "sent_to_shadowfax"
        order.updated_at = utcnow()

        await db.commit()
        await db.refresh(order, ["items", "shipment"])
        return serialize_shipment(shipment)


async def handle_shadowfax_webhook(body: dict) -> dict:
    """Apply Shadowfax push callback to order + shipment."""
    client_order_id = body.get("order_id") or body.get("client_order_id")
    awb = body.get("awb_number")
    event = (body.get("event") or body.get("status_id") or "").strip().lower()
    if not client_order_id:
        return {"ok": False, "detail": "missing order_id"}

    new_status = SHADOWFAX_EVENT_TO_STATUS.get(event)
    if not new_status:
        logger.info("Shadowfax webhook ignored event=%s order=%s", event, client_order_id)
        return {"ok": True, "ignored": event}

    async with AsyncSessionLocal() as db:
        result = await db.execute(
            select(Order)
            .options(selectinload(Order.shipment))
            .where(Order.order_id == str(client_order_id))
        )
        order = result.scalar_one_or_none()
        if not order:
            logger.warning("Shadowfax webhook unknown order %s", client_order_id)
            return {"ok": False, "detail": "order not found"}

        if awb and order.shipment:
            order.shipment.awb_code = str(awb)
            order.shipment.shadowfax_awb = str(awb)
            order.shipment.courier_name = "Shadowfax"
        if order.shipment:
            order.shipment.status = event or order.shipment.status
            order.shipment.updated_at = utcnow()

        if should_apply_status(order.order_status, new_status):
            order.order_status = new_status
            order.updated_at = utcnow()

        await db.commit()

        if new_status == "delivered":
            try:
                from app.orders.notifications import notify_order_delivered

                await notify_order_delivered(
                    customer_phone=order.customer_phone,
                    customer_name=order.customer_name,
                    order_id=order.order_id,
                )
            except Exception as exc:
                logger.warning("Delivered notify failed: %s", exc)

    return {"ok": True, "order_id": client_order_id, "status": new_status, "event": event}