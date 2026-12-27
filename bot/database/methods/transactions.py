from datetime import datetime, timezone, timedelta
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import func, select, update, exists as sa_exists, delete as sa_delete
from sqlalchemy.exc import IntegrityError

from bot.database.models import User, ItemValues, Goods, BoughtGoods, Payments, Operations
from bot.database.models.main import PromoCodes, PromoCodeUsages, CartItems, CheckoutIntakeDraft, OrderCustomerInput, ManualFulfillmentJob
from bot.database import Database
from bot.misc import EnvKeys, encryption, masking
from bot.misc.utils import ensure_utc
from bot.database.methods.read import invalidate_user_cache, invalidate_stats_cache, invalidate_item_cache
from bot.database.methods.cache_utils import safe_create_task
from bot.database.methods.audit import log_audit
from bot.database.methods.referrals import create_purchase_referral_earning
from bot.misc.pricing import calculate_order_pricing


async def buy_item_transaction(
    telegram_id: int,
    item_name: str,
    promo_code: str = None,
    quantity: int = 1,
    draft_public_token: str = None,
    payment_label: str | None = None,
) -> tuple[bool, str, dict | None]:
    """
    Complete transactional purchase of goods with checks and locks.
    Returns: (success, message, purchase_data)
    """
    if not isinstance(quantity, int) or isinstance(quantity, bool) or quantity < 1 or quantity > 1000:
        return False, "invalid_quantity", None

    max_retries = 3
    for attempt in range(max_retries):
        async with Database().session() as s:
            try:
                # 0. If manual fulfillment draft exists, lock it
                draft = None
                if draft_public_token:
                    draft = (await s.execute(
                        select(CheckoutIntakeDraft)
                        .where(CheckoutIntakeDraft.public_token == draft_public_token)
                        .with_for_update()
                    )).scalars().one_or_none()

                    if not draft:
                        await s.rollback()
                        return False, "draft_not_found", None

                    if draft.status == 'consumed':
                        # Idempotent return (would normally return the order details, but for now just fail-safe success or error)
                        await s.rollback()
                        return False, "intake.already_purchased", None

                    if draft.status != 'pending':
                        await s.rollback()
                        return False, "intake.draft_invalidated", None

                    if draft.user_id != telegram_id:
                        await s.rollback()
                        return False, "draft_not_found", None

                # 1. Lock the user to check the balance
                user = (await s.execute(
                    select(User).where(User.telegram_id == telegram_id).with_for_update()
                )).scalars().one_or_none()

                if not user:
                    await s.rollback()
                    return False, "user_not_found", None

                # 2. Get information about the product
                goods = (await s.execute(
                    select(Goods).where(Goods.name == item_name).with_for_update()
                )).scalars().one_or_none()

                if not goods or not getattr(goods, "is_enabled", True):
                    await s.rollback()
                    return False, "item_not_found", None

                is_manual = getattr(goods, 'fulfillment_mode', 'instant') == 'manual'

                # Check mismatch between request and product mode
                if is_manual and not draft_public_token:
                    await s.rollback()
                    return False, "draft_required_for_manual", None

                if not is_manual and draft_public_token:
                    await s.rollback()
                    return False, "draft_invalid_for_instant", None

                if draft:
                    if draft.goods_id != goods.id:
                        await s.rollback()
                        return False, "draft_item_mismatch", None
                    if draft.quantity != quantity:
                        await s.rollback()
                        return False, "draft_qty_mismatch", None

                    from bot.database.methods.read import get_active_product_fields
                    from bot.misc.intake_validator import compute_schema_fingerprint
                    active_fields = await get_active_product_fields(s, goods.id)
                    current_fingerprint = compute_schema_fingerprint(active_fields)
                    if draft.schema_fingerprint != current_fingerprint:
                        await s.rollback()
                        return False, "draft_schema_mismatch", None

                from bot.misc.pricing import resolve_tiered_unit_price
                from bot.misc.services.sale_service import get_item_sale_pricing
                tiered_unit_price, _ = resolve_tiered_unit_price(
                    goods.price, getattr(goods, "price_tiers", None), quantity
                )
                sale_info = await get_item_sale_pricing(goods.id, goods.category_id, tiered_unit_price, session=s)
                price = sale_info["effective_price"]
                promo_discount_type = None
                promo_discount_value = None
                discount_info = None

                # 2.5. Apply promo code if provided (respects Flash Sale stacking rule!)
                if promo_code and (not sale_info["has_sale"] or sale_info["allow_promo_stacking"]):
                    promo = (await s.execute(
                        select(PromoCodes).where(PromoCodes.code == promo_code.upper()).with_for_update()
                    )).scalars().first()

                    if not promo or not promo.is_active:
                        await s.rollback()
                        return False, "promo_invalid", None

                    if promo.target_user_id is not None and promo.target_user_id != telegram_id:
                        await s.rollback()
                        return False, "promo_not_for_user", None

                    if promo.discount_type == "balance":
                        await s.rollback()
                        return False, "promo_invalid", None

                    if promo.expires_at and ensure_utc(promo.expires_at) < datetime.now(timezone.utc):
                        await s.rollback()
                        return False, "promo_expired", None

                    if promo.max_uses > 0 and promo.current_uses >= promo.max_uses:
                        await s.rollback()
                        return False, "promo_max_uses", None

                    # Check per-user usage
                    used = (await s.execute(
                        select(sa_exists().where(
                            PromoCodeUsages.promo_id == promo.id,
                            PromoCodeUsages.user_id == telegram_id
                        ))
                    )).scalar()
                    if used:
                        await s.rollback()
                        return False, "promo_already_used", None

                    # Check item/category binding
                    if promo.item_id and promo.item_id != goods.id:
                        await s.rollback()
                        return False, "promo_wrong_item", None
                    if promo.category_id and promo.category_id != goods.category_id:
                        await s.rollback()
                        return False, "promo_wrong_category", None

                    promo_discount_type = promo.discount_type
                    promo_discount_value = promo.discount_value

                    # Record usage
                    promo.current_uses += 1
                    s.add(PromoCodeUsages(promo_id=promo.id, user_id=telegram_id))

                # Compute order pricing once across subtotal (fixed promo never amplified by quantity)
                subtotal, discount_total, total_final_price = calculate_order_pricing(
                    price, quantity, promo_discount_type, promo_discount_value
                )
                effective_unit_price = (total_final_price / quantity).quantize(Decimal("0.01"))
                if promo_discount_type is not None:
                    discount_info = {
                        "code": promo.code,
                        "original_price": float(subtotal),
                        "discount": float(discount_total),
                    }

                # 3. Checking the balance
                if user.balance < total_final_price:
                    await s.rollback()
                    return False, "insufficient_funds", None

                # 3.5 Digital Supplier Dropshipping branch (instant accounts + email slots + account upgrades + zero-loss auto-refund)
                from bot.database.models.main import DigitalSupplier, DigitalSupplierOrder, DigitalSupplierProduct
                sup_mapping = None
                sup_provider = None
                sup_row = (
                    await s.execute(
                        select(DigitalSupplierProduct, DigitalSupplier)
                        .join(DigitalSupplier, DigitalSupplier.id == DigitalSupplierProduct.supplier_id)
                        .where(
                            DigitalSupplierProduct.goods_id == goods.id,
                            DigitalSupplierProduct.is_enabled.is_(True),
                            DigitalSupplier.is_enabled.is_(True),
                        )
                    )
                ).first()
                if sup_row is not None:
                    sup_mapping, sup_provider = sup_row

                if sup_mapping is not None and sup_provider is not None:
                    if not sup_mapping.remote_orderable or int(sup_mapping.remote_stock or 0) < quantity:
                        await s.rollback()
                        return False, "out_of_stock", None

                    sup_ptype = str(getattr(sup_mapping, "remote_product_type", "account") or "account").lower()
                    sup_reqs = getattr(sup_mapping, "remote_requirements", None) or {}
                    if not isinstance(sup_reqs, dict):
                        sup_reqs = {}
                    q_fixed = sup_reqs.get("quantity_fixed")
                    if q_fixed and int(quantity) != int(q_fixed):
                        await s.rollback()
                        return False, "invalid_quantity", None

                    # Extract structured customer inputs from draft when product requires email / account identifiers
                    draft_answers: list[dict] = []
                    customer_email_val: str | None = None
                    customer_accounts_val: list[str] = []
                    if draft is not None:
                        d_payload = encryption.decrypt_json(draft.encrypted_payload, draft.encryption_version)
                        draft_answers = list(d_payload.get("answers") or [])
                        sorted_ans = sorted(draft_answers, key=lambda a: (int(a.get("unit_index") or 0), int(a.get("field_id") or 0)))
                        for ans in sorted_ans:
                            val_s = str(ans.get("value") or "").strip()
                            if not val_s:
                                continue
                            fkey = str(ans.get("field_key") or "").lower()
                            ftype = str(ans.get("field_type") or "").lower()
                            if fkey == "customer_email" or (ftype == "email" and customer_email_val is None):
                                customer_email_val = val_s
                            if fkey == "customer_account":
                                customer_accounts_val.append(val_s)
                        if not customer_accounts_val and sup_ptype == "upgrade_account":
                            customer_accounts_val = [str(a.get("value") or "").strip() for a in sorted_ans if str(a.get("value") or "").strip()]
                        if not customer_email_val and sup_ptype == "slot" and sorted_ans:
                            customer_email_val = str(sorted_ans[0].get("value") or "").strip() or None

                    from bot.database.methods.orders import create_order_with_item
                    from bot.i18n.dynamic import get_localized_field
                    from bot.misc.services.digital_supplier_service import (
                        build_supplier_adapter,
                        ensure_restock_subscription_for_user,
                        notify_owner_supplier_issue,
                    )

                    total = total_final_price
                    loc_product_name = get_localized_field(goods, "name") or item_name
                    loc_product_desc = get_localized_field(goods, "description")

                    # Deduct customer balance & create pending order BEFORE external network call (no DB lock during HTTP)
                    user.balance -= total_final_price
                    order, order_item = await create_order_with_item(
                        session=s,
                        user_id=telegram_id,
                        item_id=goods.id,
                        product_name=loc_product_name,
                        quantity=quantity,
                        unit_price=float(price),
                        subtotal=float(subtotal),
                        discount_total=float(discount_total),
                        total=float(total),
                        currency=EnvKeys.PAY_CURRENCY,
                        promo_code=promo_code,
                        product_description=loc_product_desc,
                        sale_campaign_id=sale_info["campaign_id"] if sale_info.get("has_sale") else None,
                        sale_discount_total=float((sale_info["discount_amount"] * quantity).quantize(Decimal("0.01"))) if sale_info.get("has_sale") else 0.0,
                    )
                    order.paid_at = datetime.now(timezone.utc)
                    order.status = "processing"
                    order_item.fulfillment_status = "pending"
                    await s.flush()

                    draft_id_saved = None
                    if draft is not None:
                        for ans in draft_answers:
                            plaintext_val = ans.get("value", "")
                            masked = masking.mask_sensitive_data(plaintext_val, ans.get("field_type"))
                            enc_dict = encryption.encrypt_text(plaintext_val)
                            s.add(
                                OrderCustomerInput(
                                    order_id=order.id,
                                    order_item_id=order_item.id,
                                    original_field_id=ans.get("field_id"),
                                    field_key_snapshot=ans.get("field_key"),
                                    field_type_snapshot=ans.get("field_type"),
                                    scope_snapshot=ans.get("scope"),
                                    label_i18n_snapshot=ans.get("label_i18n", {}),
                                    is_sensitive=ans.get("is_sensitive", False),
                                    unit_index=ans.get("unit_index"),
                                    masked_preview=masked,
                                    encrypted_value=enc_dict["ciphertext"],
                                    encryption_version=enc_dict["version"],
                                )
                            )
                        draft.status = "consumed"
                        draft.consumed_at = datetime.now(timezone.utc)
                        draft.order_id = order.id
                        draft_id_saved = draft.id
                        s.add(draft)

                    s.add(
                        Operations(
                            user_id=telegram_id,
                            operation_value=-float(total_final_price),
                            operation_time=datetime.now(timezone.utc),
                        )
                    )
                    await s.commit()

                    order_id_saved = order.id
                    order_public_id = order.public_id
                    order_item_id_saved = order_item.id
                    order_currency = order.currency
                    order_paid_at = order.paid_at
                    mapping_id_saved = sup_mapping.id
                    supplier_id_saved = sup_provider.id
                    supplier_name_saved = sup_provider.name
                    remote_sid = sup_mapping.remote_service_id
                    goods_id_saved = goods.id
                    goods_fulfillment_mode = getattr(goods, "fulfillment_mode", "instant")

                    # Execute live supplier purchase outside DB transaction with deterministic Idempotency-Key
                    adapter = build_supplier_adapter(sup_provider)
                    try:
                        sup_res = await adapter.place_order(
                            remote_sid,
                            quantity,
                            customer_email=customer_email_val,
                            customer_accounts=customer_accounts_val or None,
                            idempotency_key=f"fgk-ord-{order_id_saved}",
                            product_type=sup_ptype,
                            requirements=sup_reqs,
                        )
                    except Exception as exc:
                        from bot.misc.services.digital_supplier_service import SupplierOrderResultDTO
                        sup_res = SupplierOrderResultDTO(ok=False, error=str(exc))

                    now_done = datetime.now(timezone.utc)
                    # Outcome A: Instant completion (ready accounts OR instant auto-invited slot!)
                    if sup_res.ok and sup_res.remote_status == "completed" and sup_res.items:
                        base_uuid = uuid4().int >> 65
                        async with Database().session() as s2:
                            u2 = (await s2.execute(select(User).where(User.telegram_id == telegram_id).with_for_update())).scalar_one()
                            o2 = await s2.get(type(order), order_id_saved)
                            oi2 = await s2.get(type(order_item), order_item_id_saved)
                            m2 = await s2.get(DigitalSupplierProduct, mapping_id_saved)
                            sp2 = await s2.get(DigitalSupplier, supplier_id_saved)

                            o2.status = "completed"
                            o2.completed_at = now_done
                            oi2.fulfillment_status = "delivered"
                            oi2.completed_at = now_done

                            for idx, val in enumerate(sup_res.items):
                                s2.add(
                                    BoughtGoods(
                                        name=item_name,
                                        value=val,
                                        price=effective_unit_price,
                                        buyer_id=telegram_id,
                                        bought_datetime=now_done,
                                        unique_id=base_uuid + idx,
                                        order_id=o2.id,
                                        order_item_id=oi2.id,
                                    )
                                )

                            new_remote_stock = None
                            if m2 and not sup_reqs.get("unlimited_stock"):
                                m2.remote_stock = max(0, int(m2.remote_stock or 0) - quantity)
                                new_remote_stock = int(m2.remote_stock)
                                m2.last_synced_at = now_done
                            if sp2 and sup_res.new_balance is not None:
                                sp2.last_balance = sup_res.new_balance
                                sp2.last_sync_at = now_done

                            sup_cost = Decimal(str(sup_res.total_cost or 0))
                            net_profit = (total - sup_cost).quantize(Decimal("0.0001"))
                            buyer_fname_sup = u2.first_name
                            buyer_uname_sup = u2.telegram_username
                            s2.add(
                                DigitalSupplierOrder(
                                    order_id=o2.id,
                                    supplier_id=supplier_id_saved,
                                    mapping_id=mapping_id_saved,
                                    goods_id=goods_id_saved,
                                    user_id=telegram_id,
                                    remote_service_id=remote_sid,
                                    remote_order_id=sup_res.remote_order_id,
                                    quantity=quantity,
                                    retail_total=total,
                                    supplier_cost=sup_cost,
                                    net_profit=net_profit,
                                    status="completed",
                                    created_at=now_done,
                                )
                            )

                            hold_ready_at = now_done + timedelta(hours=EnvKeys.REFERRAL_HOLD_HOURS)
                            await create_purchase_referral_earning(
                                s2,
                                buyer=u2,
                                commission_base_amount=total,
                                ready_at=hold_ready_at,
                                order_item_id=oi2.id,
                            )
                            new_bal_after = float(u2.balance)
                            await s2.commit()

                        safe_create_task(invalidate_user_cache(telegram_id))
                        safe_create_task(invalidate_stats_cache())
                        safe_create_task(invalidate_item_cache(item_name))

                        from bot.misc.services.owner_alerts import notify_owner_low_stock, notify_owner_new_order
                        safe_create_task(
                            notify_owner_new_order(
                                buyer_id=telegram_id,
                                product_name=loc_product_name,
                                quantity=quantity,
                                total_amount=total,
                                currency=order_currency,
                                order_ref=order_public_id,
                                payment_label=payment_label or "💳 Wallet",
                                fulfillment_mode="instant",
                                buyer_first_name=buyer_fname_sup,
                                buyer_username=buyer_uname_sup,
                                supplier_name=supplier_name_saved,
                                net_profit=net_profit,
                            )
                        )
                        if new_remote_stock is not None:
                            safe_create_task(
                                notify_owner_low_stock(
                                    product_id=goods_id_saved,
                                    product_name=loc_product_name,
                                    remaining_stock=new_remote_stock,
                                    source_label=f"Supplier: {supplier_name_saved}",
                                )
                            )

                        result_data = {
                            "public_order_id": order_public_id,
                            "order_id": order_id_saved,
                            "order_item_id": order_item_id_saved,
                            "item_id": goods_id_saved,
                            "fulfillment_mode": goods_fulfillment_mode,
                            "order_status": "completed",
                            "delivered_values": sup_res.items,
                            "quantity": quantity,
                            "unit_price": float(price),
                            "subtotal": float(subtotal),
                            "discount_total": float(discount_total),
                            "total": float(total),
                            "currency": order_currency,
                            "purchase_timestamp": order_paid_at.isoformat(),
                            "item_name": item_name,
                            "value": sup_res.items[0],
                            "price": float(total_final_price),
                            "new_balance": new_bal_after,
                            "unique_id": base_uuid,
                            "bought_datetime": order_paid_at.isoformat(),
                        }
                        if discount_info:
                            result_data["discount"] = discount_info
                        return True, "success", result_data

                    # Outcome B: Async supplier processing (catalog manual slot / upgrade_account accepted by supplier)
                    if sup_res.ok and sup_res.remote_status == "processing":
                        base_uuid = uuid4().int >> 65
                        async with Database().session() as s2:
                            u2 = (await s2.execute(select(User).where(User.telegram_id == telegram_id).with_for_update())).scalar_one()
                            o2 = await s2.get(type(order), order_id_saved)
                            oi2 = await s2.get(type(order_item), order_item_id_saved)
                            m2 = await s2.get(DigitalSupplierProduct, mapping_id_saved)
                            sp2 = await s2.get(DigitalSupplier, supplier_id_saved)

                            o2.status = "processing"
                            o2.processing_started_at = now_done
                            oi2.fulfillment_status = "processing"

                            s2.add(
                                ManualFulfillmentJob(
                                    order_item_id=oi2.id,
                                    status="in_progress",
                                    started_at=now_done,
                                )
                            )

                            new_remote_stock = None
                            if m2 and not sup_reqs.get("unlimited_stock"):
                                m2.remote_stock = max(0, int(m2.remote_stock or 0) - quantity)
                                new_remote_stock = int(m2.remote_stock)
                                m2.last_synced_at = now_done
                            if sp2 and sup_res.new_balance is not None:
                                sp2.last_balance = sup_res.new_balance
                                sp2.last_sync_at = now_done

                            sup_cost = Decimal(str(sup_res.total_cost or 0))
                            net_profit = (total - sup_cost).quantize(Decimal("0.0001"))
                            buyer_fname_sup = u2.first_name
                            buyer_uname_sup = u2.telegram_username
                            s2.add(
                                DigitalSupplierOrder(
                                    order_id=o2.id,
                                    supplier_id=supplier_id_saved,
                                    mapping_id=mapping_id_saved,
                                    goods_id=goods_id_saved,
                                    user_id=telegram_id,
                                    remote_service_id=remote_sid,
                                    remote_order_id=sup_res.remote_order_id,
                                    quantity=quantity,
                                    retail_total=total,
                                    supplier_cost=sup_cost,
                                    net_profit=net_profit,
                                    status="processing",
                                    created_at=now_done,
                                )
                            )

                            await create_purchase_referral_earning(
                                s2,
                                buyer=u2,
                                commission_base_amount=total,
                                ready_at=None,
                                order_item_id=oi2.id,
                            )
                            new_bal_after = float(u2.balance)
                            await s2.commit()

                        safe_create_task(invalidate_user_cache(telegram_id))
                        safe_create_task(invalidate_stats_cache())
                        safe_create_task(invalidate_item_cache(item_name))

                        from bot.misc.services.owner_alerts import notify_owner_low_stock, notify_owner_new_order
                        safe_create_task(
                            notify_owner_new_order(
                                buyer_id=telegram_id,
                                product_name=loc_product_name,
                                quantity=quantity,
                                total_amount=total,
                                currency=order_currency,
                                order_ref=order_public_id,
                                payment_label=payment_label or "💳 Wallet",
                                fulfillment_mode="manual",
                                buyer_first_name=buyer_fname_sup,
                                buyer_username=buyer_uname_sup,
                                supplier_name=supplier_name_saved,
                                net_profit=net_profit,
                            )
                        )
                        if new_remote_stock is not None:
                            safe_create_task(
                                notify_owner_low_stock(
                                    product_id=goods_id_saved,
                                    product_name=loc_product_name,
                                    remaining_stock=new_remote_stock,
                                    source_label=f"Supplier: {supplier_name_saved}",
                                )
                            )

                        result_data = {
                            "public_order_id": order_public_id,
                            "order_id": order_id_saved,
                            "order_item_id": order_item_id_saved,
                            "item_id": goods_id_saved,
                            "fulfillment_mode": "manual",
                            "order_status": "processing",
                            "remote_order_id": sup_res.remote_order_id,
                            "delivered_values": [],
                            "quantity": quantity,
                            "unit_price": float(price),
                            "subtotal": float(subtotal),
                            "discount_total": float(discount_total),
                            "total": float(total),
                            "currency": order_currency,
                            "purchase_timestamp": order_paid_at.isoformat(),
                            "item_name": item_name,
                            "value": "",
                            "price": float(total_final_price),
                            "new_balance": new_bal_after,
                            "unique_id": base_uuid,
                            "bought_datetime": order_paid_at.isoformat(),
                        }
                        if discount_info:
                            result_data["discount"] = discount_info
                        return True, "success", result_data

                    # Outcome C: Supplier call FAILED -> Atomic full refund to customer wallet + waiting list + private owner alert
                    async with Database().session() as s2:
                        u2 = (await s2.execute(select(User).where(User.telegram_id == telegram_id).with_for_update())).scalar_one()
                        o2 = await s2.get(type(order), order_id_saved)
                        oi2 = await s2.get(type(order_item), order_item_id_saved)
                        m2 = await s2.get(DigitalSupplierProduct, mapping_id_saved)

                        u2.balance += total_final_price
                        s2.add(
                            Operations(
                                user_id=telegram_id,
                                operation_value=float(total_final_price),
                                operation_time=now_done,
                            )
                        )
                        if o2:
                            o2.status = "refunded"
                        if oi2:
                            oi2.fulfillment_status = "failed"
                        if draft_id_saved:
                            d2 = await s2.get(CheckoutIntakeDraft, draft_id_saved)
                            if d2 and d2.status == "consumed":
                                d2.status = "invalidated"
                                d2.invalidated_at = now_done
                        err_lower_sup = (sup_res.error or "").lower()
                        if m2 and ("stock" in err_lower_sup or "available" in err_lower_sup or "inventory" in err_lower_sup):
                            m2.remote_stock = 0

                        s2.add(
                            DigitalSupplierOrder(
                                order_id=order_id_saved,
                                supplier_id=supplier_id_saved,
                                mapping_id=mapping_id_saved,
                                goods_id=goods_id_saved,
                                user_id=telegram_id,
                                remote_service_id=remote_sid,
                                remote_order_id=None,
                                quantity=quantity,
                                retail_total=total,
                                supplier_cost=Decimal("0.0000"),
                                net_profit=Decimal("0.0000"),
                                status="refunded",
                                error_message=(sup_res.error or "Supplier fulfillment failed")[:500],
                                notified_waiting=False,
                                created_at=now_done,
                            )
                        )
                        await ensure_restock_subscription_for_user(s2, telegram_id, goods_id_saved)
                        await s2.commit()

                    safe_create_task(invalidate_user_cache(telegram_id))
                    safe_create_task(
                        notify_owner_supplier_issue(
                            supplier_name=supplier_name_saved,
                            product_name=loc_product_name,
                            quantity=quantity,
                            error_text=sup_res.error or "Unknown supplier error",
                            user_id=telegram_id,
                            refunded_amount=total_final_price,
                        )
                    )
                    return False, "supplier_temporarily_unavailable", None

                # 4. Receive and lock the goods for purchase (FOR ALL LOCAL ITEMS)
                item_values = (await s.execute(
                    select(ItemValues).where(ItemValues.item_id == goods.id).limit(quantity).with_for_update()
                )).scalars().all()

                if not item_values:
                    await s.rollback()
                    return False, "out_of_stock", None

                first_item = item_values[0]
                is_infinity = first_item.is_infinity

                if not is_infinity and len(item_values) < quantity:
                    await s.rollback()
                    return False, "out_of_stock", None

                # 5. Consume values
                purchased_values = []
                if is_infinity:
                    purchased_values = [first_item.value] * quantity
                else:
                    for iv in item_values:
                        purchased_values.append(iv.value)
                        await s.delete(iv)

                # For manual fulfillment, we consumed stock but do NOT expose the value to the user yet
                displayed_values = purchased_values if not is_manual else []

                # 6. Write off the balance
                user.balance -= total_final_price

                # 7. Create Orders
                from bot.database.methods.orders import create_order_with_item
                from bot.i18n.dynamic import get_localized_field

                total = total_final_price

                loc_product_name = get_localized_field(goods, "name") or item_name
                loc_product_desc = get_localized_field(goods, "description")

                order, order_item = await create_order_with_item(
                    session=s,
                    user_id=telegram_id,
                    item_id=goods.id,
                    product_name=loc_product_name,
                    quantity=quantity,
                    unit_price=float(price),
                    subtotal=float(subtotal),
                    discount_total=float(discount_total),
                    total=float(total),
                    currency=EnvKeys.PAY_CURRENCY,
                    promo_code=promo_code,
                    product_description=loc_product_desc,
                    sale_campaign_id=sale_info["campaign_id"] if sale_info.get("has_sale") else None,
                    sale_discount_total=float((sale_info["discount_amount"] * quantity).quantize(Decimal("0.01"))) if sale_info.get("has_sale") else 0.0,
                )

                order.paid_at = datetime.now(timezone.utc)

                if not is_manual:
                    order.status = "completed"
                    order.completed_at = datetime.now(timezone.utc)
                    order_item.fulfillment_status = "delivered"
                    order_item.completed_at = datetime.now(timezone.utc)
                else:
                    order.status = "processing"
                    order_item.fulfillment_status = "pending"

                await s.flush()

                # Create bought goods delivery rows (legacy tracking)
                bought_goods_ids = []
                base_uuid = uuid4().int >> 65

                if not is_manual:
                    for idx, val in enumerate(purchased_values):
                        bg = BoughtGoods(
                            name=item_name,
                            value=val,
                            price=effective_unit_price,
                            buyer_id=telegram_id,
                            bought_datetime=datetime.now(timezone.utc),
                            unique_id=base_uuid + idx,
                            order_id=order.id,
                            order_item_id=order_item.id
                        )
                        s.add(bg)
                        await s.flush()
                        bought_goods_ids.append(bg.id)

                # 7.5 Process Manual Fulfillment Data
                if is_manual and draft:
                    payload = encryption.decrypt_json(draft.encrypted_payload, draft.encryption_version)
                    answers = payload.get("answers", [])

                    for ans in answers:
                        is_secret = (ans.get("field_type") == 'secret')
                        plaintext_val = ans.get("value", "")

                        masked = masking.mask_sensitive_data(plaintext_val, ans.get("field_type"))

                        enc_dict = encryption.encrypt_text(plaintext_val)

                        oci = OrderCustomerInput(
                            order_id=order.id,
                            order_item_id=order_item.id,
                            original_field_id=ans.get("field_id"),
                            field_key_snapshot=ans.get("field_key"),
                            field_type_snapshot=ans.get("field_type"),
                            scope_snapshot=ans.get("scope"),
                            label_i18n_snapshot=ans.get("label_i18n", {}),
                            is_sensitive=ans.get("is_sensitive", False),
                            unit_index=ans.get("unit_index"),
                            masked_preview=masked,
                            encrypted_value=enc_dict['ciphertext'],
                            encryption_version=enc_dict['version']
                        )
                        s.add(oci)

                    # Create job
                    job = ManualFulfillmentJob(
                        order_item_id=order_item.id,
                        status='queued'
                    )
                    s.add(job)

                    # Mark draft as consumed
                    draft.status = 'consumed'
                    draft.consumed_at = datetime.now(timezone.utc)
                    draft.order_id = order.id
                    s.add(draft)

                hold_ready_at = None
                if not is_manual:
                    hold_ready_at = order_item.completed_at + timedelta(
                        hours=EnvKeys.REFERRAL_HOLD_HOURS
                    )
                await create_purchase_referral_earning(
                    s,
                    buyer=user,
                    commission_base_amount=total,
                    ready_at=hold_ready_at,
                    order_item_id=order_item.id,
                )

                # 8. Record Operation History
                s.add(Operations(
                    user_id=telegram_id,
                    operation_value=-float(total_final_price),
                    operation_time=datetime.now(timezone.utc)
                ))

                # Snapshot buyer info & remaining finite stock before commit
                buyer_fname_local = user.first_name
                buyer_uname_local = user.telegram_username
                remaining_local_stock: int | None = None
                if not is_infinity:
                    remaining_local_stock = int(
                        (await s.execute(select(func.count(ItemValues.id)).where(ItemValues.item_id == goods.id))).scalar()
                        or 0
                    )

                # 9. Commit the transaction
                await s.commit()

                safe_create_task(invalidate_user_cache(telegram_id))
                safe_create_task(invalidate_stats_cache())
                safe_create_task(invalidate_item_cache(item_name))

                from bot.misc.services.owner_alerts import notify_owner_low_stock, notify_owner_new_order
                safe_create_task(
                    notify_owner_new_order(
                        buyer_id=telegram_id,
                        product_name=loc_product_name,
                        quantity=quantity,
                        total_amount=total,
                        currency=order.currency,
                        order_ref=order.public_id,
                        payment_label=payment_label or "💳 Wallet",
                        fulfillment_mode=getattr(goods, "fulfillment_mode", "instant"),
                        buyer_first_name=buyer_fname_local,
                        buyer_username=buyer_uname_local,
                    )
                )
                if remaining_local_stock is not None:
                    safe_create_task(
                        notify_owner_low_stock(
                            product_id=goods.id,
                            product_name=loc_product_name,
                            remaining_stock=remaining_local_stock,
                            source_label="Local Stock",
                        )
                    )

                # Refactored structured transaction result
                result_data = {
                    "public_order_id": order.public_id,
                    "order_id": order.id,
                    "order_item_id": order_item.id,
                    "item_id": goods.id,
                    "fulfillment_mode": getattr(goods, "fulfillment_mode", "instant"),
                    "delivered_values": displayed_values,
                    "quantity": quantity,
                    "unit_price": float(price),
                    "subtotal": float(subtotal),
                    "discount_total": float(discount_total),
                    "total": float(total),
                    "currency": order.currency,
                    "purchase_timestamp": order.paid_at.isoformat(),

                    # Legacy fallback fields
                    "item_name": item_name,
                    "value": displayed_values[0] if displayed_values else "",
                    "price": float(total_final_price),
                    "new_balance": float(user.balance),
                    "unique_id": base_uuid, # base unique ID for legacy support
                    "bought_datetime": order.paid_at.isoformat(),
                }
                if discount_info:
                    result_data["discount"] = discount_info

                return True, "success", result_data

            except IntegrityError as e:
                await s.rollback()
                if "unique_id" in str(e).lower() and attempt < max_retries - 1:
                    continue  # Retry with a new unique_id
                await log_audit(
                    "purchase_failed",
                    level="WARNING",
                    user_id=telegram_id,
                    resource_type="Item",
                    resource_id=item_name,
                    details=str(e),
                )
                return False, "transaction_error", None

            except Exception as e:
                await s.rollback()
                await log_audit(
                    "purchase_failed",
                    level="WARNING",
                    user_id=telegram_id,
                    resource_type="Item",
                    resource_id=item_name,
                    details=str(e),
                )
                return False, "transaction_error", None

    return False, "transaction_error", None

