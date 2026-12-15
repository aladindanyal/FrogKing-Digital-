from .main import router as main_router
from .balance_and_payment import router as balance_and_payment_router
from .direct_payment import router as direct_payment_router
from .smm_checkout import router as smm_checkout_router
from .manual_intake import router as manual_intake_router
from .shop_and_goods import router as shop_and_goods_router
from .referral_system import router as referral_system_router
from .cart import router as cart_router
from .orders import router as orders_router
from .order_reply import router as order_reply_router
from .support import router as support_router

from aiogram import Router

router = Router()
router.include_router(order_reply_router)
router.include_router(support_router)
router.include_router(direct_payment_router)
router.include_router(smm_checkout_router)
router.include_router(main_router)
router.include_router(balance_and_payment_router)
router.include_router(manual_intake_router)
router.include_router(shop_and_goods_router)
router.include_router(referral_system_router)
router.include_router(cart_router)
router.include_router(orders_router)
