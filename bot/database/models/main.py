import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Column, Integer, String, BigInteger, ForeignKey, Text, Boolean,
    DateTime, Numeric, Index, UniqueConstraint, CheckConstraint, func, select, JSON, text
)
from sqlalchemy.dialects.postgresql import JSONB
from bot.database.main import Database
from sqlalchemy.orm import relationship, backref


class Permission:
    USE             = 1 << 0   #   1 — basic access
    BROADCAST       = 1 << 1   #   2 — mass messaging
    SETTINGS_MANAGE = 1 << 2   #   4 — bot settings (maintenance, etc.)
    USERS_MANAGE    = 1 << 3   #   8 — view/block/unblock users, referrals, purchases
    CATALOG_MANAGE  = 1 << 4   #  16 — categories, positions, items/goods CRUD
    ADMINS_MANAGE   = 1 << 5   #  32 — role CRUD, role assignment
    OWN             = 1 << 6   #  64 — owner-only operations
    STATS_VIEW      = 1 << 7   # 128 — statistics, logs, bought-item search
    BALANCE_MANAGE  = 1 << 8   # 256 — top-up / deduct user balance
    PROMO_MANAGE    = 1 << 9   # 512 — promo code CRUD

    @staticmethod
    def is_subset(perms: int, of: int) -> bool:
        """True if every bit in `perms` is also set in `of`."""
        return (perms & ~of) == 0

    @staticmethod
    def has_any_admin_perm(perms: int) -> bool:
        """True if `perms` has any permission beyond USE."""
        return (perms & ~Permission.USE) != 0


class Role(Database.BASE):
    __tablename__ = 'roles'
    id = Column(Integer, primary_key=True)
    name = Column(String(64), unique=True)
    default = Column(Boolean, default=False, index=True)
    permissions = Column(Integer)
    users = relationship('User', backref='role', lazy='raise')

    def __init__(self, name: str = None, permissions=None, **kwargs):
        super(Role, self).__init__(**kwargs)
        if name is not None:
            self.name = name
        if permissions is not None:
            self.permissions = permissions
        elif self.permissions is None:
            self.permissions = 0

    def __str__(self):
        return self.name or ""

    @staticmethod
    async def insert_roles():
        roles = {
            'USER': [Permission.USE],
            'ADMIN': [Permission.USE, Permission.BROADCAST,
                      Permission.SETTINGS_MANAGE, Permission.USERS_MANAGE,
                      Permission.CATALOG_MANAGE, Permission.STATS_VIEW,
                      Permission.BALANCE_MANAGE, Permission.PROMO_MANAGE],
            'OWNER': [Permission.USE, Permission.BROADCAST,
                      Permission.SETTINGS_MANAGE, Permission.USERS_MANAGE,
                      Permission.CATALOG_MANAGE, Permission.ADMINS_MANAGE,
                      Permission.OWN, Permission.STATS_VIEW,
                      Permission.BALANCE_MANAGE, Permission.PROMO_MANAGE],
        }
        default_role = 'USER'
        async with Database().session() as s:
            for r, perms in roles.items():
                result = await s.execute(select(Role).filter_by(name=r))
                role = result.scalars().first()
                if role is None:
                    role = Role(name=r)
                    s.add(role)
                role.reset_permissions()
                for perm in perms:
                    role.add_permission(perm)
                role.default = (role.name == default_role)

    def add_permission(self, perm):
        self.permissions |= perm

    def remove_permission(self, perm):
        self.permissions &= ~perm

    def reset_permissions(self):
        self.permissions = 0

    def has_permission(self, perm):
        return self.permissions & perm == perm

    def __repr__(self):
        return '<Role %r>' % self.name


class User(Database.BASE):
    __tablename__ = 'users'
    telegram_id = Column(BigInteger, primary_key=True)
    telegram_username = Column(String(64), nullable=True, index=True)
    first_name = Column(String(255), nullable=True)
    last_name = Column(String(255), nullable=True)
    profile_updated_at = Column(DateTime(timezone=True), nullable=True)
    role_id = Column(Integer, ForeignKey('roles.id', ondelete="RESTRICT"), default=1, index=True)
    balance = Column(Numeric(12, 2), nullable=False, default=0)
    referral_debt = Column(Numeric(12, 2), nullable=False, default=0, server_default=text("0.00"))
    referral_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="SET NULL"), nullable=True, index=True)
    registration_date = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    is_blocked = Column(Boolean, default=False, index=True)
    language_code = Column(String(16), nullable=True)
    total_spent = Column(Numeric(12, 2), nullable=False, default=0, server_default=text("0.00"))
    total_cashback_earned = Column(Numeric(12, 2), nullable=False, default=0, server_default=text("0.00"))
    vip_tier = Column(String(20), nullable=False, default="member", server_default="member")
    acquisition_source = Column(String(64), nullable=True, index=True)
    last_active_at = Column(DateTime(timezone=True), nullable=True, index=True)
    is_channel_member = Column(Boolean, nullable=True, index=True)
    channel_checked_at = Column(DateTime(timezone=True), nullable=True)
    user_operations = relationship("Operations", back_populates="user_telegram_id", lazy='raise')
    user_goods = relationship("BoughtGoods", back_populates="user_telegram_id", lazy='raise')

    __table_args__ = (
        CheckConstraint('referral_id != telegram_id', name='ck_users_no_self_referral'),
        CheckConstraint('referral_debt >= 0', name='ck_users_referral_debt_nonnegative'),
        Index('ix_users_registration_date', 'registration_date'),
    )

    referral_earnings_received = relationship(
        "ReferralEarnings",
        foreign_keys="ReferralEarnings.referrer_id",
        back_populates="referrer",
        lazy='raise',
    )
    referral_earnings_generated = relationship(
        "ReferralEarnings",
        foreign_keys="ReferralEarnings.referral_id",
        back_populates="referral",
        lazy='raise',
    )

    def __init__(self, telegram_id: int = None, registration_date: datetime.datetime = None, balance=None,
                 referral_id=None, role_id: int = None, language_code: str = None, **kw: Any):
        super().__init__(**kw)
        if telegram_id is not None:
            self.telegram_id = telegram_id
        if role_id is not None:
            self.role_id = role_id
        if balance is not None:
            self.balance = balance
        if referral_id is not None:
            self.referral_id = referral_id
        if registration_date is not None:
            self.registration_date = registration_date
        if language_code is not None:
            self.language_code = language_code

    def __str__(self):
        return str(self.telegram_id)


class TrafficCampaign(Database.BASE):
    """Named deep-link campaign tracking (?start=ad_<code>) for groups, channels & paid ads."""

    __tablename__ = "traffic_campaigns"

    id = Column(Integer, primary_key=True)
    code = Column(String(48), unique=True, nullable=False, index=True)
    name = Column(String(120), nullable=False)
    notes = Column(String(255), nullable=True)
    total_clicks = Column(Integer, nullable=False, default=0, server_default="0")
    is_active = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    def __str__(self) -> str:
        return f"{self.name} (ad_{self.code})"


class StoreSettings(Database.BASE):
    __tablename__ = 'store_settings'
    id = Column(Integer, primary_key=True)
    shop_root_title = Column(String(255), nullable=True)
    shop_root_description = Column(Text, nullable=True)
    main_menu_title = Column(String(255), nullable=True)
    main_menu_description = Column(Text, nullable=True)
    main_menu_image_path = Column(String(500), nullable=True)
    main_menu_image_url = Column(String(500), nullable=True)
    main_menu_footer = Column(String(255), nullable=True)

    shop_root_title_en = Column(String(255), nullable=True)
    shop_root_title_ar = Column(String(255), nullable=True)
    shop_root_title_ru = Column(String(255), nullable=True)
    shop_root_title_zh = Column(String(255), nullable=True)
    shop_root_title_vi = Column(String(255), nullable=True)
    shop_root_title_tr = Column(String(255), nullable=True)
    shop_root_title_es = Column(String(255), nullable=True)

    shop_root_description_en = Column(Text, nullable=True)
    shop_root_description_ar = Column(Text, nullable=True)
    shop_root_description_ru = Column(Text, nullable=True)
    shop_root_description_zh = Column(Text, nullable=True)
    shop_root_description_vi = Column(Text, nullable=True)
    shop_root_description_tr = Column(Text, nullable=True)
    shop_root_description_es = Column(Text, nullable=True)

    main_menu_title_en = Column(String(255), nullable=True)
    main_menu_title_ar = Column(String(255), nullable=True)
    main_menu_title_ru = Column(String(255), nullable=True)
    main_menu_title_zh = Column(String(255), nullable=True)
    main_menu_title_vi = Column(String(255), nullable=True)
    main_menu_title_tr = Column(String(255), nullable=True)
    main_menu_title_es = Column(String(255), nullable=True)

    main_menu_description_en = Column(Text, nullable=True)
    main_menu_description_ar = Column(Text, nullable=True)
    main_menu_description_ru = Column(Text, nullable=True)
    main_menu_description_zh = Column(Text, nullable=True)
    main_menu_description_vi = Column(Text, nullable=True)
    main_menu_description_tr = Column(Text, nullable=True)
    main_menu_description_es = Column(Text, nullable=True)

    main_menu_footer_en = Column(String(255), nullable=True)
    main_menu_footer_ar = Column(String(255), nullable=True)
    main_menu_footer_ru = Column(String(255), nullable=True)
    main_menu_footer_zh = Column(String(255), nullable=True)
    main_menu_footer_vi = Column(String(255), nullable=True)
    main_menu_footer_tr = Column(String(255), nullable=True)
    main_menu_footer_es = Column(String(255), nullable=True)

    root_category_columns = Column(Integer, nullable=False, default=1, server_default="1")
    subcategory_columns = Column(Integer, nullable=False, default=2, server_default="2")
    product_columns = Column(Integer, nullable=False, default=1, server_default="1")
    root_category_buttons_per_row = Column(Integer, nullable=False, default=1, server_default="1")
    referral_percent = Column(Numeric(5, 2), nullable=False, default=5, server_default="5.00")
    restock_notification_mode = Column(String(20), nullable=False, default="manual", server_default="manual")
    receipt_card_enabled = Column(Boolean, nullable=False, default=True, server_default='true')
    social_proof_enabled = Column(Boolean, nullable=False, default=True, server_default='true')
    show_category_stock_count = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    product_button_stock_mode = Column(String(16), nullable=False, default="hidden", server_default="hidden")
    miniapp_url = Column(String(512), nullable=True)
    welcome_emoji_id = Column(String(64), nullable=True)
    greeting_emoji = Column(String(64), nullable=True)
    telegram_id_emoji = Column(String(64), nullable=True)
    balance_emoji = Column(String(64), nullable=True)
    rank_emoji = Column(String(64), nullable=True)
    cashback_emoji = Column(String(64), nullable=True)
    proof_orders_emoji = Column(String(64), nullable=True)
    proof_instant_emoji = Column(String(64), nullable=True)
    proof_support_emoji = Column(String(64), nullable=True)
    footer_emoji = Column(String(64), nullable=True)
    support_username = Column(String(128), nullable=True)
    nav_button_style = Column(String(16), nullable=False, default="primary", server_default="primary")
    pagination_button_style = Column(String(16), nullable=False, default="primary", server_default="primary")
    nav_back_emoji_id = Column(String(64), nullable=True)
    nav_home_emoji_id = Column(String(64), nullable=True)
    welcome_card_style = Column(String(24), nullable=False, default="quote", server_default="quote")
    shop_search_emoji_id = Column(String(64), nullable=True)
    supplier_price_alert_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    supplier_margin_guard_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))

    __table_args__ = (
        CheckConstraint('root_category_columns IN (1, 2, 3)', name='ck_store_settings_root_cols'),
        CheckConstraint('subcategory_columns IN (1, 2, 3)', name='ck_store_settings_subcat_cols'),
        CheckConstraint('product_columns IN (1, 2, 3)', name='ck_store_settings_product_cols'),
        CheckConstraint('root_category_buttons_per_row IN (1, 2, 3)', name='ck_store_settings_root_btns'),
        CheckConstraint('referral_percent >= 0 AND referral_percent <= 100', name='ck_store_settings_referral_percent'),
        CheckConstraint("restock_notification_mode IN ('off', 'manual', 'automatic')", name='ck_store_settings_restock_mode'),
    )


