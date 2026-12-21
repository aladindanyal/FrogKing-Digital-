from typing import Any
from sqlalchemy import and_, case, desc, exists as sa_exists, func, or_, select
from bot.database import Database
from bot.database.models import (
    Categories, Goods, User, BoughtGoods, ItemValues,
    ReferralEarnings, Role, Operations
)
from bot.database.models.main import DigitalSupplier, DigitalSupplierProduct, PromoCodes, Reviews
from bot.misc import EnvKeys


def _goods_in_stock_cond():
    """SQL boolean expression: True when an enabled Goods item is currently available & in stock (local or supplier)."""
    sup_in_stock = sa_exists(
        select(1)
        .select_from(DigitalSupplierProduct)
        .join(DigitalSupplier, DigitalSupplier.id == DigitalSupplierProduct.supplier_id)
        .where(
            DigitalSupplierProduct.goods_id == Goods.id,
            DigitalSupplierProduct.is_enabled.is_(True),
            DigitalSupplier.is_enabled.is_(True),
            DigitalSupplierProduct.remote_orderable.is_(True),
            DigitalSupplierProduct.remote_stock > 0,
        )
    )
    has_active_sup = sa_exists(
        select(1)
        .select_from(DigitalSupplierProduct)
        .join(DigitalSupplier, DigitalSupplier.id == DigitalSupplierProduct.supplier_id)
        .where(
            DigitalSupplierProduct.goods_id == Goods.id,
            DigitalSupplierProduct.is_enabled.is_(True),
            DigitalSupplier.is_enabled.is_(True),
        )
    )
    has_local_stock = sa_exists(select(1).where(ItemValues.item_id == Goods.id))
    raw_in_stock = or_(sup_in_stock, and_(~has_active_sup, has_local_stock))
    if not EnvKeys.MANUAL_CHECKOUT_ENABLED:
        return and_(Goods.fulfillment_mode != "manual", raw_in_stock)
    return raw_in_stock


async def query_categories(parent_id: int | None = None, offset: int = 0, limit: int = 10, count_only: bool = False) -> Any:
    """Query categories with pagination; categories with available in-stock products always appear above sold-out/empty ones."""
    async with Database().session() as s:
        query = select(Categories)
        if parent_id is None:
            query = query.where(Categories.parent_id.is_(None))
        else:
            query = query.where(Categories.parent_id == parent_id)

        if count_only:
            return (await s.execute(select(func.count()).select_from(query.subquery()))).scalar() or 0

        # Build parent map & find all categories that contain at least 1 enabled in-stock product (directly or in any descendant)
        all_cat_links = (await s.execute(select(Categories.id, Categories.parent_id))).all()
        parent_map = {int(cid): (int(pid) if pid is not None else None) for cid, pid in all_cat_links}

        direct_in_stock_cats = set(
            int(cid)
            for cid in (
                await s.execute(
                    select(Goods.category_id)
                    .where(
                        Goods.category_id.isnot(None),
                        Goods.is_enabled.is_(True),
                        _goods_in_stock_cond(),
                    )
                    .distinct()
                )
            ).scalars().all()
            if cid is not None
        )
        in_stock_cat_ids = set(direct_in_stock_cats)
        for cid in list(direct_in_stock_cats):
            cur = parent_map.get(cid)
            seen = {cid}
            while cur is not None and cur not in seen:
                in_stock_cat_ids.add(cur)
                seen.add(cur)
                cur = parent_map.get(cur)

        rows = list(
            (await s.execute(query.order_by(Categories.display_order.asc(), Categories.id.asc()))).scalars().all()
        )
        rows.sort(key=lambda r: (0 if r.id in in_stock_cat_ids else 1, int(r.display_order or 0), r.id))
        page_rows = rows[offset : offset + limit]

        from bot.i18n.dynamic import NormalizedDynamicItem
        return [NormalizedDynamicItem((row.id, row.name), row) for row in page_rows]


