import logging
import re
from datetime import datetime, timedelta

import bcrypt
from fastapi import HTTPException
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.auth.utils import create_access_token
from app.common import (
    serialize_admin,
    serialize_order,
    serialize_payment,
    serialize_product,
    utcnow,
)
from app.config import settings
from app.models import (
    Admin,
    Order,
    Payment,
    Product,
    ProductImage,
    ProductVariant,
    ProductVariantOption,
    User,
)
from app.products.references import clear_product_references

logger = logging.getLogger("admin")


def verify_password(plain: str, hashed: str) -> bool:
    return bcrypt.checkpw(plain.encode(), hashed.encode())


async def login(db: AsyncSession, username: str, password: str) -> dict:
    username = (username or "").strip()
    if username == settings.ADMIN_USERNAME or username == settings.ADMIN_EMAIL:
        lookup_email = settings.ADMIN_EMAIL
    elif "@" in username:
        lookup_email = username
    else:
        raise HTTPException(status_code=401, detail="Invalid credentials")

    result = await db.execute(
        select(Admin).where(Admin.email == lookup_email, Admin.is_active == True)  # noqa: E712
    )
    admin = result.scalar_one_or_none()
    if not admin or not verify_password(password, admin.password):
        raise HTTPException(status_code=401, detail="Invalid credentials")
    admin_data = serialize_admin(admin)
    token = create_access_token(
        {
            "sub": admin_data["id"],
            "email": admin_data["email"],
            "role": admin_data.get("role", "admin"),
        }
    )
    return {
        "access_token": token,
        "token_type": "bearer",
        "admin": admin_data,
    }


async def get_admin_by_id(db: AsyncSession, admin_id: int) -> dict | None:
    result = await db.execute(select(Admin).where(Admin.id == admin_id))
    admin = result.scalar_one_or_none()
    return serialize_admin(admin) if admin else None


async def update_admin_profile(db: AsyncSession, admin_id: int, data: dict) -> dict:
    result = await db.execute(select(Admin).where(Admin.id == admin_id))
    admin = result.scalar_one_or_none()
    if not admin:
        raise HTTPException(status_code=404, detail="Admin not found")

    email = (data.get("email") or "").strip().lower()
    if email:
        if "@" not in email:
            raise HTTPException(status_code=400, detail="Enter a valid email")
        existing = await db.execute(
            select(Admin).where(Admin.email == email, Admin.id != admin_id)
        )
        if existing.scalar_one_or_none():
            raise HTTPException(status_code=400, detail="Email already in use")
        admin.email = email

    if "name" in data and data["name"] is not None:
        admin.name = str(data["name"]).strip() or admin.name

    if "company_name" in data and data["company_name"] is not None:
        admin.company_name = str(data["company_name"]).strip() or None

    if "phone" in data and data["phone"] is not None:
        raw = str(data["phone"]).strip()
        if not raw:
            admin.phone = None
        else:
            digits = re.sub(r"\D", "", raw)
            if digits.startswith("91") and len(digits) == 12:
                digits = digits[2:]
            if len(digits) != 10:
                raise HTTPException(
                    status_code=400,
                    detail="Enter a valid 10-digit mobile number",
                )
            admin.phone = digits

    admin.updated_at = utcnow()
    await db.commit()
    await db.refresh(admin)
    return serialize_admin(admin)