class MainMenuButtonSettings(Database.BASE):
    __tablename__ = 'main_menu_button_settings'
    id = Column(Integer, primary_key=True)
    action_key = Column(String(50), unique=True, nullable=False, index=True)
    label_en = Column(String(255), nullable=True)
    label_ar = Column(String(255), nullable=True)
    label_ru = Column(String(255), nullable=True)
    label_zh = Column(String(255), nullable=True)
    label_vi = Column(String(255), nullable=True)
    label_tr = Column(String(255), nullable=True)
    label_es = Column(String(255), nullable=True)
    is_enabled = Column(Boolean, nullable=False, default=True, server_default='true')
    row_order = Column(Integer, nullable=False, default=0, server_default='0')
    column_order = Column(Integer, nullable=False, default=0, server_default='0')
    owner_only = Column(Boolean, nullable=False, default=False, server_default='false')
    icon_custom_emoji_id = Column(String(64), nullable=True)
    button_style = Column(String(20), nullable=False, default="default", server_default="default")


class Categories(Database.BASE):
    __tablename__ = 'categories'
    id = Column(Integer, primary_key=True)
    name = Column(String(100), unique=True, nullable=False)
    description = Column(Text, nullable=True)

    name_en = Column(String(100), nullable=True)
    name_ar = Column(String(100), nullable=True)
    name_ru = Column(String(100), nullable=True)
    name_zh = Column(String(100), nullable=True)
    name_vi = Column(String(100), nullable=True)
    name_tr = Column(String(100), nullable=True)
    name_es = Column(String(100), nullable=True)

    description_en = Column(Text, nullable=True)
    description_ar = Column(Text, nullable=True)
    description_ru = Column(Text, nullable=True)
    description_zh = Column(Text, nullable=True)
    description_vi = Column(Text, nullable=True)
    description_tr = Column(Text, nullable=True)
    description_es = Column(Text, nullable=True)

    parent_id = Column(Integer, ForeignKey('categories.id', ondelete="SET NULL"), nullable=True, index=True)
    image_path = Column(String(255), nullable=True)
    children_buttons_per_row = Column(Integer, nullable=False, default=1, server_default="1")
    product_buttons_per_row = Column(Integer, nullable=False, default=0, server_default="0")
    display_order = Column(Integer, nullable=False, default=10, server_default="10")
    icon_custom_emoji_id = Column(String(64), nullable=True)
    button_style = Column(String(20), nullable=False, default="auto", server_default="auto")

    items = relationship("Goods", back_populates="category", lazy='raise')
    parent = relationship("Categories", remote_side=[id], back_populates="subcategories")
    subcategories = relationship("Categories", back_populates="parent", lazy='raise')

    __table_args__ = (
        CheckConstraint('children_buttons_per_row IN (1, 2, 3)', name='ck_categories_children_btns'),
        CheckConstraint('product_buttons_per_row IN (0, 1, 2, 3)', name='ck_categories_product_btns'),
        CheckConstraint('display_order >= 0', name='ck_categories_display_order'),
    )

    def __init__(self, name: str = None, **kw: Any):
        super().__init__(**kw)
        if name is not None:
            self.name = name

    def __str__(self):
        return self.name or ""


class Goods(Database.BASE):
    __tablename__ = 'goods'
    id = Column(Integer, primary_key=True)
    name = Column(String(100), unique=True, nullable=False)
    price = Column(Numeric(12, 2), nullable=False)
    description = Column(Text, nullable=False)

    name_en = Column(String(100), nullable=True)
    name_ar = Column(String(100), nullable=True)
    name_ru = Column(String(100), nullable=True)
    name_zh = Column(String(100), nullable=True)
    name_vi = Column(String(100), nullable=True)
    name_tr = Column(String(100), nullable=True)
    name_es = Column(String(100), nullable=True)

    description_en = Column(Text, nullable=True)
    description_ar = Column(Text, nullable=True)
    description_ru = Column(Text, nullable=True)
    description_zh = Column(Text, nullable=True)
    description_vi = Column(Text, nullable=True)
    description_tr = Column(Text, nullable=True)
    description_es = Column(Text, nullable=True)

    category_id = Column(Integer, ForeignKey('categories.id', ondelete="SET NULL"), nullable=True, index=True)
    fulfillment_mode = Column(String(20), nullable=False, default="instant", server_default="instant")
    fulfillment_eta_minutes = Column(Integer, nullable=True)
    manual_instructions_i18n = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    customer_input_intro_i18n = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    is_popular_deal = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    popular_deal_order = Column(Integer, nullable=True)
    image_path = Column(String(255), nullable=True)
    is_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    restock_notification_mode = Column(String(20), nullable=True)
    subscription_days = Column(Integer, nullable=False, default=0, server_default="0")
    icon_custom_emoji_id = Column(String(64), nullable=True)
    button_style = Column(String(20), nullable=False, default="auto", server_default="auto")
    price_tiers = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)

    __table_args__ = (
        CheckConstraint("fulfillment_mode IN ('instant', 'manual')", name='ck_goods_fulfillment_mode'),
        CheckConstraint('fulfillment_eta_minutes IS NULL OR fulfillment_eta_minutes > 0', name='ck_goods_fulfillment_eta_positive'),
        CheckConstraint('popular_deal_order IS NULL OR popular_deal_order >= 0', name='ck_goods_popular_deal_order'),
        CheckConstraint("restock_notification_mode IN ('off', 'manual', 'automatic')", name='ck_goods_restock_mode'),
        Index('ix_goods_is_popular_deal', 'is_popular_deal'),
    )

    category = relationship("Categories", back_populates="items", lazy='raise')
    values = relationship("ItemValues", back_populates="item", cascade="all, delete-orphan", passive_deletes=True, lazy='raise')
    customer_fields = relationship("ProductCustomerField", back_populates="goods", cascade="all, delete-orphan", passive_deletes=True, lazy='raise')

    def __init__(self, name: str = None, price=None, description: str = None, category_id: int = None, **kw: Any):
        super().__init__(**kw)
        if name is not None:
            self.name = name
        if price is not None:
            self.price = price
        if description is not None:
            self.description = description
        if category_id is not None:
            self.category_id = category_id

    def __str__(self):
        return self.name or ""


class ProductCustomerField(Database.BASE):
    __tablename__ = 'product_customer_fields'
    id = Column(Integer, primary_key=True)
    goods_id = Column(Integer, ForeignKey('goods.id', ondelete="CASCADE"), nullable=False, index=True)
    field_key = Column(String(64), nullable=False)
    field_type = Column(String(20), nullable=False)
    label_i18n = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=False)
    placeholder_i18n = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    help_text_i18n = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    required = Column(Boolean, default=True, server_default=text("true"), nullable=False)
    is_sensitive = Column(Boolean, default=False, server_default=text("false"), nullable=False)
    scope = Column(String(20), default="per_order", server_default="per_order", nullable=False)
    sort_order = Column(Integer, default=0, server_default=text("0"), nullable=False)
    is_active = Column(Boolean, default=True, server_default=text("true"), nullable=False)
    min_length = Column(Integer, nullable=True)
    max_length = Column(Integer, nullable=True)
    select_options_i18n = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint('goods_id', 'field_key', name='uq_product_customer_field_key'),
        CheckConstraint("field_type IN ('text', 'textarea', 'email', 'phone', 'username', 'url', 'select', 'secret')", name='ck_prod_cust_field_type'),
        CheckConstraint("scope IN ('per_order', 'per_unit')", name='ck_prod_cust_field_scope'),
        CheckConstraint('sort_order >= 0', name='ck_prod_cust_field_sort_pos'),
        CheckConstraint('min_length IS NULL OR min_length >= 0', name='ck_prod_cust_field_min_len'),
        CheckConstraint('max_length IS NULL OR max_length > 0', name='ck_prod_cust_field_max_len'),
        Index('ix_prod_cust_field_goods_active_sort', 'goods_id', 'is_active', 'sort_order'),
    )

    goods = relationship("Goods", back_populates="customer_fields", lazy='raise')

    def __str__(self):
        return f"{self.goods_id}:{self.field_key}"


class ItemValues(Database.BASE):
    __tablename__ = 'item_values'
    id = Column(Integer, primary_key=True)
    item_id = Column(Integer, ForeignKey('goods.id', ondelete="CASCADE"), nullable=False, index=True)
    value = Column(Text, nullable=True)
    is_infinity = Column(Boolean, nullable=False)
    item = relationship("Goods", back_populates="values", lazy='raise')

    __table_args__ = (
        UniqueConstraint('item_id', 'value', name='uq_item_value_per_item'),
        Index('ix_item_values_item_inf', 'item_id', 'is_infinity'),
    )

    def __init__(self, item_id: int = None, value: str = None, is_infinity: bool = None, **kw: Any):
        super().__init__(**kw)
        if item_id is not None:
            self.item_id = item_id
        if value is not None:
            self.value = value
        if is_infinity is not None:
            self.is_infinity = is_infinity

    def __str__(self):
        return f"#{self.id} ({self.item_id})"

class Order(Database.BASE):
    __tablename__ = 'orders'
    id = Column(Integer, primary_key=True)
    public_id = Column(String(32), unique=True, nullable=False, index=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="SET NULL"), nullable=True, index=True)
    status = Column(String(20), nullable=False, default="pending")
    currency = Column(String(8), nullable=False, default="USD")
    subtotal = Column(Numeric(12, 2), nullable=False, default=0)
    discount_total = Column(Numeric(12, 2), nullable=False, default=0)
    total = Column(Numeric(12, 2), nullable=False, default=0)
    promo_code_snapshot = Column(String(50), nullable=True)
    sale_campaign_id = Column(Integer, nullable=True, index=True)
    sale_discount_total = Column(Numeric(12, 2), nullable=False, default=0, server_default=text("0.00"))

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    paid_at = Column(DateTime(timezone=True), nullable=True)
    processing_started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    failed_at = Column(DateTime(timezone=True), nullable=True)
    failure_code = Column(String(64), nullable=True)
    cashback_awarded = Column(Numeric(12, 2), nullable=False, default=0, server_default=text("0.00"))
    cashback_processed = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    renewal_reminder_sent_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('pending', 'paid', 'processing', 'completed', 'cancelled', 'failed', 'refunded')", name='ck_order_status'),
        CheckConstraint('subtotal >= 0', name='ck_order_subtotal_pos'),
        CheckConstraint('discount_total >= 0', name='ck_order_discount_pos'),
        CheckConstraint('total >= 0', name='ck_order_total_pos'),
        CheckConstraint('discount_total <= subtotal', name='ck_order_discount_max'),
        Index('ix_order_user_created', 'user_id', 'created_at'),
        Index('ix_order_user_status', 'user_id', 'status'),
        Index('ix_order_status_created', 'status', 'created_at'),
    )

    user = relationship("User", backref="orders", lazy='raise')
    items = relationship("OrderItem", back_populates="order", lazy='raise', cascade="all, delete-orphan")

    def __str__(self):
        return self.public_id or ""


