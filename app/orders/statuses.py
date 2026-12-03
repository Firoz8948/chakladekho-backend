"""Admin-facing vs customer-visible order statuses."""

# Stored on orders.order_status (admin / internal)
ADMIN_ORDER_STATUSES = [
    "pending",
    "accepted",
    "sent_to_shadowfax",
    "picked_up",
    "shipped",
    "delivered",
    "cancelled",
]

# Legacy values kept for existing rows — normalized on read for customers
LEGACY_STATUS_ALIASES = {
    "confirmed": "accepted",
    "processing": "pending",
}

CUSTOMER_STATUS_LABELS = {
    "pending": "Pending",
    "accepted": "Accepted",
    "picked_up": "Picked up",
    "shipped": "Shipped",
    "delivered": "Delivered",
    "cancelled": "Cancelled",
}

# Internal status → customer-facing status (sent_to_shadowfax hidden as Accepted)
CUSTOMER_STATUS_MAP = {
    "pending": "pending",
    "accepted": "accepted",
    "sent_to_shadowfax": "accepted",
    "picked_up": "picked_up",
    "shipped": "shipped",
    "delivered": "delivered",
    "cancelled": "cancelled",
    "confirmed": "accepted",
    "processing": "pending",
}

# Shadowfax webhook `event` (status_id) → internal order status
SHADOWFAX_EVENT_TO_STATUS = {
    "picked": "picked_up",
    "received_from_client_warehouse": "picked_up",
    "recd_at_rev_hub": "picked_up",
    "assigned_for_seller_pickup": "picked_up",
    "ofp": "picked_up",
    "new": "sent_to_shadowfax",
    "ofd": "shipped",
    "assigned_for_delivery": "shipped",
    "bag_in_transit": "shipped",
    "bag_received": "shipped",
    "bag_received_at_via": "shipped",
    "recd_at_fwd_hub": "shipped",
    "recd_at_fwd_dc": "shipped",
    "item_manifested": "shipped",
    "delivered": "delivered",
    "cancelled_by_customer": "cancelled",
    "cancelled_by_seller": "cancelled",
    "lost": "cancelled",
    "rto": "cancelled",
    "rto_d": "cancelled",
}

_STATUS_RANK = {
    "pending": 0,
    "accepted": 10,
    "sent_to_shadowfax": 20,
    "picked_up": 30,
    "shipped": 40,
    "delivered": 50,
    "cancelled": 100,
}


def normalize_admin_status(status: str | None) -> str:
    s = (status or "pending").strip().lower()
    return LEGACY_STATUS_ALIASES.get(s, s)


def customer_status(internal: str | None) -> str:
    key = normalize_admin_status(internal)
    return CUSTOMER_STATUS_MAP.get(key, "pending")


def customer_status_label(internal: str | None) -> str:
    cs = customer_status(internal)
    return CUSTOMER_STATUS_LABELS.get(cs, cs.replace("_", " ").title())


def should_apply_status(current: str | None, new: str) -> bool:
    cur = normalize_admin_status(current)
    if cur == "cancelled" or cur == "delivered":
        return new == "cancelled" and cur != "delivered"
    if new == "cancelled":
        return cur not in ("delivered",)
    return _STATUS_RANK.get(new, 0) >= _STATUS_RANK.get(cur, 0)