async def process_payment_with_referral(
        user_id: int,
        amount: Decimal,
        provider: str,
        external_id: str,
        referral_percent: int = 0
) -> tuple[bool, str]:
    """
    Process a balance top-up in one transaction.

    ``referral_percent`` remains in the signature for API compatibility only.
    Phase 6B deliberately awards referral earnings on purchases, never top-ups.
    Returns (success, message)
    """

    async with Database().session() as s:
        try:
            # 1. Check the idempotency of the payment
            existing_payment = (await s.execute(
                select(Payments).where(
                    Payments.provider == provider,
                    Payments.external_id == external_id
                ).with_for_update()
            )).scalars().first()

            if existing_payment:
                if existing_payment.status == "succeeded":
                    await s.rollback()
                    return False, "already_processed"
                existing_payment.status = "succeeded"
            else:
                payment = Payments(
                    provider=provider,
                    external_id=external_id,
                    user_id=user_id,
                    amount=amount,
                    currency=EnvKeys.PAY_CURRENCY,
                    status="succeeded"
                )
                s.add(payment)

            # 2. Update the user's balance
            user = (await s.execute(
                select(User).where(User.telegram_id == user_id).with_for_update()
            )).scalars().one()

            user.balance += amount

            # 3. Create a transaction record
            operation = Operations(
                user_id=user_id,
                operation_value=amount,
                operation_time=datetime.now(timezone.utc)
            )
            s.add(operation)

            await s.commit()

            safe_create_task(invalidate_user_cache(user_id))
            safe_create_task(invalidate_stats_cache())
            return True, "success"

        except IntegrityError:
            await s.rollback()
            return False, "already_processed"

        except Exception as e:
            await s.rollback()
            await log_audit(
                "payment_failed",
                level="WARNING",
                user_id=user_id,
                resource_type="Payment",
                details=f"provider={provider}, amount={amount}, error={e}",
            )
            return False, "payment_error"