class OrderItem(Database.BASE):
    __tablename__ = 'order_items'
    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey('orders.id', ondelete="CASCADE"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey('goods.id', ondelete="SET NULL"), nullable=True, index=True)

    product_name_snapshot = Column(String(255), nullable=False)
    product_description_snapshot = Column(Text, nullable=True)
    quantity = Column(Integer, nullable=False, default=1)

    unit_price = Column(Numeric(12, 2), nullable=False)
    subtotal = Column(Numeric(12, 2), nullable=False)
    discount_total = Column(Numeric(12, 2), nullable=False, default=0)
    total = Column(Numeric(12, 2), nullable=False)

    fulfillment_status = Column(String(20), nullable=False, default="pending")

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint('quantity > 0', name='ck_order_item_qty_positive'),
        CheckConstraint("fulfillment_status IN ('pending', 'processing', 'delivered', 'failed', 'cancelled', 'refunded')", name='ck_order_item_fstatus'),
        CheckConstraint('subtotal >= 0', name='ck_order_item_subtotal_pos'),
        CheckConstraint('discount_total >= 0', name='ck_order_item_discount_pos'),
        CheckConstraint('total >= 0', name='ck_order_item_total_pos'),
        CheckConstraint('discount_total <= subtotal', name='ck_order_item_discount_max'),
        Index('ix_order_item_order_fstatus', 'order_id', 'fulfillment_status'),
        Index('ix_order_item_fstatus', 'fulfillment_status'),
    )

    order = relationship("Order", back_populates="items", lazy='raise')
    item = relationship("Goods", backref="order_items", lazy='raise')
    bought_goods = relationship("BoughtGoods", back_populates="order_item", lazy='raise')

    def __str__(self):
        return f"{self.product_name_snapshot} x{self.quantity}"


class BoughtGoods(Database.BASE):
    __tablename__ = 'bought_goods'
    id = Column(Integer, primary_key=True)
    item_name = Column(String(100), nullable=False, index=True)
    value = Column(Text, nullable=False)
    price = Column(Numeric(12, 2), nullable=False)
    buyer_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="SET NULL"), nullable=True, index=True)
    bought_datetime = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    unique_id = Column(BigInteger, nullable=False, unique=True)

    order_id = Column(Integer, ForeignKey('orders.id', ondelete="SET NULL"), nullable=True, index=True)
    order_item_id = Column(Integer, ForeignKey('order_items.id', ondelete="SET NULL"), nullable=True, index=True)

    user_telegram_id = relationship("User", back_populates="user_goods", lazy='raise')
    order = relationship("Order", backref="bought_goods", lazy='raise')
    order_item = relationship("OrderItem", back_populates="bought_goods", lazy='raise')

    __table_args__ = (
        Index('ix_bought_goods_datetime', 'bought_datetime'),
        Index('ix_bought_goods_buyer_datetime', 'buyer_id', 'bought_datetime'),
    )

    def __init__(self, name: str = None, value: str = None, price=None, bought_datetime=None,
                 unique_id=None, buyer_id: int = None, order_id: int = None, order_item_id: int = None, **kw: Any):
        super().__init__(**kw)
        if name is not None:
            self.item_name = name
        if value is not None:
            self.value = value
        if price is not None:
            self.price = price
        if buyer_id is not None:
            self.buyer_id = buyer_id
        if bought_datetime is not None:
            self.bought_datetime = bought_datetime
        if unique_id is not None:
            self.unique_id = unique_id
        if order_id is not None:
            self.order_id = order_id
        if order_item_id is not None:
            self.order_item_id = order_item_id

    def __str__(self):
        return self.item_name or ""


class Operations(Database.BASE):
    __tablename__ = 'operations'
    id = Column(Integer, primary_key=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="SET NULL"), nullable=True, index=True)
    operation_value = Column(Numeric(12, 2), nullable=False)
    operation_time = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    user_telegram_id = relationship("User", back_populates="user_operations", lazy='raise')

    __table_args__ = (
        Index('ix_operations_time', 'operation_time'),
    )

    def __init__(self, user_id: int = None, operation_value=None, operation_time=None, **kw: Any):
        super().__init__(**kw)
        if user_id is not None:
            self.user_id = user_id
        if operation_value is not None:
            self.operation_value = operation_value
        if operation_time is not None:
            self.operation_time = operation_time

    def __str__(self):
        return f"#{self.id}"


class Payments(Database.BASE):
    __tablename__ = "payments"
    id = Column(Integer, primary_key=True)
    provider = Column(String(32), nullable=False, index=True)
    external_id = Column(String(128), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="SET NULL"), nullable=True, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    currency = Column(String(8), nullable=False)
    status = Column(String(16), nullable=False, default="pending")
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint('provider', 'external_id', name='uq_payment_provider_ext'),
        Index('ix_payments_status_created', 'status', 'created_at'),
    )

    def __str__(self):
        return f"{self.provider}:{self.external_id}"


class ReferralConversions(Database.BASE):
    __tablename__ = 'referral_conversions'

    id = Column(Integer, primary_key=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="RESTRICT"), nullable=False, index=True)
    gross_amount = Column(Numeric(12, 2), nullable=False)
    debt_offset = Column(Numeric(12, 2), nullable=False)
    balance_credit = Column(Numeric(12, 2), nullable=False)
    balance_operation_id = Column(Integer, ForeignKey('operations.id', ondelete="RESTRICT"), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    user = relationship("User", backref="referral_conversions", lazy='raise')
    operation = relationship("Operations", lazy='raise')

    __table_args__ = (
        CheckConstraint('gross_amount > 0', name='ck_rc_gross_positive'),
        CheckConstraint('debt_offset >= 0', name='ck_rc_debt_offset_nonnegative'),
        CheckConstraint('balance_credit >= 0', name='ck_rc_balance_credit_nonnegative'),
        CheckConstraint('gross_amount = debt_offset + balance_credit', name='ck_rc_gross_math'),
        CheckConstraint(
            '(balance_credit = 0 AND balance_operation_id IS NULL) OR '
            '(balance_credit > 0 AND balance_operation_id IS NOT NULL)',
            name='ck_rc_balance_operation',
        ),
        Index('ix_referral_conversions_user_created', 'user_id', 'created_at'),
    )


class ReferralEarnings(Database.BASE):
    __tablename__ = 'referral_earnings'

    id = Column(Integer, primary_key=True)
    referrer_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="RESTRICT"), nullable=False, index=True)
    referral_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="RESTRICT"), nullable=True, index=True)
    amount = Column(Numeric(12, 2), nullable=False)
    original_amount = Column(Numeric(12, 2), nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    status = Column(String(32), nullable=False, default="pending", server_default="pending")
    earning_type = Column(String(32), nullable=False, default="order_purchase", server_default="order_purchase")
    bought_goods_id = Column(Integer, ForeignKey('bought_goods.id', ondelete="RESTRICT"), nullable=True)
    order_item_id = Column(Integer, ForeignKey('order_items.id', ondelete="RESTRICT"), nullable=True)
    admin_identity = Column(String(100), nullable=True)
    reason = Column(Text, nullable=True)
    ready_at = Column(DateTime(timezone=True), nullable=True)
    converted_at = Column(DateTime(timezone=True), nullable=True)
    reversed_at = Column(DateTime(timezone=True), nullable=True)
    commission_base_amount = Column(Numeric(12, 2), nullable=True)
    commission_rate = Column(Numeric(5, 2), nullable=True)
    balance_recovered = Column(Numeric(12, 2), nullable=True)
    debt_added = Column(Numeric(12, 2), nullable=True)
    reversal_of_id = Column(Integer, ForeignKey('referral_earnings.id', ondelete='RESTRICT'), nullable=True)
    conversion_id = Column(Integer, ForeignKey('referral_conversions.id', ondelete='RESTRICT'), nullable=True, index=True)
    idempotency_key = Column(String(100), nullable=True)

    referrer = relationship(
        "User",
        foreign_keys="ReferralEarnings.referrer_id",
        back_populates="referral_earnings_received",
        lazy='raise',
    )
    referral = relationship(
        "User",
        foreign_keys="ReferralEarnings.referral_id",
        back_populates="referral_earnings_generated",
        lazy='raise',
    )
    bought_goods = relationship("BoughtGoods", lazy='raise')
    order_item = relationship("OrderItem", lazy='raise')
    reversal_of = relationship("ReferralEarnings", remote_side=[id], lazy='raise')
    conversion = relationship("ReferralConversions", backref="earnings", lazy='raise')

    __table_args__ = (
        CheckConstraint('referral_id IS NULL OR referrer_id != referral_id', name='ck_referral_earnings_no_self_referral'),
        CheckConstraint('amount <> 0', name='ck_re_amount_not_zero'),
        CheckConstraint(
            "status IN ('pending', 'available', 'converted', 'settled', 'applied', 'reversed')",
            name='ck_re_status',
        ),
        CheckConstraint(
            "earning_type IN ('order_purchase', 'legacy_topup', 'manual_adjustment', 'compensating_reversal')",
            name='ck_re_type',
        ),
        CheckConstraint(
            "(earning_type = 'order_purchase' AND amount > 0 "
            "AND referral_id IS NOT NULL "
            "AND ((bought_goods_id IS NOT NULL AND order_item_id IS NULL) "
            "OR (bought_goods_id IS NULL AND order_item_id IS NOT NULL)) "
            "AND commission_base_amount > 0 "
            "AND commission_rate >= 0 AND commission_rate <= 100 "
            "AND status IN ('pending', 'available', 'converted', 'reversed')) "
            "OR (earning_type = 'legacy_topup' AND amount > 0 AND referral_id IS NOT NULL "
            "AND status = 'settled' AND bought_goods_id IS NULL AND order_item_id IS NULL) "
            "OR (earning_type = 'manual_adjustment' AND admin_identity IS NOT NULL "
            "AND reason IS NOT NULL AND length(trim(reason)) > 0 "
            "AND ((amount > 0 AND status IN ('available', 'converted')) "
            "OR (amount < 0 AND status = 'applied'))) "
            "OR (earning_type = 'compensating_reversal' AND amount < 0 "
            "AND status = 'applied' AND reversal_of_id IS NOT NULL)",
            name='ck_re_status_matrix',
        ),
        CheckConstraint(
            "(status = 'pending') OR (status = 'available' AND ready_at IS NOT NULL) "
            "OR (status = 'converted' AND conversion_id IS NOT NULL AND converted_at IS NOT NULL) "
            "OR (status = 'reversed' AND reversed_at IS NOT NULL) "
            "OR status IN ('settled', 'applied')",
            name='ck_re_lifecycle_fields',
        ),
        CheckConstraint(
            "earning_type NOT IN ('manual_adjustment', 'compensating_reversal') "
            "OR amount > 0 "
            "OR (balance_recovered IS NOT NULL AND debt_added IS NOT NULL "
            "AND balance_recovered >= 0 AND debt_added >= 0 "
            "AND balance_recovered + debt_added = -amount)",
            name='ck_re_debit_audit_math',
        ),
        CheckConstraint(
            "earning_type = 'order_purchase' OR (bought_goods_id IS NULL AND order_item_id IS NULL)",
            name='ck_re_sources_order_only',
        ),
        Index('ix_referral_earnings_referrer_created', 'referrer_id', 'created_at'),
        Index('ix_referral_earnings_referral_created', 'referral_id', 'created_at'),
        Index('ix_referral_earnings_referrer_status', 'referrer_id', 'status'),
        Index('ix_referral_earnings_status_ready_at', 'status', 'ready_at', 'id'),
        Index(
            'uq_ref_earning_bought_goods', 'bought_goods_id', unique=True,
            postgresql_where=text("earning_type = 'order_purchase' AND bought_goods_id IS NOT NULL"),
            sqlite_where=text("earning_type = 'order_purchase' AND bought_goods_id IS NOT NULL"),
        ),
        Index(
            'uq_ref_earning_order_item', 'order_item_id', unique=True,
            postgresql_where=text("earning_type = 'order_purchase' AND order_item_id IS NOT NULL"),
            sqlite_where=text("earning_type = 'order_purchase' AND order_item_id IS NOT NULL"),
        ),
        Index(
            'uq_ref_earning_reversal_of', 'reversal_of_id', unique=True,
            postgresql_where=text("earning_type = 'compensating_reversal' AND reversal_of_id IS NOT NULL"),
            sqlite_where=text("earning_type = 'compensating_reversal' AND reversal_of_id IS NOT NULL"),
        ),
        Index(
            'uq_ref_earning_idempotency', 'idempotency_key', unique=True,
            postgresql_where=text('idempotency_key IS NOT NULL'),
            sqlite_where=text('idempotency_key IS NOT NULL'),
        ),
    )

    def __init__(self, referrer_id: int = None, referral_id: int = None, amount=None, original_amount=None, **kw: Any):
        super().__init__(**kw)
        if referrer_id is not None:
            self.referrer_id = referrer_id
        if referral_id is not None:
            self.referral_id = referral_id
        if amount is not None:
            self.amount = amount
        if original_amount is not None:
            self.original_amount = original_amount

    def __str__(self):
        return f"#{self.id}"


class AuditLog(Database.BASE):
    __tablename__ = 'audit_log'
    id = Column(Integer, primary_key=True)
    timestamp = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    level = Column(String(8), nullable=False, default="INFO")
    user_id = Column(BigInteger, nullable=True)
    action = Column(String(64), nullable=False)
    resource_type = Column(String(32), nullable=True)
    resource_id = Column(String(128), nullable=True)
    details = Column(Text, nullable=True)
    ip_address = Column(String(45), nullable=True)

    __table_args__ = (
        Index('ix_audit_log_timestamp', 'timestamp'),
        Index('ix_audit_log_user_id', 'user_id'),
        Index('ix_audit_log_action', 'action'),
    )

    def __repr__(self):
        return f'<AuditLog {self.action} user={self.user_id} @ {self.timestamp}>'

    def __str__(self):
        return self.action or ""


class PromoCodes(Database.BASE):
    __tablename__ = 'promo_codes'
    id = Column(Integer, primary_key=True)
    code = Column(String(50), unique=True, nullable=False, index=True)
    discount_type = Column(String(10), nullable=False)  # 'percent' | 'fixed'
    discount_value = Column(Numeric(12, 2), nullable=False)
    max_uses = Column(Integer, nullable=False, default=0)  # 0 = unlimited
    current_uses = Column(Integer, nullable=False, default=0)
    expires_at = Column(DateTime(timezone=True), nullable=True)
    category_id = Column(Integer, ForeignKey('categories.id', ondelete='SET NULL'), nullable=True)
    item_id = Column(Integer, ForeignKey('goods.id', ondelete='SET NULL'), nullable=True)
    target_user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='SET NULL'), nullable=True, index=True)
    is_public_listed = Column(Boolean, nullable=False, default=False, server_default=text("false"), index=True)
    description = Column(String(255), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    def __str__(self):
        return self.code or ""


class PromoCodeUsages(Database.BASE):
    __tablename__ = 'promo_code_usages'
    id = Column(Integer, primary_key=True)
    promo_id = Column(Integer, ForeignKey('promo_codes.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='CASCADE'), nullable=False)
    used_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    __table_args__ = (UniqueConstraint('promo_id', 'user_id', name='uq_promo_usage_per_user'),)


class CartItems(Database.BASE):
    __tablename__ = 'cart_items'
    id = Column(Integer, primary_key=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='CASCADE'), nullable=False, index=True)
    item_name = Column(String(100), nullable=False)
    promo_code = Column(String(50), nullable=True)
    added_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    def __str__(self):
        return self.item_name or ""


class Reviews(Database.BASE):
    __tablename__ = 'reviews'
    id = Column(Integer, primary_key=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='CASCADE'), nullable=False, index=True)
    product_id = Column(Integer, ForeignKey('goods.id', ondelete='CASCADE'), nullable=True, index=True)
    order_id = Column(Integer, ForeignKey('orders.id', ondelete='CASCADE'), nullable=True, index=True)
    order_item_id = Column(Integer, ForeignKey('order_items.id', ondelete='CASCADE'), nullable=True, unique=True, index=True)
    item_name = Column(String(100), nullable=True, index=True)
    rating = Column(Integer, nullable=False)  # 1-5
    comment = Column(Text, nullable=True)
    status = Column(String(20), nullable=False, default='pending', server_default='pending')
    is_featured = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    admin_reply = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    moderated_at = Column(DateTime(timezone=True), nullable=True)
    moderated_by = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='SET NULL'), nullable=True)

    __table_args__ = (
        CheckConstraint('rating >= 1 AND rating <= 5', name='ck_review_rating_range'),
        CheckConstraint("status IN ('pending', 'approved', 'hidden', 'rejected')", name='ck_review_status_enum'),
        Index('ix_reviews_status', 'status'),
        Index('ix_reviews_is_featured', 'is_featured'),
        Index('ix_reviews_created_at', 'created_at'),
    )

    product = relationship("Goods", lazy='raise')
    order = relationship("Order", lazy='raise')
    order_item = relationship("OrderItem", lazy='raise')
    user = relationship("User", foreign_keys=[user_id], lazy='raise')
    moderator = relationship("User", foreign_keys=[moderated_by], lazy='raise')

    def __str__(self):
        return f"{self.item_name or self.product_id} ({self.rating}★)"