async def dashboard_stats(db: AsyncSession) -> dict:
    total_orders = (await db.execute(select(func.count(Order.id)))).scalar() or 0
    total_products = (await db.execute(select(func.count(Product.id)))).scalar() or 0
    total_shipped = (
        await db.execute(
            select(func.count(Order.id)).where(Order.order_status == "shipped")
        )
    ).scalar() or 0

    rev_result = await db.execute(
        select(func.sum(Order.total)).where(Order.payment_status == "paid")
    )
    total_revenue = rev_result.scalar() or 0.0

    recent_result = await db.execute(
        select(Order)
        .options(selectinload(Order.items))
        .order_by(Order.created_at.desc())
        .limit(5)
    )
    recent_orders = [serialize_order(o, for_admin=True) for o in recent_result.scalars().all()]

    revenue_trend = []
    for i in range(6, -1, -1):
        day = datetime.utcnow() - timedelta(days=i)
        start = day.replace(hour=0, minute=0, second=0, microsecond=0)
        end = start + timedelta(days=1)
        result = await db.execute(
            select(func.sum(Order.total)).where(
                and_(
                    Order.payment_status == "paid",
                    Order.created_at >= start,
                    Order.created_at < end,
                )
            )
        )
        revenue_trend.append(
            {"date": start.strftime("%d %b"), "revenue": result.scalar() or 0}
        )

    return {
        "total_orders": total_orders,
        "total_revenue": total_revenue,
        "total_products": total_products,
        "total_shipped": total_shipped,
        "recent_orders": recent_orders,
        "revenue_trend": revenue_trend,
    }


def slugify(name: str) -> str:
    s = name.lower().strip()
    s = re.sub(r"[^\w\s-]", "", s)
    s = re.sub(r"[\s_-]+", "-", s)
    return s


async def get_all_products(
    db: AsyncSession,
    page: int = 1,
    limit: int = 20,
    category: str | None = None,
    search: str | None = None,
) -> dict:
    query = select(Product).options(
        selectinload(Product.images),
        selectinload(Product.variants).selectinload(ProductVariant.options),
        selectinload(Product.category_rel),
    )
    count_query = select(func.count(Product.id))

    if category:
        query = query.where(Product.category == category)
        count_query = count_query.where(Product.category == category)
    if search:
        pattern = f"%{search}%"
        filt = Product.name.ilike(pattern) | Product.description.ilike(pattern)
        query = query.where(filt)
        count_query = count_query.where(filt)

    total = (await db.execute(count_query)).scalar() or 0
    query = query.order_by(Product.created_at.desc()).offset((page - 1) * limit).limit(limit)
    result = await db.execute(query)
    products = [serialize_product(p) for p in result.scalars().all()]
    return {"products": products, "total": total, "page": page, "limit": limit}