async def checkout_cart_transaction(user_id: int) -> tuple[bool, str, list | None]:
    """
    Atomic cart checkout — purchase all items from user's cart in one transaction.
    Promo codes are read from cart_items.promo_code and validated at checkout time.
    Returns: (success, message, list[purchase_data])
    """
    max_retries = 3
    for attempt in range(max_retries):
        async with Database().session() as s:
            try:
                # 1. Lock user
                user = (await s.execute(
                    select(User).where(User.telegram_id == user_id).with_for_update()
                )).scalars().one_or_none()
                if not user:
                    await s.rollback()
                    return False, "user_not_found", None

                # 2. Get cart items
                cart_items = (await s.execute(
                    select(CartItems).where(CartItems.user_id == user_id)
                )).scalars().all()

                if not cart_items:
                    await s.rollback()
                    return False, "cart_empty", None

                # 3. Resolve items, validate promos, calculate total
                from collections import Counter
                from bot.misc.pricing import resolve_tiered_unit_price
                from bot.misc.services.sale_service import get_item_sale_pricing
                cart_qty_by_name = Counter(ci.item_name for ci in cart_items)

                purchases = []
                total_price = Decimal(0)
                items_to_remove = []
                promos_to_record = []  # (promo_obj, promo_id) for usage tracking
                claimed_value_ids: set[int] = set()

                for ci in cart_items:
                    goods = (await s.execute(
                        select(Goods).where(Goods.name == ci.item_name).with_for_update()
                    )).scalars().first()

                    if not goods or not getattr(goods, "is_enabled", True) or getattr(goods, "fulfillment_mode", "instant") != "instant":
                        items_to_remove.append(ci.id)
                        continue

                    query = select(ItemValues).where(ItemValues.item_id == goods.id)
                    if claimed_value_ids:
                        query = query.where(ItemValues.id.notin_(claimed_value_ids))
                    item_value = (await s.execute(
                        query.with_for_update()
                    )).scalars().first()

                    if not item_value:
                        items_to_remove.append(ci.id)
                        continue

                    claimed_value_ids.add(item_value.id)

                    tiered_cart_unit, _ = resolve_tiered_unit_price(
                        goods.price,
                        getattr(goods, "price_tiers", None),
                        cart_qty_by_name.get(ci.item_name, 1),
                    )
                    sale_cart_info = await get_item_sale_pricing(
                        goods.id, goods.category_id, tiered_cart_unit, session=s
                    )
                    price = sale_cart_info["effective_price"]
                    final_price = price

                    # Validate and apply promo code if stored on cart item
                    if ci.promo_code:
                        promo = (await s.execute(
                            select(PromoCodes).where(PromoCodes.code == ci.promo_code.upper()).with_for_update()
                        )).scalars().first()

                        promo_valid = False
                        if promo and promo.is_active and promo.discount_type != 'balance':
                            if promo.target_user_id is None or promo.target_user_id == user_id:
                                if not (promo.expires_at and ensure_utc(promo.expires_at) < datetime.now(timezone.utc)):
                                    if not (promo.max_uses > 0 and promo.current_uses >= promo.max_uses):
                                        # Check per-user usage
                                        used = (await s.execute(
                                            select(sa_exists().where(
                                                PromoCodeUsages.promo_id == promo.id,
                                                PromoCodeUsages.user_id == user_id
                                            ))
                                        )).scalar()
                                        if not used:
                                            # Check item/category binding
                                            if promo.item_id and promo.item_id != goods.id:
                                                pass
                                            elif promo.category_id and promo.category_id != goods.category_id:
                                                pass
                                            else:
                                                promo_valid = True

                        if not promo_valid:
                            # Promo was on cart but is no longer valid — abort instead
                            # of silently charging full price.
                            await s.rollback()
                            return False, "promo_expired_during_checkout", None

                        if promo.discount_type == 'percent':
                            final_price = price * (1 - Decimal(str(promo.discount_value)) / 100)
                        else:
                            final_price = max(price - Decimal(str(promo.discount_value)), Decimal(0))
                        final_price = final_price.quantize(Decimal("0.01"))
                        promos_to_record.append(promo)

                    from bot.i18n.dynamic import get_localized_field
                    loc_product_name = get_localized_field(goods, "name") or goods.name
                    loc_product_desc = get_localized_field(goods, "description")

                    purchases.append({
                        'cart_item': ci,
                        'goods': goods,
                        'item_value': item_value,
                        'price': final_price,
                        'loc_product_name': loc_product_name,
                        'loc_product_desc': loc_product_desc,
                    })
                    total_price += final_price

                # Remove invalid cart items
                if items_to_remove:
                    await s.execute(
                        sa_delete(CartItems).where(CartItems.id.in_(items_to_remove))
                    )

                if not purchases:
                    await s.commit()
                    return False, "cart_items_unavailable", None

                # 4. Check balance
                if user.balance < total_price:
                    await s.rollback()
                    return False, "insufficient_funds", None

                # 5. Process each purchase
                results = []
                for p in purchases:
                    if not p['item_value'].is_infinity:
                        await s.delete(p['item_value'])

                    bought_item = BoughtGoods(
                        name=p['loc_product_name'],
                        value=p['item_value'].value,
                        price=p['price'],
                        buyer_id=user_id,
                        bought_datetime=datetime.now(timezone.utc),
                        unique_id=uuid4().int >> 65
                    )
                    s.add(bought_item)
                    await s.flush()
                    await create_purchase_referral_earning(
                        s,
                        buyer=user,
                        commission_base_amount=p['price'],
                        ready_at=datetime.now(timezone.utc) + timedelta(
                            hours=EnvKeys.REFERRAL_HOLD_HOURS
                        ),
                        bought_goods_id=bought_item.id,
                    )
                    results.append({
                        "item_name": p['goods'].name,
                        "value": p['item_value'].value,
                        "price": float(p['price']),
                        "bought_id": bought_item.id,
                        "unique_id": bought_item.unique_id,
                        "bought_datetime": bought_item.bought_datetime.isoformat(),
                    })

                # 6. Record promo usage
                for promo in promos_to_record:
                    promo.current_uses += 1
                    s.add(PromoCodeUsages(promo_id=promo.id, user_id=user_id))

                # 7. Deduct total
                user.balance -= total_price

                # 8. Clear cart
                await s.execute(
                    sa_delete(CartItems).where(CartItems.user_id == user_id)
                )

                await s.commit()

                safe_create_task(invalidate_user_cache(user_id))
                safe_create_task(invalidate_stats_cache())
                # Invalidate cache for all purchased items
                purchased_names = {r["item_name"] for r in results}
                for name in purchased_names:
                    safe_create_task(invalidate_item_cache(name))

                return True, "success", results

            except IntegrityError as e:
                await s.rollback()
                if "unique_id" in str(e).lower() and attempt < max_retries - 1:
                    continue  # Retry with new unique_ids
                await log_audit(
                    "cart_checkout_failed",
                    level="WARNING",
                    user_id=user_id,
                    details=str(e),
                )
                return False, "transaction_error", None

            except Exception as e:
                await s.rollback()
                await log_audit(
                    "cart_checkout_failed",
                    level="WARNING",
                    user_id=user_id,
                    details=str(e),
                )
                return False, "transaction_error", None

    return False, "transaction_error", None