class ProductRestockSubscription(Database.BASE):
    __tablename__ = 'product_restock_subscriptions'

    id = Column(Integer, primary_key=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="CASCADE"), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey('goods.id', ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(20), nullable=False, default="active", index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    notified_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    processing_started_at = Column(DateTime(timezone=True), nullable=True)
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)
    notification_pending = Column(Boolean, nullable=False, default=False, server_default=text("false"))

    __table_args__ = (
        UniqueConstraint('user_id', 'item_id', name='uq_restock_sub_user_item'),
        Index('ix_restock_sub_status', 'status'),
        Index('ix_restock_sub_item_status', 'item_id', 'status'),
        Index('ix_restock_sub_status_pending', 'status', 'notification_pending'),
    )

    user = relationship("User", backref="restock_subscriptions", lazy='raise')
    item = relationship("Goods", backref=backref("restock_subscriptions", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')

    def __str__(self):
        return f"Sub #{self.id} (User {self.user_id}, Item {self.item_id})"

class CheckoutIntakeDraft(Database.BASE):
    __tablename__ = 'checkout_intake_drafts'
    id = Column(Integer, primary_key=True)
    public_token = Column(String(128), unique=True, nullable=False, index=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="CASCADE"), nullable=False, index=True)
    goods_id = Column(Integer, ForeignKey('goods.id', ondelete="CASCADE"), nullable=False, index=True)
    quantity = Column(Integer, nullable=False)
    status = Column(String(20), nullable=False, default="pending")
    schema_fingerprint = Column(String(64), nullable=False)
    encrypted_payload = Column(Text, nullable=False)
    encryption_version = Column(Integer, nullable=False)
    current_step = Column(Integer, nullable=False, default=0, server_default=text("0"))

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)
    consumed_at = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    invalidated_at = Column(DateTime(timezone=True), nullable=True)

    order_id = Column(Integer, ForeignKey('orders.id', ondelete="SET NULL"), unique=True, nullable=True)

    __table_args__ = (
        CheckConstraint('quantity > 0', name='ck_draft_quantity_pos'),
        CheckConstraint('current_step >= 0', name='ck_draft_current_step_pos'),
        CheckConstraint('encryption_version > 0', name='ck_draft_enc_ver_pos'),
        CheckConstraint("status IN ('pending', 'consumed', 'expired', 'cancelled', 'invalidated')", name='ck_draft_status'),
        CheckConstraint('expires_at > created_at', name='ck_draft_expires_after_created'),
        CheckConstraint("(status != 'consumed') OR (consumed_at IS NOT NULL)", name='ck_draft_consumed_time'),
        CheckConstraint("(status != 'cancelled') OR (cancelled_at IS NOT NULL)", name='ck_draft_cancelled_time'),
        CheckConstraint("(status != 'invalidated') OR (invalidated_at IS NOT NULL)", name='ck_draft_invalidated_time'),
        Index('ix_draft_user_status_updated', 'user_id', 'status', 'updated_at'),
        Index('ix_draft_user_goods_status', 'user_id', 'goods_id', 'status'),
        Index('ix_draft_status_expires', 'status', 'expires_at'),
        Index('ix_draft_goods_status', 'goods_id', 'status'),
    )

    user = relationship("User", backref=backref("checkout_drafts", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')
    goods = relationship("Goods", backref=backref("checkout_drafts", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')
    order = relationship("Order", backref="checkout_draft", lazy='raise')

    def __str__(self):
        return f"Draft #{self.id} ({self.status})"


class OrderCustomerInput(Database.BASE):
    __tablename__ = 'order_customer_inputs'
    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey('orders.id', ondelete="CASCADE"), nullable=False, index=True)
    order_item_id = Column(Integer, ForeignKey('order_items.id', ondelete="CASCADE"), nullable=False, index=True)
    original_field_id = Column(Integer, ForeignKey('product_customer_fields.id', ondelete="SET NULL"), nullable=True, index=True)

    field_key_snapshot = Column(String(64), nullable=False)
    label_i18n_snapshot = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=False)
    field_type_snapshot = Column(String(20), nullable=False)
    scope_snapshot = Column(String(20), nullable=False)
    unit_index = Column(Integer, nullable=False)

    is_sensitive = Column(Boolean, nullable=False)
    encrypted_value = Column(Text, nullable=False)
    masked_preview = Column(String(255), nullable=False)
    encryption_version = Column(Integer, nullable=False)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint(
            "(scope_snapshot = 'per_order' AND unit_index = 0) OR (scope_snapshot = 'per_unit' AND unit_index > 0)",
            name='ck_oci_scope_unit_index'
        ),
        UniqueConstraint('order_item_id', 'field_key_snapshot', 'unit_index', name='uq_oci_item_key_unit'),
    )

    order = relationship("Order", backref=backref("customer_inputs", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')
    order_item = relationship("OrderItem", backref=backref("customer_inputs", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')

    def __str__(self):
        return f"Input #{self.id} for OrderItem {self.order_item_id}"


class ManualFulfillmentJob(Database.BASE):
    __tablename__ = 'manual_fulfillment_jobs'
    id = Column(Integer, primary_key=True)
    order_item_id = Column(Integer, ForeignKey('order_items.id', ondelete="CASCADE"), unique=True, nullable=False)
    status = Column(String(20), nullable=False, default="queued")
    version = Column(Integer, nullable=False, default=1, server_default=text("1"))

    started_at = Column(DateTime(timezone=True), nullable=True)
    waiting_customer_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)
    started_by = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="SET NULL"), nullable=True)
    completed_by = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="SET NULL"), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("status IN ('queued', 'in_progress', 'waiting_customer', 'completed', 'failed', 'cancelled')", name='ck_mfj_status'),
        CheckConstraint('version > 0', name='ck_mfj_version_pos'),
    )

    order_item = relationship("OrderItem", backref=backref("fulfillment_job", cascade="all, delete-orphan", passive_deletes=True, uselist=False), lazy='raise')

    def __str__(self):
        return f"Job #{self.id} ({self.status})"