async def check_category_has_subcategories(category_id: int) -> bool:
    """Check if a category has child categories"""
    async with Database().session() as s:
        result = await s.execute(select(Categories.id).where(Categories.parent_id == category_id).limit(1))
        return result.scalar() is not None


async def get_category_parent_id(category_id: int) -> int | None:
    """Get the parent_id of a given category"""
    async with Database().session() as s:
        result = await s.execute(select(Categories.parent_id).where(Categories.id == category_id))
        return result.scalar()


async def query_items_in_category(category_id: int, offset: int = 0, limit: int = 10, count_only: bool = False, include_fulfillment_mode: bool = False) -> Any:
    """Query items in category with pagination; in-stock products always appear above out-of-stock products."""
    async with Database().session() as s:
        query = select(Goods).where(Goods.category_id == category_id, Goods.is_enabled == True)

        if count_only:
            count_result = await s.execute(select(func.count()).select_from(query.subquery()))
            return count_result.scalar() or 0

        stock_rank = case((_goods_in_stock_cond(), 0), else_=1)
        result = await s.execute(
            query.order_by(stock_rank.asc(), Goods.name.asc()).offset(offset).limit(limit)
        )
        from bot.i18n.dynamic import NormalizedDynamicItem

        if include_fulfillment_mode:
            return [NormalizedDynamicItem((row.id, row.name, row.fulfillment_mode), row) for row in result.scalars().all()]
        return [NormalizedDynamicItem((row.id, row.name), row) for row in result.scalars().all()]


async def query_uncategorized_items(offset: int = 0, limit: int = 10, count_only: bool = False, include_fulfillment_mode: bool = False) -> Any:
    """Query enabled items that have no category (category_id IS NULL); in-stock always appears first."""
    async with Database().session() as s:
        query = select(Goods).where(Goods.category_id.is_(None), Goods.is_enabled == True)

        if count_only:
            count_result = await s.execute(select(func.count()).select_from(query.subquery()))
            return count_result.scalar() or 0

        stock_rank = case((_goods_in_stock_cond(), 0), else_=1)
        result = await s.execute(
            query.order_by(stock_rank.asc(), Goods.name.asc()).offset(offset).limit(limit)
        )
        from bot.i18n.dynamic import NormalizedDynamicItem

        if include_fulfillment_mode:
            return [NormalizedDynamicItem((row.id, row.name, row.fulfillment_mode), row) for row in result.scalars().all()]
        return [NormalizedDynamicItem((row.id, row.name), row) for row in result.scalars().all()]


async def query_popular_deals(offset: int = 0, limit: int = 10, count_only: bool = False, include_fulfillment_mode: bool = False) -> Any:
    """Query popular deals with pagination; in-stock products always appear above out-of-stock products."""
    async with Database().session() as s:
        query = select(Goods).where(Goods.is_popular_deal == True, Goods.is_enabled == True)

        if count_only:
            count_result = await s.execute(select(func.count()).select_from(query.subquery()))
            return count_result.scalar() or 0

        stock_rank = case((_goods_in_stock_cond(), 0), else_=1)
        result = await s.execute(
            query.order_by(stock_rank.asc(), Goods.popular_deal_order.asc().nulls_last(), Goods.name.asc()).offset(offset).limit(limit)
        )
        from bot.i18n.dynamic import NormalizedDynamicItem

        if include_fulfillment_mode:
            return [NormalizedDynamicItem((row.id, row.name, row.fulfillment_mode), row) for row in result.scalars().all()]
        return [NormalizedDynamicItem((row.id, row.name), row) for row in result.scalars().all()]


