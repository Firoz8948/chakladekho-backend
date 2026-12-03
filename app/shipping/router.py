from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request

from app.auth.dependencies import get_current_user
from app.config import settings

from . import service
from .schemas import CreateShipmentRequest

router = APIRouter()


@router.post("/shadowfax/webhook")
async def shadowfax_webhook(
    request: Request,
    authorization: str | None = Header(default=None),
):
    """Shadowfax push callback — configure this URL in Shadowfax Client Portal."""
    expected = (settings.SHADOWFAX_WEBHOOK_TOKEN or "").strip()
    if expected:
        token = (authorization or "").replace("Token ", "").strip()
        if token != expected:
            raise HTTPException(status_code=401, detail="Invalid webhook token")

    body = await request.json()
    from app.shipping import shadowfax

    return await shadowfax.handle_shadowfax_webhook(body)


@router.post("/create-shipment")
async def create_shipment(
    payload: CreateShipmentRequest, user: dict = Depends(get_current_user)
):
    return await service.create_shipment(payload.order_id)


@router.get("/track/{order_id}")
async def track(order_id: str, user: dict = Depends(get_current_user)):
    return await service.track_shipment(order_id)


@router.get("/rates")
async def rates(
    pickup_pincode: str = Query(...),
    delivery_pincode: str = Query(...),
    weight: float = Query(0.5),
    cod: bool = Query(False),
):
    return await service.get_rates(pickup_pincode, delivery_pincode, weight, cod)


@router.post("/cancel/{order_id}")
async def cancel(order_id: str, user: dict = Depends(get_current_user)):
    return await service.cancel_shipment(order_id)