async def admin_balance_change(telegram_id: int, amount: Decimal) -> tuple[bool, str]:
    """
    Atomic admin balance change (top-up or deduction) with operation record.
    amount > 0 for top-up, amount < 0 for deduction.
    Returns (success, message).
    """
    async with Database().session() as s:
        try:
            user = (await s.execute(
                select(User).where(User.telegram_id == telegram_id).with_for_update()
            )).scalars().one_or_none()

            if not user:
                await s.rollback()
                return False, "user_not_found"

            if amount < 0 and user.balance < abs(amount):
                await s.rollback()
                return False, "insufficient_funds"

            user.balance += amount

            operation = Operations(
                user_id=telegram_id,
                operation_value=amount,
                operation_time=datetime.now(timezone.utc)
            )
            s.add(operation)

            await s.commit()

            safe_create_task(invalidate_user_cache(telegram_id))
            safe_create_task(invalidate_stats_cache())

            return True, "success"

        except Exception as e:
            await s.rollback()
            await log_audit(
                "admin_balance_change_failed",
                level="WARNING",
                user_id=telegram_id,
                resource_type="User",
                details=f"amount={amount}, error={e}",
            )
            return False, "balance_change_error"


async def redeem_balance_promo(code: str, user_id: int) -> tuple[bool, str, Decimal | None]:
    """
    Redeem a balance-type promo code: add discount_value to user balance.
    Returns (success, error_key_or_empty, amount_added).
    """
    async with Database().session() as s:
        try:
            user = (await s.execute(
                select(User).where(User.telegram_id == user_id).with_for_update()
            )).scalars().one_or_none()
            if not user:
                await s.rollback()
                return False, "promo.not_found", None

            promo = (await s.execute(
                select(PromoCodes).where(PromoCodes.code == code.upper()).with_for_update()
            )).scalars().first()

            if not promo:
                await s.rollback()
                return False, "promo.not_found", None
            if not promo.is_active:
                await s.rollback()
                return False, "promo.inactive", None
            if promo.target_user_id is not None and promo.target_user_id != user_id:
                await s.rollback()
                return False, "promo.not_for_user", None
            if promo.discount_type != "balance":
                await s.rollback()
                return False, "promo.not_balance_type", None
            if promo.expires_at and ensure_utc(promo.expires_at) < datetime.now(timezone.utc):
                await s.rollback()
                return False, "promo.expired", None
            if promo.max_uses > 0 and promo.current_uses >= promo.max_uses:
                await s.rollback()
                return False, "promo.max_uses_reached", None

            used = (await s.execute(
                select(sa_exists().where(
                    PromoCodeUsages.promo_id == promo.id,
                    PromoCodeUsages.user_id == user_id
                ))
            )).scalar()
            if used:
                await s.rollback()
                return False, "promo.already_used", None

            amount = Decimal(str(promo.discount_value))
            user.balance += amount
            promo.current_uses += 1
            s.add(PromoCodeUsages(promo_id=promo.id, user_id=user_id))
            s.add(Operations(
                user_id=user_id,
                operation_value=amount,
                operation_time=datetime.now(timezone.utc),
            ))

            await s.commit()
            safe_create_task(invalidate_user_cache(user_id))
            safe_create_task(invalidate_stats_cache())
            return True, "", amount

        except Exception as e:
            await s.rollback()
            await log_audit(
                "promo_redeem_failed",
                level="WARNING",
                user_id=user_id,
                resource_type="PromoCode",
                resource_id=code,
                details=str(e),
            )
            return False, "errors.something_wrong", None