async def query_user_bought_items(user_id: int, offset: int = 0, limit: int = 10, count_only: bool = False) -> Any:
    """Query user's bought items with pagination"""
    async with Database().session() as s:
        if count_only:
            return (await s.execute(
                select(func.count()).select_from(BoughtGoods).where(BoughtGoods.buyer_id == user_id)
            )).scalar() or 0
        result = await s.execute(
            select(BoughtGoods)
            .where(BoughtGoods.buyer_id == user_id)
            .order_by(desc(BoughtGoods.bought_datetime))
            .offset(offset)
            .limit(limit)
        )
        return result.scalars().all()


async def query_all_users(offset: int = 0, limit: int = 10, count_only: bool = False) -> Any:
    """Query all users with pagination"""
    async with Database().session() as s:
        if count_only:
            return (await s.execute(select(func.count(User.telegram_id)))).scalar() or 0
        result = await s.execute(
            select(User.telegram_id)
            .order_by(User.telegram_id.asc())
            .offset(offset)
            .limit(limit)
        )
        return [row[0] for row in result.all()]


async def query_items_in_position(item_name: str, offset: int = 0, limit: int = 10, count_only: bool = False) -> Any:
    """Query items in position with pagination"""
    async with Database().session() as s:
        item_id = (await s.execute(
            select(Goods.id).where(Goods.name == item_name)
        )).scalar()
        if not item_id:
            return 0 if count_only else []
        query = select(ItemValues.id).where(ItemValues.item_id == item_id)
        if count_only:
            count_result = await s.execute(select(func.count()).select_from(query.subquery()))
            return count_result.scalar() or 0
        result = await s.execute(
            query.order_by(ItemValues.id.asc()).offset(offset).limit(limit)
        )
        return [row[0] for row in result.all()]


async def query_user_referrals(user_id: int, offset: int = 0, limit: int = 10, count_only: bool = False) -> Any:
    """Query user's referrals with earnings info"""
    async with Database().session() as s:
        if count_only:
            return (await s.execute(
                select(func.count(User.telegram_id)).where(User.referral_id == user_id)
            )).scalar() or 0

        earnings_subq = (
            select(
                ReferralEarnings.referral_id,
                func.coalesce(func.sum(case((
                    (ReferralEarnings.amount > 0)
                    & (ReferralEarnings.status != 'reversed'),
                    ReferralEarnings.amount,
                ), else_=0)), 0).label('total_earned')
            )
            .where(ReferralEarnings.referrer_id == user_id)
            .group_by(ReferralEarnings.referral_id)
            .subquery()
        )

        stmt = (
            select(
                User.telegram_id,
                User.registration_date,
                func.coalesce(earnings_subq.c.total_earned, 0).label('total_earned')
            )
            .outerjoin(earnings_subq, User.telegram_id == earnings_subq.c.referral_id)
            .where(User.referral_id == user_id)
            .order_by(desc(func.coalesce(earnings_subq.c.total_earned, 0)))
            .offset(offset)
            .limit(limit)
        )
        rows = (await s.execute(stmt)).all()

        return [
            {
                'telegram_id': row.telegram_id,
                'registration_date': row.registration_date,
                'total_earned': row.total_earned
            }
            for row in rows
        ]


async def query_referral_earnings_from_user(referrer_id: int, referral_id: int, offset: int = 0, limit: int = 10,
                                            count_only: bool = False) -> Any:
    """Query earnings from specific referral"""
    async with Database().session() as s:
        base = select(ReferralEarnings).where(
            ReferralEarnings.referrer_id == referrer_id,
            ReferralEarnings.referral_id == referral_id
        )
        if count_only:
            count_result = await s.execute(select(func.count()).select_from(base.subquery()))
            return count_result.scalar() or 0
        result = await s.execute(
            base.order_by(desc(ReferralEarnings.created_at)).offset(offset).limit(limit)
        )
        return result.scalars().all()