class ManualOrderInteraction(Database.BASE):
    __tablename__ = 'manual_order_interactions'
    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey('orders.id', ondelete="CASCADE"), nullable=False, index=True)
    fulfillment_job_id = Column(Integer, ForeignKey('manual_fulfillment_jobs.id', ondelete="CASCADE"), nullable=False, index=True)

    direction = Column(String(20), nullable=False) # admin_to_customer, customer_to_admin, system
    kind = Column(String(30), nullable=False) # message, verification_request, customer_reply, status_change, completion

    encrypted_content = Column(Text, nullable=True)
    safe_preview = Column(Text, nullable=True)
    is_sensitive = Column(Boolean, nullable=False, default=False)

    telegram_message_id = Column(BigInteger, nullable=True)

    sent_at = Column(DateTime(timezone=True), nullable=True)
    failed_at = Column(DateTime(timezone=True), nullable=True)
    read_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_by = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="SET NULL"), nullable=True)

    __table_args__ = (
        CheckConstraint("direction IN ('admin_to_customer', 'customer_to_admin', 'system')", name='ck_moi_direction'),
        CheckConstraint("kind IN ('message', 'verification_request', 'customer_reply', 'status_change', 'completion')", name='ck_moi_kind'),
    )

    order = relationship("Order", backref=backref("interactions", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')
    job = relationship("ManualFulfillmentJob", backref=backref("interactions", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')

    def __str__(self):
        return f"Interaction #{self.id} ({self.kind})"


class ManualOrderNotification(Database.BASE):
    __tablename__ = 'manual_order_notifications'
    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey('orders.id', ondelete="CASCADE"), nullable=False, index=True)
    fulfillment_job_id = Column(Integer, ForeignKey('manual_fulfillment_jobs.id', ondelete="CASCADE"), nullable=False, index=True)

    idempotency_key = Column(String(128), nullable=False, unique=True, index=True)
    status = Column(String(20), nullable=False, default="pending")
    attempts = Column(Integer, nullable=False, default=0)
    last_error = Column(Text, nullable=True)

    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    sent_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('pending', 'sent', 'failed')", name='ck_mon_status'),
    )

    order = relationship("Order", backref=backref("notifications", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')
    job = relationship("ManualFulfillmentJob", backref=backref("notifications", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')

    def __str__(self):
        return f"Notification #{self.id} ({self.status})"


class ManualOrderConversationSession(Database.BASE):
    __tablename__ = 'manual_order_conversation_sessions'
    id = Column(Integer, primary_key=True)
    telegram_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="CASCADE"), nullable=False, index=True)
    order_id = Column(Integer, ForeignKey('orders.id', ondelete="CASCADE"), nullable=False, index=True)
    fulfillment_job_id = Column(Integer, ForeignKey('manual_fulfillment_jobs.id', ondelete="CASCADE"), nullable=False, index=True)

    status = Column(String(20), nullable=False, default="active")

    opened_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_activity_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    expires_at = Column(DateTime(timezone=True), nullable=False)
    closed_at = Column(DateTime(timezone=True), nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("status IN ('active', 'closed', 'expired')", name='ck_mocs_status'),
        Index('ix_manual_order_conversation_sessions_active_user', 'telegram_id', unique=True, postgresql_where=text("status = 'active'"), sqlite_where=text("status = 'active'")),
    )

    user = relationship("User", backref=backref("conversation_sessions", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')
    order = relationship("Order", backref=backref("conversation_sessions", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')
    job = relationship("ManualFulfillmentJob", backref=backref("conversation_sessions", cascade="all, delete-orphan", passive_deletes=True), lazy='raise')

    def __str__(self):
        return f"Session #{self.id} ({self.status})"


class BroadcastCampaign(Database.BASE):
    __tablename__ = 'broadcast_campaigns'
    id = Column(Integer, primary_key=True)
    admin_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='SET NULL'), nullable=True)
    target_locale = Column(String(16), nullable=True)
    message_text = Column(Text, nullable=True)
    photo_file_id = Column(Text, nullable=True)
    parse_mode = Column(String(16), nullable=True)
    restock_item_id = Column(Integer, ForeignKey('goods.id', ondelete='SET NULL'), nullable=True)
    status = Column(String(20), nullable=False, default='draft')

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    run_started_at = Column(DateTime(timezone=True), nullable=True)
    run_ended_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('draft', 'confirmed', 'running', 'completed', 'cancelled', 'failed')", name='ck_broadcast_campaign_status'),
        Index('uq_broadcast_campaign_single_active', text('(1)'), unique=True, postgresql_where=text("status IN ('confirmed', 'running')"), sqlite_where=text("status IN ('confirmed', 'running')")),
    )
    admin = relationship("User", foreign_keys=[admin_id], lazy='raise')
    restock_item = relationship("Goods", foreign_keys=[restock_item_id], lazy='raise')
    recipients = relationship("BroadcastRecipient", back_populates="campaign", cascade="all, delete-orphan", lazy='raise')

    def __str__(self):
        return f"Campaign #{self.id} ({self.status})"


class BroadcastRecipient(Database.BASE):
    __tablename__ = 'broadcast_recipients'
    id = Column(BigInteger().with_variant(Integer, 'sqlite'), primary_key=True, autoincrement=True)
    campaign_id = Column(Integer, ForeignKey('broadcast_campaigns.id', ondelete='CASCADE'), nullable=False)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='CASCADE'), nullable=False)

    status = Column(String(20), nullable=False, default='pending')
    attempts = Column(Integer, nullable=False, default=0, server_default=text("0"))
    next_attempt_at = Column(DateTime(timezone=True), nullable=True)
    claimed_at = Column(DateTime(timezone=True), nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=True)
    error_message = Column(Text, nullable=True)

    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint('campaign_id', 'user_id', name='uq_broadcast_recipient_campaign_user'),
        Index('ix_broadcast_recipients_campaign_status', 'campaign_id', 'status'),
        CheckConstraint("status IN ('pending', 'sending', 'sent', 'failed', 'blocked', 'cancelled', 'uncertain')", name='ck_broadcast_recipient_status'),
    )
    campaign = relationship("BroadcastCampaign", back_populates="recipients", lazy='raise')
    user = relationship("User", foreign_keys=[user_id], lazy='raise')

    def __str__(self):
        return f"Recipient #{self.id} (Camp {self.campaign_id}, User {self.user_id})"


class AutomationSettings(Database.BASE):
    """Singleton (id=1) settings for Phase 6D-2 post-purchase follow-up and 6D-3 abandoned recovery."""
    __tablename__ = 'automation_settings'
    id = Column(Integer, primary_key=True, default=1)

    # Phase 6D-2: Post-purchase follow-up
    followup_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    followup_delay_hours = Column(Integer, nullable=False, default=24, server_default="24")
    followup_attach_coupon = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    followup_coupon_type = Column(String(10), nullable=False, default="percent", server_default="percent")
    followup_coupon_value = Column(Numeric(12, 2), nullable=False, default=10, server_default="10.00")
    followup_coupon_expiry_hours = Column(Integer, nullable=False, default=72, server_default="72")

    # Phase 6D-3: Abandoned intent recovery
    abandoned_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    abandoned_delay_minutes = Column(Integer, nullable=False, default=60, server_default="60")
    abandoned_cooldown_hours = Column(Integer, nullable=False, default=24, server_default="24")
    abandoned_attach_coupon = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    abandoned_offer_mode = Column(String(20), nullable=False, default="promo_code", server_default="promo_code")
    abandoned_coupon_type = Column(String(10), nullable=False, default="percent", server_default="percent")
    abandoned_coupon_value = Column(Numeric(12, 2), nullable=False, default=10, server_default="10.00")
    abandoned_coupon_expiry_hours = Column(Integer, nullable=False, default=24, server_default="24")

    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("followup_coupon_type IN ('percent', 'fixed')", name='ck_auto_followup_coupon_type'),
        CheckConstraint("abandoned_coupon_type IN ('percent', 'fixed')", name='ck_auto_abandoned_coupon_type'),
        CheckConstraint("abandoned_offer_mode IN ('promo_code', 'direct_price')", name='ck_auto_abandoned_offer_mode'),
    )


class OrderFollowupLog(Database.BASE):
    """Tracks post-purchase follow-up delivery so each completed order is followed up at most once."""
    __tablename__ = 'order_followup_logs'
    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey('orders.id', ondelete='CASCADE'), unique=True, nullable=False, index=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='SET NULL'), nullable=True, index=True)
    status = Column(String(20), nullable=False, default='sent')
    promo_code = Column(String(50), nullable=True)
    error_message = Column(String(255), nullable=True)
    sent_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("status IN ('sent', 'skipped', 'failed')", name='ck_order_followup_status'),
    )


class AbandonedPurchaseIntent(Database.BASE):
    """Tracks high-intent product/quantity selections that did not convert into an order."""
    __tablename__ = 'abandoned_purchase_intents'
    id = Column(Integer, primary_key=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='CASCADE'), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey('goods.id', ondelete='CASCADE'), nullable=False, index=True)
    quantity = Column(Integer, nullable=False, default=1)
    status = Column(String(20), nullable=False, default='open', index=True)
    promo_code = Column(String(50), nullable=True)
    error_message = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    reminded_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('open', 'converted', 'reminded', 'skipped', 'failed')", name='ck_abandoned_intent_status'),
    )


class PaymentProviderSettings(Database.BASE):
    """Per-provider configuration for Phase 7 automated crypto & exchange payments."""
    __tablename__ = 'payment_provider_settings'
    id = Column(Integer, primary_key=True)
    provider_key = Column(String(32), unique=True, nullable=False, index=True)
    display_name = Column(String(64), nullable=False)
    is_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    destination = Column(String(160), nullable=True)
    min_amount = Column(Numeric(12, 2), nullable=False, default=Decimal("0.10"), server_default="0.10")
    max_amount = Column(Numeric(12, 2), nullable=False, default=Decimal("10000.00"), server_default="10000.00")
    expiry_minutes = Column(Integer, nullable=False, default=30, server_default="30")
    required_confirmations = Column(Integer, nullable=False, default=3, server_default="3")
    instructions = Column(Text, nullable=True)
    api_key_encrypted = Column(Text, nullable=True)
    api_secret_encrypted = Column(Text, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint('min_amount >= 0', name='ck_pay_provider_min_pos'),
        CheckConstraint('max_amount >= min_amount', name='ck_pay_provider_max_ge_min'),
        CheckConstraint('expiry_minutes >= 5', name='ck_pay_provider_expiry_min'),
        CheckConstraint('required_confirmations >= 0', name='ck_pay_provider_conf_pos'),
    )


class PaymentIntent(Database.BASE):
    """Durable payment invoice supporting Direct Order Checkout and Wallet Top-Up with TxID idempotency."""
    __tablename__ = 'payment_intents'
    id = Column(Integer, primary_key=True)
    public_id = Column(String(32), unique=True, nullable=False, index=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='CASCADE'), nullable=False, index=True)
    provider_key = Column(String(32), nullable=False, index=True)
    purpose = Column(String(20), nullable=False, default='direct_order')  # direct_order | wallet_topup
    status = Column(String(24), nullable=False, default='awaiting_tx', index=True)

    expected_amount = Column(Numeric(12, 4), nullable=False)
    received_amount = Column(Numeric(12, 4), nullable=True)
    currency = Column(String(16), nullable=False, default='USDT')
    destination = Column(String(160), nullable=False)
    tx_reference = Column(String(160), nullable=True)

    item_id = Column(Integer, ForeignKey('goods.id', ondelete='SET NULL'), nullable=True)
    item_name_snapshot = Column(String(100), nullable=True)
    quantity = Column(Integer, nullable=False, default=1)
    promo_code = Column(String(50), nullable=True)
    fulfilled_order_id = Column(Integer, ForeignKey('orders.id', ondelete='SET NULL'), nullable=True)
    topup_bonus_credited = Column(Boolean, nullable=False, default=False, server_default=text("false"))

    error_message = Column(String(255), nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=False)
    verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint('provider_key', 'tx_reference', name='uq_payment_intent_provider_tx'),
        CheckConstraint("purpose IN ('direct_order', 'wallet_topup')", name='ck_payment_intent_purpose'),
        CheckConstraint(
            "status IN ('awaiting_tx', 'verifying', 'paid', 'fulfilled', 'credited_wallet', 'expired', 'cancelled', 'failed')",
            name='ck_payment_intent_status',
        ),
        CheckConstraint('expected_amount > 0', name='ck_payment_intent_expected_pos'),
    )