async def get_product_by_id(db: AsyncSession, product_id: int) -> dict | None:
    result = await db.execute(
        select(Product)
        .options(
            selectinload(Product.images),
            selectinload(Product.variants).selectinload(ProductVariant.options),
            selectinload(Product.category_rel),
        )
        .where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()
    return serialize_product(product) if product else None


async def create_product(db: AsyncSession, data: dict) -> dict:
    from app.categories import service as category_service

    variants_data = data.pop("variants", []) or []
    category_id = data.pop("category_id", None)
    cat_fields = await category_service.resolve_product_category_fields(db, category_id)
    if cat_fields:
        data.update(cat_fields)
    elif not data.get("category"):
        data["category"] = "Uncategorised"

    slug = slugify(data["name"])
    existing = (
        await db.execute(select(Product).where(Product.slug == slug))
    ).scalar_one_or_none()
    if existing:
        slug = f"{slug}-{int(datetime.utcnow().timestamp())}"

    product = Product(slug=slug, **data)
    db.add(product)
    await db.flush()

    for var_data in variants_data:
        variant = ProductVariant(product_id=product.id, name=var_data["name"])
        db.add(variant)
        await db.flush()
        for opt_data in var_data.get("options", []):
            db.add(ProductVariantOption(variant_id=variant.id, **opt_data))

    await db.commit()
    return await get_product_by_id(db, product.id)


async def duplicate_product(db: AsyncSession, product_id: int) -> dict | None:
    """Clone a product with variants + images. Name becomes '(Copy) <original>'."""
    result = await db.execute(
        select(Product)
        .options(
            selectinload(Product.images),
            selectinload(Product.variants).selectinload(ProductVariant.options),
        )
        .where(Product.id == product_id)
    )
    source = result.scalar_one_or_none()
    if not source:
        return None

    name = f"(Copy) {source.name}"
    slug = slugify(name)
    existing = (
        await db.execute(select(Product).where(Product.slug == slug))
    ).scalar_one_or_none()
    if existing:
        slug = f"{slug}-{int(datetime.utcnow().timestamp())}"

    clone = Product(
        name=name,
        slug=slug,
        description=source.description,
        price=source.price,
        mrp=source.mrp,
        category_id=source.category_id,
        category=source.category,
        stock=source.stock,
        unit=source.unit,
        weight=source.weight,
        length_cm=getattr(source, "length_cm", None),
        breadth_cm=getattr(source, "breadth_cm", None),
        height_cm=getattr(source, "height_cm", None),
        is_featured=False,
        is_active=False,
        tags=list(source.tags or []),
        metafields=dict(source.metafields or {}),
        seo_title=getattr(source, "seo_title", None) or "",
        seo_description=getattr(source, "seo_description", None) or "",
    )
    db.add(clone)
    await db.flush()

    for img in source.images or []:
        db.add(
            ProductImage(
                product_id=clone.id,
                url=img.url,
                position=img.position,
            )
        )

    for var in source.variants or []:
        new_var = ProductVariant(product_id=clone.id, name=var.name)
        db.add(new_var)
        await db.flush()
        for opt in var.options or []:
            db.add(
                ProductVariantOption(
                    variant_id=new_var.id,
                    name=opt.name,
                    price=opt.price,
                    mrp=opt.mrp,
                    stock=opt.stock,
                    weight=getattr(opt, "weight", None),
                )
            )

    await db.commit()
    return await get_product_by_id(db, clone.id)


async def update_product(db: AsyncSession, product_id: int, data: dict) -> dict | None:
    from app.categories import service as category_service

    result = await db.execute(
        select(Product)
        .options(
            selectinload(Product.images),
            selectinload(Product.variants).selectinload(ProductVariant.options),
            selectinload(Product.category_rel),
        )
        .where(Product.id == product_id)
    )
    product = result.scalar_one_or_none()
    if not product:
        return None

    variants_data = data.pop("variants", None)
    category_id = data.pop("category_id", None) if "category_id" in data else None
    if category_id is not None:
        cat_fields = await category_service.resolve_product_category_fields(
            db,
            category_id,
        )
        if cat_fields:
            data.update(cat_fields)

    for key, value in data.items():
        if hasattr(product, key) and value is not None:
            setattr(product, key, value)
    if "name" in data and data["name"]:
        product.slug = slugify(data["name"])

    if variants_data is not None:
        for v in list(product.variants):
            await db.delete(v)
        await db.flush()
        for var_data in variants_data:
            variant = ProductVariant(product_id=product.id, name=var_data["name"])
            db.add(variant)
            await db.flush()
            for opt_data in var_data.get("options", []):
                db.add(ProductVariantOption(variant_id=variant.id, **opt_data))

    product.updated_at = utcnow()
    await db.commit()
    return await get_product_by_id(db, product_id)


async def delete_product(db: AsyncSession, product_id: int) -> bool:
    result = await db.execute(select(Product).where(Product.id == product_id))
    product = result.scalar_one_or_none()
    if not product:
        return False
    await clear_product_references(db, product_id)
    await db.delete(product)
    await db.commit()
    return True


async def add_product_images(
    db: AsyncSession, product_id: int, image_urls: list
) -> dict | None:
    result = await db.execute(select(Product).where(Product.id == product_id))
    if not result.scalar_one_or_none():
        return None

    pos_result = await db.execute(
        select(func.max(ProductImage.position)).where(ProductImage.product_id == product_id)
    )
    max_pos = pos_result.scalar() or -1
    for i, url in enumerate(image_urls):
        db.add(ProductImage(product_id=product_id, url=url, position=max_pos + i + 1))
    await db.commit()
    return await get_product_by_id(db, product_id)


async def remove_product_image(
    db: AsyncSession, product_id: int, image_url: str
) -> dict | None:
    result = await db.execute(
        select(ProductImage).where(
            ProductImage.product_id == product_id, ProductImage.url == image_url
        )
    )
    img = result.scalar_one_or_none()
    if img:
        await db.delete(img)
        await db.commit()
    return await get_product_by_id(db, product_id)


def _order_search_clause(search: str | None):
    term = (search or "").strip()
    if not term:
        return None
    pattern = f"%{term}%"
    clauses = [
        Order.order_id.ilike(pattern),
        Order.customer_name.ilike(pattern),
        Order.customer_phone.ilike(pattern),
    ]
    digits = re.sub(r"\D", "", term)
    if digits:
        clauses.append(Order.customer_phone.ilike(f"%{digits}%"))
        if len(digits) >= 10:
            clauses.append(Order.customer_phone.ilike(f"%{digits[-10:]}%"))
    return or_(*clauses)


async def get_all_orders(
    db: AsyncSession,
    page: int = 1,
    limit: int = 20,
    status: str | None = None,
    search: str | None = None,
) -> dict:
    query = select(Order).options(selectinload(Order.items))
    count_query = select(func.count(Order.id))
    if status:
        query = query.where(Order.order_status == status)
        count_query = count_query.where(Order.order_status == status)
    search_clause = _order_search_clause(search)
    if search_clause is not None:
        query = query.where(search_clause)
        count_query = count_query.where(search_clause)
    total = (await db.execute(count_query)).scalar() or 0
    query = query.order_by(Order.created_at.desc()).offset((page - 1) * limit).limit(limit)
    result = await db.execute(query)
    orders = [serialize_order(o, for_admin=True) for o in result.scalars().all()]
    return {"orders": orders, "total": total, "page": page, "limit": limit}


def _product_has_variant_options(product: Product) -> bool:
    for variant in product.variants or []:
        if variant.options:
            return True
    return False


def _resolve_custom_line_item(product: Product, quantity: int, variant_info: dict | None) -> dict:
    images = sorted(product.images or [], key=lambda img: getattr(img, "position", 0) or 0)
    image_url = images[0].url if images else None

    has_variants = _product_has_variant_options(product)
    if has_variants and not variant_info:
        raise HTTPException(
            status_code=400,
            detail=f"Select a variant for {product.name}",
        )

    price = float(product.price)
    weight_grams = float(product.weight) if product.weight is not None else None
    resolved_variant = variant_info

    if variant_info:
        option_name = (variant_info.get("option_name") or "").strip()
        variant_name = (variant_info.get("variant_name") or "").strip()
        option_id = variant_info.get("option_id")
        matched = None
        matched_variant_name = variant_name
        for variant in product.variants or []:
            if variant_name and variant.name != variant_name:
                continue
            for opt in variant.options or []:
                if option_id is not None and str(opt.id) == str(option_id):
                    matched = opt
                    matched_variant_name = variant.name
                    break
                if option_name and opt.name == option_name:
                    matched = opt
                    matched_variant_name = variant.name
                    break
            if matched:
                break
        if not matched:
            raise HTTPException(
                status_code=400,
                detail=f"Variant not found for {product.name}",
            )
        price = float(matched.price)
        if matched.weight is not None:
            weight_grams = float(matched.weight)
        resolved_variant = {
            **variant_info,
            "variant_name": matched_variant_name,
            "option_name": matched.name,
            "option_id": str(matched.id),
            "weight_grams": weight_grams,
        }

    return {
        "product_id": str(product.id),
        "name": product.name,
        "price": price,
        "quantity": quantity,
        "image": image_url,
        "weight": product.weight,
        "weight_grams": weight_grams,
        "variant_info": resolved_variant,
    }


async def create_custom_order(db: AsyncSession, data: dict) -> dict:
    """Admin-created order: products + address + manual shipping + COD/paid."""
    payment_type = (data.get("payment_type") or "").strip().lower()
    if payment_type not in {"cod", "paid"}:
        raise HTTPException(status_code=400, detail="payment_type must be cod or paid")

    line_inputs = data.get("items") or []
    if not line_inputs:
        raise HTTPException(status_code=400, detail="Add at least one product")

    try:
        shipping_charge = float(data["shipping_charge"])
    except (TypeError, ValueError, KeyError) as exc:
        raise HTTPException(status_code=400, detail="shipping_charge is required") from exc
    if shipping_charge < 0:
        raise HTTPException(status_code=400, detail="shipping_charge cannot be negative")

    customer = data.get("customer") or {}
    address = data.get("address") or {}
    phone = str(customer.get("phone") or "").strip()
    if len(re.sub(r"\D", "", phone)) < 10:
        raise HTTPException(status_code=400, detail="Enter a valid customer phone")

    items: list[dict] = []
    for line in line_inputs:
        product_id = int(line["product_id"])
        quantity = int(line.get("quantity") or 1)
        if quantity < 1:
            raise HTTPException(status_code=400, detail="quantity must be at least 1")

        result = await db.execute(
            select(Product)
            .options(
                selectinload(Product.images),
                selectinload(Product.variants).selectinload(ProductVariant.options),
            )
            .where(Product.id == product_id)
        )
        product = result.scalar_one_or_none()
        if not product:
            raise HTTPException(status_code=404, detail="Product not found")
        if not product.is_active:
            raise HTTPException(status_code=400, detail=f"Product is not active: {product.name}")

        items.append(
            _resolve_custom_line_item(
                product,
                quantity,
                line.get("variant_info"),
            )
        )

    if payment_type == "cod":
        payment_method = "cod"
        payment_status = "pending"
    else:
        # Offline / already collected — treat as prepaid for fulfillment.
        payment_method = "manual"
        payment_status = "paid"

    from app.orders import service as orders_service

    return await orders_service.create_customer_order(
        customer={
            "name": (customer.get("name") or "").strip(),
            "phone": phone,
            "mobile": phone,
            "email": customer.get("email") or None,
        },
        address={
            "line1": (address.get("line1") or "").strip(),
            "line2": (address.get("line2") or "").strip() or None,
            "landmark": (address.get("landmark") or "").strip() or None,
            "city": (address.get("city") or "").strip(),
            "state": (address.get("state") or "").strip(),
            "pincode": (address.get("pincode") or "").strip(),
        },
        items=items,
        user_id=None,
        payment_method=payment_method,
        payment_status=payment_status,
        order_status="pending",
        shipping_charge_override=shipping_charge,
        is_custom=True,
    )


async def update_order_status(
    db: AsyncSession, order_id: str, status: str
) -> dict | None:
    if not status:
        raise HTTPException(status_code=400, detail="Status is required")
    from app.orders.statuses import ADMIN_ORDER_STATUSES

    status = (status or "").strip().lower()
    if status not in ADMIN_ORDER_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid status. Allowed: {', '.join(ADMIN_ORDER_STATUSES)}",
        )
    result = await db.execute(
        select(Order)
        .options(selectinload(Order.items))
        .where(Order.order_id == order_id)
    )
    order = result.scalar_one_or_none()
    if not order:
        return None
    previous_status = order.order_status
    order.order_status = status
    order.updated_at = utcnow()
    await db.commit()
    await db.refresh(order, ["items"])

    payload = serialize_order(order, for_admin=True)

    if status == "delivered" and previous_status != "delivered":
        try:
            from app.orders.notifications import notify_order_delivered

            await notify_order_delivered(
                customer_phone=order.customer_phone,
                customer_name=order.customer_name,
                order_id=order.order_id,
            )
        except Exception as exc:
            logger.warning("Order delivered notifications failed: %s", exc)

    return payload