async def query_all_referral_earnings(referrer_id: int, offset: int = 0, limit: int = 10,
                                      count_only: bool = False) -> Any:
    """Query all referral earnings for user"""
    async with Database().session() as s:
        base = select(ReferralEarnings).where(
            ReferralEarnings.referrer_id == referrer_id
        )
        if count_only:
            count_result = await s.execute(select(func.count()).select_from(base.subquery()))
            return count_result.scalar() or 0
        result = await s.execute(
            base.order_by(desc(ReferralEarnings.created_at)).offset(offset).limit(limit)
        )
        return result.scalars().all()


async def query_promo_codes(offset: int = 0, limit: int = 10, count_only: bool = False) -> Any:
    """Query promo codes with pagination"""
    async with Database().session() as s:
        if count_only:
            return (await s.execute(select(func.count(PromoCodes.id)))).scalar() or 0
        result = await s.execute(
            select(PromoCodes)
            .order_by(desc(PromoCodes.created_at))
            .offset(offset)
            .limit(limit)
        )
        rows = result.scalars().all()
        return [
            {
                'id': p.id, 'code': p.code, 'discount_type': p.discount_type,
                'discount_value': p.discount_value, 'max_uses': p.max_uses,
                'current_uses': p.current_uses, 'is_active': p.is_active,
                'expires_at': p.expires_at, 'created_at': p.created_at,
            }
            for p in rows
        ]



async def query_user_operations_history(user_id: int, offset: int = 0, limit: int = 10,
                                        count_only: bool = False) -> Any:
    """Query user's full operations history (topups, purchases, referral bonuses) as UNION ALL"""
    from sqlalchemy import literal_column, union_all, literal
    async with Database().session() as s:
        # 1. Top-ups (operations with positive value)
        topups = (
            select(
                Operations.id,
                literal('topup').label('type'),
                Operations.operation_value.label('amount'),
                Operations.operation_time.label('date'),
            )
            .where(Operations.user_id == user_id, Operations.operation_value > 0)
        )
        # 2. Purchases
        purchases = (
            select(
                BoughtGoods.id,
                literal('purchase').label('type'),
                (-BoughtGoods.price).label('amount'),
                BoughtGoods.bought_datetime.label('date'),
            )
            .where(BoughtGoods.buyer_id == user_id)
        )
        # 3. Referral earnings
        referrals = (
            select(
                ReferralEarnings.id,
                literal('referral').label('type'),
                ReferralEarnings.amount.label('amount'),
                ReferralEarnings.created_at.label('date'),
            )
            .where(ReferralEarnings.referrer_id == user_id)
        )

        combined = union_all(topups, purchases, referrals).subquery()

        if count_only:
            return (await s.execute(select(func.count()).select_from(combined))).scalar() or 0

        result = await s.execute(
            select(combined).order_by(combined.c.date.desc()).offset(offset).limit(limit)
        )
        return [
            {
                'id': row.id,
                'type': row.type,
                'amount': row.amount,
                'date': row.date,
            }
            for row in result.all()
        ]


async def query_item_reviews(item_name: str, offset: int = 0, limit: int = 10,
                             count_only: bool = False) -> Any:
    """Query reviews for an item with pagination"""
    from bot.database.models.main import User
    async with Database().session() as s:
        base = select(Reviews, User.first_name, User.last_name, User.telegram_username).join(User, User.telegram_id == Reviews.user_id).where(Reviews.item_name == item_name, Reviews.status == 'approved')
        if count_only:
            count_q = select(func.count()).select_from(base.subquery())
            return (await s.execute(count_q)).scalar() or 0
        result = await s.execute(
            base.order_by(desc(Reviews.is_featured), desc(Reviews.created_at)).offset(offset).limit(limit)
        )
        return [
            {
                'id': r.id, 'user_id': r.user_id, 'rating': r.rating,
                'comment': r.comment, 'created_at': r.created_at,
                'is_featured': r.is_featured, 'admin_reply': r.admin_reply,
                'full_name': (fn or '') + (' ' + ln if ln else ''), 'username': un
            }
            for r, fn, ln, un in result.all()
        ]