class SmmProvider(Database.BASE):
    """Phase 8A: External SMM Panel provider configuration (Perfect Panel v2 API standard)."""
    __tablename__ = 'smm_providers'
    id = Column(Integer, primary_key=True)
    name = Column(String(100), unique=True, nullable=False)
    api_url = Column(String(500), nullable=False)
    api_key = Column(Text, nullable=False)
    is_enabled = Column(Boolean, nullable=False, default=True)
    last_balance = Column(String(64), nullable=True)
    last_checked_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class SmmProductMapping(Database.BASE):
    """Phase 8A: Maps a shop Goods item to an external SMM provider + service ID."""
    __tablename__ = 'smm_product_mappings'
    id = Column(Integer, primary_key=True)
    item_id = Column(Integer, ForeignKey('goods.id', ondelete='CASCADE'), unique=True, nullable=False, index=True)
    provider_id = Column(Integer, ForeignKey('smm_providers.id', ondelete='CASCADE'), nullable=False, index=True)
    service_id = Column(String(64), nullable=False)
    min_quantity = Column(Integer, nullable=False, default=10)
    max_quantity = Column(Integer, nullable=False, default=100000)
    rate_per_1000 = Column(Numeric(12, 4), nullable=True)
    is_enabled = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint('min_quantity >= 1', name='ck_smm_mapping_min_qty'),
        CheckConstraint('max_quantity >= min_quantity', name='ck_smm_mapping_max_qty'),
    )


class SmmOrder(Database.BASE):
    """Phase 8B/8C: Durable SMM order with provider tracking and idempotent auto-refund protection."""
    __tablename__ = 'smm_orders'
    id = Column(Integer, primary_key=True)
    public_id = Column(String(32), unique=True, nullable=False, index=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete='CASCADE'), nullable=False, index=True)
    item_id = Column(Integer, ForeignKey('goods.id', ondelete='SET NULL'), nullable=True)
    item_name_snapshot = Column(String(255), nullable=False)
    provider_id = Column(Integer, ForeignKey('smm_providers.id', ondelete='SET NULL'), nullable=True, index=True)
    service_id = Column(String(64), nullable=False)
    target_link = Column(String(1000), nullable=False)
    quantity = Column(Integer, nullable=False)
    total_cost = Column(Numeric(12, 2), nullable=False)
    provider_order_id = Column(String(128), nullable=True, index=True)
    status = Column(String(32), nullable=False, default='pending_submit', index=True)
    remains = Column(Integer, nullable=True)
    start_count = Column(Integer, nullable=True)
    refunded_amount = Column(Numeric(12, 2), nullable=False, default=0)
    refund_applied = Column(Boolean, nullable=False, default=False)
    error_message = Column(String(500), nullable=True)
    notified_terminal = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending_submit', 'submitted', 'in_progress', 'processing', 'completed', 'partial', 'canceled', 'failed')",
            name='ck_smm_order_status',
        ),
        CheckConstraint('quantity >= 1', name='ck_smm_order_qty_pos'),
        CheckConstraint('total_cost > 0', name='ck_smm_order_cost_pos'),
        CheckConstraint('refunded_amount >= 0', name='ck_smm_order_refund_nonneg'),
    )




class GrowthSettings(Database.BASE):
    """Singleton configuration (id=1) for Cashback Club VIP Tiers, Subscription Renewals & Live Sales Feed Channel."""
    __tablename__ = 'growth_settings'
    id = Column(Integer, primary_key=True)

    # 1. FrogKing Cashback Club (margin-safe defaults, 100% editable in Web Admin)
    loyalty_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    tier_member_percent = Column(Numeric(5, 2), nullable=False, default=0.50, server_default="0.50")
    tier_pro_threshold = Column(Numeric(10, 2), nullable=False, default=50.00, server_default="50.00")
    tier_pro_percent = Column(Numeric(5, 2), nullable=False, default=1.50, server_default="1.50")
    tier_elite_threshold = Column(Numeric(10, 2), nullable=False, default=150.00, server_default="150.00")
    tier_elite_percent = Column(Numeric(5, 2), nullable=False, default=2.50, server_default="2.50")
    tier_king_threshold = Column(Numeric(10, 2), nullable=False, default=400.00, server_default="400.00")
    tier_king_percent = Column(Numeric(5, 2), nullable=False, default=4.00, server_default="4.00")
    tier_king_bonus = Column(Numeric(10, 2), nullable=False, default=2.00, server_default="2.00")

    # 2. Subscription Renewal Reminders
    renewal_reminders_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    renewal_days_before = Column(Integer, nullable=False, default=3, server_default="3")

    # 3. Live Sales Feed Channel & Mandatory Channel Subscription
    sales_feed_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    sales_feed_channel = Column(String(128), nullable=True)
    sales_feed_channel_url = Column(String(255), nullable=True)
    mandatory_channel_sub = Column(Boolean, nullable=False, default=False, server_default=text("false"))

    # 4. Independent Wallet Top-Up Cashback Bonus (100% separate from VIP Ranks)
    topup_bonus_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    topup_bonus_percent = Column(Numeric(5, 2), nullable=False, default=5.00, server_default="5.00")
    topup_bonus_min_amount = Column(Numeric(10, 2), nullable=False, default=10.00, server_default="10.00")
    topup_bonus_message = Column(String(300), nullable=True)

    # 5. Instant Owner Telegram DM Alerts (100% toggleable in Dashboard)
    notify_owner_orders = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    notify_owner_topups = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    notify_owner_low_stock = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    owner_low_stock_threshold = Column(Integer, nullable=False, default=3, server_default="3")

    # 6. Checkout Guidance (Binance BEP20 external withdrawal minimum displayed in checkout & BEP20 invoices)
    binance_bep20_min_withdraw = Column(Numeric(10, 2), nullable=False, default=5.00, server_default="5.00")

    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class SupportTicket(Database.BASE):
    """Hybrid In-Bot Support Ticket linked optionally to an order and answered from the Admin Support Inbox."""
    __tablename__ = 'support_tickets'
    id = Column(Integer, primary_key=True)
    ticket_code = Column(String(32), unique=True, nullable=False, index=True)
    user_id = Column(BigInteger, ForeignKey('users.telegram_id', ondelete="CASCADE"), nullable=False, index=True)
    order_public_id = Column(String(64), nullable=True, index=True)
    subject = Column(String(255), nullable=False, default="Support Request")
    status = Column(String(20), nullable=False, default="open", server_default="open", index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    last_message_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)

    __table_args__ = (
        CheckConstraint("status IN ('open', 'answered', 'closed')", name='ck_support_ticket_status'),
    )


class SupportMessage(Database.BASE):
    """Individual message inside a SupportTicket conversation thread."""
    __tablename__ = 'support_messages'
    id = Column(Integer, primary_key=True)
    ticket_id = Column(Integer, ForeignKey('support_tickets.id', ondelete="CASCADE"), nullable=False, index=True)
    sender_role = Column(String(20), nullable=False)  # customer | admin
    sender_telegram_id = Column(BigInteger, nullable=True)
    body = Column(Text, nullable=False)
    attachment_path = Column(String(255), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (
        CheckConstraint("sender_role IN ('customer', 'admin')", name='ck_support_message_role'),
    )


class DigitalSupplier(Database.BASE):
    """External digital goods wholesale supplier connected via REST API (e.g., Warzone Shop v1, Generic REST)."""
    __tablename__ = 'digital_suppliers'
    id = Column(Integer, primary_key=True)
    name = Column(String(120), unique=True, nullable=False)
    adapter_type = Column(String(40), nullable=False, default="warzone_v1", server_default="warzone_v1")
    base_url = Column(String(512), nullable=False)
    api_key_encrypted = Column(Text, nullable=False)
    auth_header = Column(String(64), nullable=False, default="X-API-Key", server_default="X-API-Key")
    is_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    default_markup_percent = Column(Numeric(6, 2), nullable=False, default=25.00, server_default="25.00")
    default_fixed_markup = Column(Numeric(10, 2), nullable=False, default=0.00, server_default="0.00")
    price_markup_tiers = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    auto_sync_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    last_balance = Column(Numeric(12, 4), nullable=True)
    last_balance_currency = Column(String(16), nullable=False, default="USD", server_default="USD")
    last_sync_at = Column(DateTime(timezone=True), nullable=True)
    last_error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class DigitalSupplierProduct(Database.BASE):
    """Maps a local store product (Goods) to an external DigitalSupplier service_id for instant dropshipping."""
    __tablename__ = 'digital_supplier_products'
    id = Column(Integer, primary_key=True)
    goods_id = Column(Integer, ForeignKey('goods.id', ondelete="CASCADE"), unique=True, nullable=False, index=True)
    supplier_id = Column(Integer, ForeignKey('digital_suppliers.id', ondelete="CASCADE"), nullable=False, index=True)
    remote_service_id = Column(String(128), nullable=False, index=True)
    remote_name = Column(String(255), nullable=True)
    remote_product_type = Column(String(32), nullable=False, default="account", server_default="account")
    remote_requirements = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    remote_unit_price = Column(Numeric(12, 4), nullable=True)
    remote_price_tiers = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    remote_stock = Column(Integer, nullable=False, default=0, server_default="0")
    remote_orderable = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    markup_mode = Column(String(20), nullable=False, default="percent", server_default="percent")  # percent | fixed | manual
    markup_value = Column(Numeric(10, 2), nullable=False, default=25.00, server_default="25.00")
    auto_price_sync = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    is_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    last_synced_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("markup_mode IN ('percent', 'fixed', 'manual')", name='ck_dsp_markup_mode'),
    )


class DigitalSupplierOrder(Database.BASE):
    """Execution ledger & net-profit audit log for every dropshipped digital supplier order."""
    __tablename__ = 'digital_supplier_orders'
    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey('orders.id', ondelete="SET NULL"), nullable=True, index=True)
    supplier_id = Column(Integer, ForeignKey('digital_suppliers.id', ondelete="SET NULL"), nullable=True, index=True)
    mapping_id = Column(Integer, ForeignKey('digital_supplier_products.id', ondelete="SET NULL"), nullable=True)
    goods_id = Column(Integer, nullable=True, index=True)
    user_id = Column(BigInteger, nullable=False, index=True)
    remote_service_id = Column(String(128), nullable=False)
    remote_order_id = Column(String(128), nullable=True, index=True)
    quantity = Column(Integer, nullable=False, default=1)
    retail_total = Column(Numeric(12, 2), nullable=False, default=0)
    supplier_cost = Column(Numeric(12, 4), nullable=False, default=0)
    net_profit = Column(Numeric(12, 4), nullable=False, default=0)
    status = Column(String(20), nullable=False, default="completed", server_default="completed", index=True)
    error_message = Column(Text, nullable=True)
    notified_waiting = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)

    __table_args__ = (
        CheckConstraint("status IN ('processing', 'completed', 'failed', 'refunded')", name='ck_dso_status'),
    )