async def get_all_payments(
    db: AsyncSession, page: int = 1, limit: int = 20
) -> dict:
    total = (await db.execute(select(func.count(Payment.id)))).scalar() or 0
    result = await db.execute(
        select(Payment)
        .order_by(Payment.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    payments = [serialize_payment(p) for p in result.scalars().all()]
    return {"payments": payments, "total": total, "page": page, "limit": limit}


async def list_users(
    db: AsyncSession,
    page: int = 1,
    limit: int = 20,
    order_filter: str = "all",
) -> dict:
    order_filter = (order_filter or "all").strip().lower()
    if order_filter not in {"all", "ordered", "not_ordered"}:
        order_filter = "all"

    has_order = exists().where(Order.user_id == User.id)
    user_query = select(User)
    count_query = select(func.count(User.id))

    if order_filter == "ordered":
        user_query = user_query.where(has_order)
        count_query = count_query.where(has_order)
    elif order_filter == "not_ordered":
        user_query = user_query.where(~has_order)
        count_query = count_query.where(~has_order)

    total = (await db.execute(count_query)).scalar() or 0
    result = await db.execute(
        user_query.order_by(User.created_at.desc())
        .offset((page - 1) * limit)
        .limit(limit)
    )
    users = result.scalars().all()

    if not users:
        return {"users": [], "total": total, "page": page, "limit": limit}

    user_ids = [u.id for u in users]
    emails = [u.email for u in users if u.email]

    orders_result = await db.execute(
        select(Order)
        .where(
            or_(
                Order.user_id.in_(user_ids),
                and_(
                    Order.user_id.is_(None),
                    Order.customer_email.in_(emails),
                )
                if emails
                else False,
            )
        )
        .order_by(Order.created_at.desc())
    )

    orders_by_user: dict[int, list[Order]] = {uid: [] for uid in user_ids}
    for order in orders_result.scalars().all():
        if order.user_id in orders_by_user:
            orders_by_user[order.user_id].append(order)
        elif order.customer_email:
            for user in users:
                if user.email and user.email == order.customer_email:
                    orders_by_user[user.id].append(order)
                    break

    return {
        "users": [
            _serialize_admin_user(user, orders_by_user.get(user.id) or [])
            for user in users
        ],
        "total": total,
        "page": page,
        "limit": limit,
    }


def _format_profile_address(user: User) -> str:
    parts = []
    if user.address_line1:
        parts.append(user.address_line1)
    if user.address_line2:
        parts.append(user.address_line2)
    if user.address_landmark:
        parts.append(f"Landmark: {user.address_landmark}")
    city_state = ", ".join(
        p for p in [user.address_city, user.address_state] if p
    )
    if city_state:
        if user.address_pincode:
            parts.append(f"{city_state} - {user.address_pincode}")
        else:
            parts.append(city_state)
    elif user.address_pincode:
        parts.append(user.address_pincode)
    return ", ".join(parts)


def _format_order_address(order: Order | None) -> str:
    if not order:
        return ""
    parts = [order.address_line1]
    if order.address_line2:
        parts.append(order.address_line2)
    landmark = getattr(order, "address_landmark", None)
    if landmark:
        parts.append(f"Landmark: {landmark}")
    parts.append(
        f"{order.address_city}, {order.address_state} - {order.address_pincode}"
    )
    return ", ".join(parts)


def _serialize_admin_user(
    user: User,
    user_orders: list[Order] | None = None,
) -> dict:
    user_orders = user_orders or []
    latest_order = user_orders[0] if user_orders else None

    phone = user.phone or ""
    if not phone and latest_order:
        phone = latest_order.customer_phone or ""

    address = _format_profile_address(user) or _format_order_address(latest_order)

    return {
        "id": str(user.id),
        "name": user.name or "",
        "email": user.email or "",
        "phone": phone,
        "address": address,
        "registered_at": user.created_at.isoformat() if user.created_at else "",
        "orders": [
            {
                "order_id": o.order_id,
                "created_at": o.created_at.isoformat() if o.created_at else "",
                "status": o.order_status,
            }
            for o in user_orders
        ],
    }


async def get_user(db: AsyncSession, user_id: int) -> dict:
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    order_result = await db.execute(
        select(Order)
        .where(
            or_(Order.user_id == user.id, Order.customer_email == user.email)
        )
        .order_by(Order.created_at.desc())
    )
    user_orders = list(order_result.scalars().all())
    return _serialize_admin_user(user, user_orders)