class DiscountCampaign(Database.BASE):
    """Store-wide, category-scoped, or product-scoped percentage Flash Sale / Discount Campaign."""
    __tablename__ = 'discount_campaigns'
    id = Column(Integer, primary_key=True)
    name = Column(String(140), nullable=False)
    discount_percent = Column(Numeric(5, 2), nullable=False)
    scope_type = Column(String(24), nullable=False, default="all", server_default="all")  # all | categories | products
    category_ids = Column(JSON, nullable=True)  # list[int] when scope_type == 'categories'
    product_ids = Column(JSON, nullable=True)   # list[int] when scope_type == 'products'
    min_price = Column(Numeric(12, 2), nullable=True)
    max_price = Column(Numeric(12, 2), nullable=True)
    target_channel = Column(String(16), nullable=False, default="all", server_default="all")  # all | telegram | avoking
    allow_promo_stacking = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    is_active = Column(Boolean, nullable=False, default=True, server_default=text("true"), index=True)
    starts_at = Column(DateTime(timezone=True), nullable=True)
    ends_at = Column(DateTime(timezone=True), nullable=True, index=True)
    announced_channel_at = Column(DateTime(timezone=True), nullable=True)
    announced_broadcast_id = Column(Integer, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("scope_type IN ('all', 'categories', 'products')", name='ck_dc_scope_type'),
        CheckConstraint("discount_percent > 0 AND discount_percent <= 95", name='ck_dc_discount_pct'),
        CheckConstraint("target_channel IN ('all', 'telegram', 'avoking')", name='ck_dc_target_channel'),
    )


# =============================================================================
# AvoKing Standalone Web Storefront (Jordan JOD / Domain-Isolated Commerce)
# =============================================================================


class WebStoreSettings(Database.BASE):
    """Singleton (id=1) configuration for the standalone AvoKing Jordan Web Store."""

    __tablename__ = 'web_store_settings'

    id = Column(Integer, primary_key=True, default=1)
    store_name = Column(String(80), nullable=False, default="AvoKing", server_default="AvoKing")
    tagline = Column(String(160), nullable=False, default="الأردن · تسليم رقمي فوري", server_default="الأردن · تسليم رقمي فوري")
    domain = Column(String(120), nullable=False, default="avoking.shop", server_default="avoking.shop")
    is_live = Column(Boolean, nullable=False, default=True, server_default=text("true"))

    whatsapp_number = Column(String(32), nullable=False, default="962781665534", server_default="962781665534")
    currency_code = Column(String(12), nullable=False, default="JOD", server_default="JOD")
    currency_symbol = Column(String(16), nullable=False, default="د.أ", server_default="د.أ")
    exchange_rate = Column(Numeric(10, 4), nullable=False, default=Decimal("0.7200"), server_default="0.7200")
    pricing_base = Column(String(20), nullable=False, default="telegram_price", server_default="telegram_price")  # cost | telegram_price
    default_markup_percent = Column(Numeric(6, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    default_fixed_markup_jod = Column(Numeric(10, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    rounding_step = Column(Numeric(6, 2), nullable=False, default=Decimal("0.05"), server_default="0.05")

    default_theme = Column(String(16), nullable=False, default="avo", server_default="avo")  # avo | apple
    default_product_layout = Column(String(16), nullable=False, default="grid", server_default="grid")  # grid | list
    icon_motion_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    hero_badge_text = Column(String(120), nullable=False, default="🔥 عروض الأردن · تسليم فوري", server_default="🔥 عروض الأردن · تسليم فوري")
    hero_title = Column(String(200), nullable=False, default="اشتراكات الذكاء الاصطناعي بأفضل سعر بالأردن", server_default="اشتراكات الذكاء الاصطناعي بأفضل سعر بالأردن")
    hero_subtitle = Column(String(255), nullable=False, default="كليك CliQ · زين كاش · أورانج موني", server_default="كليك CliQ · زين كاش · أورانج موني")
    payment_methods = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    show_out_of_stock = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    default_show_products = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    pending_order_expire_minutes = Column(Integer, nullable=False, default=60, server_default="60")

    # On-site Abandoned Checkout Recovery & Retargeting (Zero-cost follow-up)
    recovery_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    recovery_delay_minutes = Column(Integer, nullable=False, default=3, server_default="3")
    recovery_offer_mode = Column(String(20), nullable=False, default="direct_price", server_default="direct_price")  # direct_price | promo_code
    recovery_discount_type = Column(String(16), nullable=False, default="percent", server_default="percent")  # percent | fixed
    recovery_discount_value = Column(Numeric(10, 2), nullable=False, default=Decimal("10.00"), server_default="10.00")
    recovery_cooldown_hours = Column(Integer, nullable=False, default=12, server_default="12")
    recovery_expiry_minutes = Column(Integer, nullable=False, default=30, server_default="30")

    # Phase 3 Growth: Verified Reviews, Trust Strip, Cashback Club, Referrals & Auto-Renewal Push
    reviews_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    trust_ticker_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    trust_ticker_texts = Column(Text, nullable=True)
    live_purchase_popups_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    cashback_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    cashback_percent = Column(Numeric(5, 2), nullable=False, default=Decimal("5.00"), server_default="5.00")
    referral_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    referral_referrer_reward_jod = Column(Numeric(10, 2), nullable=False, default=Decimal("0.50"), server_default="0.50")
    referral_friend_discount_percent = Column(Numeric(5, 2), nullable=False, default=Decimal("5.00"), server_default="5.00")
    referral_min_friend_spend_jod = Column(Numeric(10, 2), nullable=False, default=Decimal("5.00"), server_default="5.00")
    renewal_reminders_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    renewal_remind_days_before = Column(Integer, nullable=False, default=3, server_default="3")

    # Post-Purchase Smart Follow-Up Engine (Thank-You + Optional Personal Coupon or Instant Wallet Credit!)
    post_followup_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    post_followup_delay_hours = Column(Integer, nullable=False, default=24, server_default=text("24"))
    post_followup_mode = Column(String(24), nullable=False, default="none", server_default="none")  # none | coupon | wallet_credit
    post_followup_reward_type = Column(String(16), nullable=False, default="percent", server_default="percent")  # percent | fixed
    post_followup_reward_value = Column(Numeric(10, 2), nullable=False, default=Decimal("10.00"), server_default="10.00")
    post_followup_coupon_days = Column(Integer, nullable=False, default=7, server_default=text("7"))
    post_followup_message = Column(Text, nullable=True)

    # Apple Liquid Glass Viral Spin & Win («لف واربح») Engine
    spin_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    spin_title = Column(String(140), nullable=True)
    spin_subtitle = Column(String(240), nullable=True)
    spin_show_floating_btn = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    spin_require_phone = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    spin_cooldown_hours = Column(Integer, nullable=False, default=24, server_default=text("24"))
    spin_max_bonus_spins_per_day = Column(Integer, nullable=False, default=3, server_default=text("3"))
    spin_prizes = Column(JSON, nullable=True)

    # CliQ / Orange Money / ZainCash Instant Auto-Verify Webhook Engine
    cliq_instant_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    cliq_webhook_secret = Column(String(64), nullable=True)
    cliq_auto_fulfill = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    cliq_unique_fils_enabled = Column(Boolean, nullable=False, default=True, server_default=text("true"))

    # Marketing Pixels, PWA Web Push keys & Live AI Concierge (Gemini / OpenAI)
    meta_pixel_id = Column(String(64), nullable=True)
    tiktok_pixel_id = Column(String(64), nullable=True)
    snap_pixel_id = Column(String(64), nullable=True)
    vapid_public_key = Column(Text, nullable=True)
    vapid_private_key = Column(Text, nullable=True)
    ai_provider = Column(String(20), nullable=False, default="builtin", server_default="builtin")  # builtin | gemini | openai
    ai_model = Column(String(64), nullable=True)
    ai_api_key_encrypted = Column(Text, nullable=True)
    ai_system_prompt = Column(Text, nullable=True)

    # Launch / Promotional Popup Banner (100% Controllable ON/OFF Ad Modal on App Open!)
    promo_popup_enabled = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    promo_popup_badge = Column(String(80), nullable=True)
    promo_popup_title = Column(String(180), nullable=True)
    promo_popup_body = Column(Text, nullable=True)
    promo_popup_image_url = Column(String(500), nullable=True)
    promo_popup_cta_text = Column(String(80), nullable=True)
    promo_popup_cta_url = Column(String(300), nullable=True)
    promo_popup_frequency = Column(String(24), nullable=False, default="once_day", server_default="once_day")
    promo_popup_version = Column(Integer, nullable=False, default=1, server_default=text("1"))
    invite_auto_complete_minutes = Column(Integer, nullable=False, default=60, server_default=text("60"))

    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("pricing_base IN ('cost', 'telegram_price')", name='ck_wss_pricing_base'),
        CheckConstraint("default_theme IN ('avo', 'apple')", name='ck_wss_theme'),
        CheckConstraint("default_product_layout IN ('grid', 'list')", name='ck_wss_layout'),
        CheckConstraint("recovery_offer_mode IN ('direct_price', 'promo_code')", name='ck_wss_recovery_mode'),
        CheckConstraint("recovery_discount_type IN ('percent', 'fixed')", name='ck_wss_recovery_disc_type'),
    )


class WebCategoryConfig(Database.BASE):
    """Per-category display & visibility overrides for the AvoKing Web Store."""

    __tablename__ = 'web_category_configs'

    id = Column(Integer, primary_key=True)
    category_id = Column(Integer, ForeignKey('categories.id', ondelete="CASCADE"), unique=True, nullable=False, index=True)
    is_visible = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    custom_name = Column(String(120), nullable=True)
    brand_icon_key = Column(String(40), nullable=True)
    custom_icon_url = Column(String(500), nullable=True)
    sort_order = Column(Integer, nullable=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class WebProductConfig(Database.BASE):
    """Per-product visibility, copy, and independent JOD pricing overrides for AvoKing."""

    __tablename__ = 'web_product_configs'

    id = Column(Integer, primary_key=True)
    goods_id = Column(Integer, ForeignKey('goods.id', ondelete="CASCADE"), unique=True, nullable=False, index=True)
    is_visible = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    custom_title = Column(String(140), nullable=True)
    custom_subtitle = Column(String(200), nullable=True)
    custom_warranty = Column(String(120), nullable=True)
    custom_description = Column(Text, nullable=True)
    requires_customer_email = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    customer_input_mode = Column(String(24), nullable=False, default="auto", server_default="auto")  # auto | none | email | email_password | custom
    customer_input_label = Column(String(160), nullable=True)
    activation_steps = Column(Text, nullable=True)
    brand_icon_key = Column(String(40), nullable=True)
    pricing_mode = Column(String(20), nullable=False, default="auto", server_default="auto")  # auto | markup_pct | fixed_jod
    custom_markup_percent = Column(Numeric(6, 2), nullable=True)
    manual_price_jod = Column(Numeric(12, 2), nullable=True)
    is_featured = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("pricing_mode IN ('auto', 'markup_pct', 'fixed_jod')", name='ck_wpc_pricing_mode'),
    )


class WebTrafficCampaign(Database.BASE):
    """Named tracking links (?ref=<code>) for Jordan Instagram/TikTok/Facebook/WhatsApp ads."""

    __tablename__ = 'web_traffic_campaigns'

    id = Column(Integer, primary_key=True)
    code = Column(String(48), unique=True, nullable=False, index=True)
    name = Column(String(120), nullable=False)
    channel = Column(String(40), nullable=False, default="instagram", server_default="instagram")
    notes = Column(String(255), nullable=True)
    total_clicks = Column(Integer, nullable=False, default=0, server_default="0")
    is_active = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())


class WebVisitor(Database.BASE):
    """First-party visitor profile tying sessions, campaign attribution, checkouts, orders & push."""

    __tablename__ = 'web_visitors'

    id = Column(Integer, primary_key=True)
    visitor_uid = Column(String(64), unique=True, nullable=False, index=True)
    member_code = Column(String(24), unique=True, nullable=True, index=True)
    acquisition_source = Column(String(64), nullable=True, index=True)
    utm_source = Column(String(64), nullable=True)
    utm_medium = Column(String(64), nullable=True)
    utm_campaign = Column(String(64), nullable=True)
    referrer = Column(String(255), nullable=True)
    phone = Column(String(32), nullable=True, index=True)
    customer_name = Column(String(120), nullable=True)
    device_type = Column(String(24), nullable=False, default="mobile", server_default="mobile")
    page_views = Column(Integer, nullable=False, default=1, server_default="1")
    product_views = Column(Integer, nullable=False, default=0, server_default="0")
    checkout_opens = Column(Integer, nullable=False, default=0, server_default="0")
    total_orders = Column(Integer, nullable=False, default=0, server_default="0")
    total_spent_jod = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    cashback_balance_jod = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    referred_by_visitor_id = Column(Integer, ForeignKey('web_visitors.id', ondelete="SET NULL"), nullable=True, index=True)
    referral_rewarded = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    bonus_spins = Column(Integer, nullable=False, default=0, server_default=text("0"))
    spin_referral_rewarded = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    push_subscription = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    last_recovery_shown_at = Column(DateTime(timezone=True), nullable=True)
    first_seen_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)
    last_seen_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)


class WebAbandonedIntent(Database.BASE):
    """Tracks opened checkout sheets on AvoKing that did not convert yet, powering on-site/push recovery."""

    __tablename__ = 'web_abandoned_intents'

    id = Column(Integer, primary_key=True)
    visitor_id = Column(Integer, ForeignKey('web_visitors.id', ondelete="CASCADE"), nullable=False, index=True)
    goods_id = Column(Integer, ForeignKey('goods.id', ondelete="CASCADE"), nullable=False, index=True)
    quantity = Column(Integer, nullable=False, default=1, server_default="1")
    unit_price_jod = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    status = Column(String(20), nullable=False, default="open", server_default="open", index=True)  # open | offered | converted | expired
    offer_price_jod = Column(Numeric(12, 2), nullable=True)
    offer_promo_code = Column(String(50), nullable=True)
    offer_expires_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("status IN ('open', 'offered', 'converted', 'expired')", name='ck_wai_status'),
    )


class WebOrder(Database.BASE):
    """Order ledger for AvoKing Jordan Web Store (WhatsApp / CliQ / ZainCash / Orange Money)."""

    __tablename__ = 'web_orders'

    id = Column(Integer, primary_key=True)
    public_id = Column(String(32), unique=True, nullable=False, index=True)
    visitor_id = Column(Integer, ForeignKey('web_visitors.id', ondelete="SET NULL"), nullable=True, index=True)
    goods_id = Column(Integer, ForeignKey('goods.id', ondelete="SET NULL"), nullable=True, index=True)
    product_name_snapshot = Column(String(160), nullable=False)
    quantity = Column(Integer, nullable=False, default=1, server_default="1")
    original_unit_price_jod = Column(Numeric(12, 2), nullable=False)
    unit_price_jod = Column(Numeric(12, 2), nullable=False)
    subtotal_jod = Column(Numeric(12, 2), nullable=False)
    sale_campaign_id = Column(Integer, nullable=True, index=True)
    sale_discount_jod = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    promo_code = Column(String(50), nullable=True, index=True)
    promo_discount_jod = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    recovery_discount_jod = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    cashback_used_jod = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    cashback_earned_jod = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    referral_discount_jod = Column(Numeric(12, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    total_jod = Column(Numeric(12, 2), nullable=False)
    expected_pay_jod = Column(Numeric(12, 2), nullable=True, index=True)
    payment_reference = Column(String(120), nullable=True, index=True)
    cost_usd_snapshot = Column(Numeric(12, 4), nullable=True)
    payment_method = Column(String(40), nullable=False, default="cliq", server_default="cliq")
    customer_phone = Column(String(32), nullable=True, index=True)
    customer_name = Column(String(120), nullable=True)
    customer_email = Column(String(200), nullable=True)
    customer_note = Column(String(300), nullable=True)
    acquisition_source = Column(String(64), nullable=True, index=True)
    status = Column(String(24), nullable=False, default="pending_whatsapp", server_default="pending_whatsapp", index=True)
    fulfillment_status = Column(String(24), nullable=False, default="unfulfilled", server_default="unfulfilled")  # unfulfilled | processing | delivered | failed
    supplier_id = Column(Integer, ForeignKey('digital_suppliers.id', ondelete="SET NULL"), nullable=True)
    supplier_remote_order_id = Column(String(128), nullable=True)
    delivered_credentials = Column(Text, nullable=True)
    invite_sent_at = Column(DateTime(timezone=True), nullable=True, index=True)
    admin_notes = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())
    completed_at = Column(DateTime(timezone=True), nullable=True)
    subscription_days = Column(Integer, nullable=True)
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    renewal_notified_at = Column(DateTime(timezone=True), nullable=True)
    post_purchase_followup_sent_at = Column(DateTime(timezone=True), nullable=True, index=True)

    __table_args__ = (
        CheckConstraint("status IN ('pending_whatsapp', 'paid', 'completed', 'cancelled')", name='ck_wo_status'),
        CheckConstraint("quantity >= 1", name='ck_wo_qty_pos'),
    )


class WebRestockAlert(Database.BASE):
    """Restock waitlist requests submitted by AvoKing visitors for out-of-stock products."""

    __tablename__ = 'web_restock_alerts'

    id = Column(Integer, primary_key=True)
    goods_id = Column(Integer, ForeignKey('goods.id', ondelete="CASCADE"), nullable=False, index=True)
    visitor_id = Column(Integer, ForeignKey('web_visitors.id', ondelete="SET NULL"), nullable=True, index=True)
    phone = Column(String(32), nullable=True, index=True)
    notified = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)


class WebChatSession(Database.BASE):
    """Persistent AvoKing Live AI + Human Takeover conversation thread per web visitor."""

    __tablename__ = 'web_chat_sessions'

    id = Column(Integer, primary_key=True)
    visitor_id = Column(Integer, ForeignKey('web_visitors.id', ondelete="CASCADE"), unique=True, nullable=False, index=True)
    customer_label = Column(String(120), nullable=True)
    mode = Column(String(16), nullable=False, default="ai", server_default="ai", index=True)  # ai | human
    needs_attention = Column(Boolean, nullable=False, default=False, server_default=text("false"), index=True)
    is_closed = Column(Boolean, nullable=False, default=False, server_default=text("false"), index=True)
    closed_at = Column(DateTime(timezone=True), nullable=True)
    unread_admin_count = Column(Integer, nullable=False, default=0, server_default="0")
    unread_customer_count = Column(Integer, nullable=False, default=0, server_default="0")
    customer_cleared_before_id = Column(Integer, nullable=False, default=0, server_default="0")
    last_message_preview = Column(String(240), nullable=True)
    ai_summary = Column(Text, nullable=True)
    last_sender = Column(String(16), nullable=True)  # customer | ai | admin
    last_message_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        CheckConstraint("mode IN ('ai', 'human')", name='ck_wcs_mode'),
    )


class WebChatMessage(Database.BASE):
    """Individual text, image, file, or admin voice message inside an AvoKing Live Inbox thread."""

    __tablename__ = 'web_chat_messages'

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey('web_chat_sessions.id', ondelete="CASCADE"), nullable=False, index=True)
    sender_role = Column(String(16), nullable=False, index=True)  # customer | ai | admin
    body = Column(Text, nullable=True)
    media_type = Column(String(16), nullable=True)  # image | audio | file
    media_filename = Column(String(160), nullable=True)
    media_mime = Column(String(80), nullable=True)
    media_original_name = Column(String(180), nullable=True)
    media_duration_sec = Column(Integer, nullable=True)
    products_json = Column(JSON().with_variant(JSONB, 'postgresql'), nullable=True)
    handoff_whatsapp = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)

    __table_args__ = (
        CheckConstraint("sender_role IN ('customer', 'ai', 'admin')", name='ck_wcm_sender_role'),
    )


class WebReview(Database.BASE):
    """Verified buyer ratings & reviews for AvoKing Jordan Social Proof & Trust Strip."""

    __tablename__ = 'web_reviews'

    id = Column(Integer, primary_key=True)
    order_id = Column(Integer, ForeignKey('web_orders.id', ondelete="SET NULL"), nullable=True, index=True)
    visitor_id = Column(Integer, ForeignKey('web_visitors.id', ondelete="SET NULL"), nullable=True, index=True)
    goods_id = Column(Integer, ForeignKey('goods.id', ondelete="SET NULL"), nullable=True, index=True)
    customer_name = Column(String(80), nullable=False)
    customer_city = Column(String(48), nullable=True)
    product_name = Column(String(160), nullable=False)
    rating = Column(Integer, nullable=False, default=5, server_default="5")
    comment = Column(String(500), nullable=True)
    is_verified_buyer = Column(Boolean, nullable=False, default=True, server_default=text("true"))
    is_approved = Column(Boolean, nullable=False, default=False, server_default=text("false"), index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)

    __table_args__ = (
        CheckConstraint("rating >= 1 AND rating <= 5", name='ck_wr_rating'),
    )


class WebIncomingPayment(Database.BASE):
    """Incoming Jordan CliQ / Orange Money / ZainCash SMS or Email payment webhook log."""

    __tablename__ = 'web_incoming_payments'

    id = Column(Integer, primary_key=True)
    source_provider = Column(String(32), nullable=False, default="sms", server_default="sms")
    sender = Column(String(120), nullable=True)
    raw_text = Column(Text, nullable=False)
    parsed_amount_jod = Column(Numeric(12, 2), nullable=True, index=True)
    parsed_reference = Column(String(120), nullable=True, index=True)
    parsed_sender_name = Column(String(120), nullable=True)
    matched_order_id = Column(Integer, ForeignKey('web_orders.id', ondelete="SET NULL"), nullable=True, index=True)
    status = Column(String(24), nullable=False, default="unmatched", server_default="unmatched", index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)

    __table_args__ = (
        CheckConstraint("status IN ('matched', 'unmatched', 'duplicate', 'ignored')", name='ck_wip_status'),
    )


class WebNotification(Database.BASE):
    """Durable in-app Offers & Alerts notifications displayed inside AvoKing's Offers tab (reaches ALL visitors, even without Push!)."""

    __tablename__ = 'web_notifications'

    id = Column(Integer, primary_key=True)
    title = Column(String(160), nullable=False)
    body = Column(Text, nullable=False)
    badge_text = Column(String(64), nullable=True)
    click_url = Column(String(300), nullable=True)
    style = Column(String(24), nullable=False, default="promo", server_default="promo")  # promo | flash_sale | restock | followup | info
    target_scope = Column(String(24), nullable=False, default="all", server_default="all", index=True)  # all | visitors
    target_segment = Column(String(32), nullable=True)
    target_visitor_ids = Column(JSON, nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default=text("true"), index=True)
    expires_at = Column(DateTime(timezone=True), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)


class WebSpinHistory(Database.BASE):
    """Tamper-proof server-side spin log for AvoKing Apple Liquid Glass Spin & Win («لف واربح»)."""

    __tablename__ = 'web_spin_history'

    id = Column(Integer, primary_key=True)
    visitor_id = Column(Integer, ForeignKey('web_visitors.id', ondelete="CASCADE"), nullable=False, index=True)
    prize_id = Column(String(32), nullable=False)
    prize_label = Column(String(120), nullable=False)
    prize_type = Column(String(24), nullable=False, default="none", server_default="none")  # coupon_pct | coupon_fixed | wallet_jod | none
    prize_value = Column(Numeric(10, 2), nullable=False, default=Decimal("0.00"), server_default="0.00")
    coupon_code = Column(String(50), nullable=True, index=True)
    used_bonus_spin = Column(Boolean, nullable=False, default=False, server_default=text("false"))
    ip_hash = Column(String(64), nullable=True, index=True)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), index=True)


async def register_models():
    async with Database().engine.begin() as conn:
        await conn.run_sync(Database.BASE.metadata.create_all)
    await Role.insert_roles()
