# 🗺️ خارطة طريق المشروع وخطة العمل حتى الإطلاق

> **الفرع الحالي (Current Branch):** `main` — 🚀 **جاهز للإطلاق التجاري (Commercial Release Ready!)**  
> **آخر Migration (Alembic Head):** `d0e1f2a3b4c5`

---

## 1. ما تم إنجازه ✅ (على `main`)

| المرحلة | الوصف | الحالة |
|---|---|---|
| **Phase 4C-1** | الكميات + تجربة المخزون (`Quantity & Stock UX`) | ✅ منجز |
| **Phase 4C-1B** | زر "أخبرني عند التوفر" (`4C-1B-A` + `4C-1B-B`) | ✅ منجز |
| **Phase 4C-2** | أساس الطلبات (`Orders Foundation`) | ✅ منجز |
| **Phase 4C-3** | معلومات العميل والتسليم اليدوي (`Customer Intake & Manual Fulfillment`) | ✅ منجز |
| **Phase 4C-4** | التقييمات الموثّقة (`Verified Reviews`) | ✅ منجز |
| **Phase 4C-5** | ألوان الأزرار + `POPULAR DEALS` + زر الدعم في `My Account` | ✅ منجز |
| **Phase 4C-6 (A–G)** | صور المنتجات والتصنيفات، تخطيط الأزرار، الترتيب، إصلاح البيانات، والأزرار الخضراء | ✅ منجز |
| **Phase 5A / 5B / 5C** | نظام اللغات + الإنجليزية والعربية + `RU / ZH / VI / TR / ES` | ✅ منجز |
| **Phase 6A / 6A-1** | نظام البث الدائم + لوحة التحكم (`Broadcast Center`) | ✅ منجز |
| **Phase 6B** | أرباح الإحالات وفترة التعليق (`Referral Earnings & Live Convergence`) | ✅ منجز |
| **Phase 6C** | إشعارات توفر المخزون لـ **المشتركين بطلب إشعار المنتج فقط** | ✅ منجز |

---

## 2. أين نقف الآن بالضبط؟ 🔄 (تم إكمال Phase 6C.1 ✅ — جاهز للانتقال إلى Phase 6D)

على الفرع الحالي `phase-6c-1-restock-controls-bulk-stock-v2` تم إكمال **جميع أجزاء Phase 6C.1**:
- **Gate 1 (`03b419e`):** أوضاع التحكم بالإشعارات (`off` / `manual` / `automatic`) عالمياً وعلى مستوى المنتج في `bot/misc/services/restock_settings_service.py`.
- **Gate 2 (`ea28323`):** إلزام المرسل بالتحقق من التفويض (`Gate 2 Dispatch Authorization`) في `bot/misc/services/restock_dispatcher.py` و`bot/database/methods/restock_subscriptions.py`.
- **Gate 3 (`07d13ca`):** محرك استيراد المخزون بالجملة (`InventoryService.import_stock_bulk`) في `bot/misc/services/inventory_service.py`.
- **Web Admin UI + All-Users Manual Announcement ✅:**
  - واجهة لوحة الويب `Restock & Bulk Stock` في `bot/web/restock_admin.py` و`bot/web/templates/admin/restock_controls.html`: التحكم بوضع المتجر/المنتج، استيراد المخزون بالجملة (نص أو ملف `.txt`)، التفويض اليدوي لمشتركي المنتج، وإنشاء مسودة إشعار عام لكل مستخدمي البوت.
  - إشعار توفر الستوك لجميع مستخدمي البوت عبر `BroadcastCampaign.restock_item_id` (بتفويض يدوي عبر Preview + Confirm)، يحتوي على **اسم المنتج المترجم + السعر + زر "🛒 عرض المنتج"** في `bot/misc/services/broadcast_service.py` و`bot/misc/services/broadcast_dispatcher.py`.
  - Migration: `f1a2b3c4d5e6_phase_6c_1_restock_announcement.py`.

### حالة المشروع الحالية: 🚀 **مكتمل وجاهز للإطلاق التجاري (Phase 9 Done ✅)**

- **Phase 6D-1 ✅:** نظام الكوبونات الشامل (خاص لمستخدم + عام ظاهر في خانة **🎟️ الكوبونات** بالرئيسية + عام مخفي للبث) + لوحة `Coupons Center` (`a7b8c9d0e1f2`).
- **Phase 6D-2 ✅:** المتابعة التلقائية بعد الشراء (تقييم + كوبون خاص تلقائي اختياري) + `Follow-up & Recovery` (`b8c9d0e1f2a3`).
- **Phase 6D-3 ✅:** استهداف اللي دخل وما اشترى (`Abandoned Checkout Recovery` مع تتبع نية الشراء + Cooldown + كوبون خاص تلقائي على نفس المنتج).
- **Phase 7A ✅:** Payment Core + الدفع المباشر للمنتج + شحن المحفظة + لوحة `Payment Center` (`c9d0e1f2a3b4`).
- **Phase 7B ✅:** التحقق الأوتوماتيكي لـ **Binance Pay UID** + **Bybit UID** (Read-Only API) + **⭐ Telegram Stars** في `Payment Center` والدفع المباشر.
- **Phase 7C ✅:** التحقق الأوتوماتيكي لـ **USDT BEP20 (BSC)** + **USDT TRC20 (TRON)** مباشرة من البلوكتشين (بدون مفاتيح مدفوعة).
- **Phase 8A / 8B / 8C ✅:** نظام **SMM** الكامل (`d0e1f2a3b4c5`): لوحة `SMM Center` لإضافة المزوّدين (Perfect Panel v2) وفحص الرصيد واستيراد الخدمات تلقائياً بضغطة زر مع نسبة الربح + مسار شراء تلقائي (الرابط ← الكمية ← الدفع ← الإرسال للمزوّد) + `SmmOrderStatusWorker` للمتابعة التلقائية والاسترجاع التلقائي (`Auto-Refund`) + تنبيه فوري للمالك + إشعار قائمة الانتظار (`Notify Waiting`).
- **Phase 9 ✅:** تأمين الإطلاق التجاري وتلميع الـ UX: إصلاح `cleanup.py` + انتهاء صلاحية الفواتير تلقائياً + تحسين عرض الأسماء الطويلة للمنتجات بفهرس مرقّم فوق الأزرار + دعم العربية/الإنجليزية في مسار SMM + تقوية `docker-compose.yml` وتحذيرات الأمان + دليل النشر `DEPLOYMENT_GUIDE.md` + إعداد `deploy/nginx.conf.example` + سكربت النسخ الاحتياطي التلقائي `scripts/backup_db.sh`.

---

## 3. الترتيب الكامل للمراحل القادمة حتى الإطلاق

```mermaid
flowchart LR
    P6C1["6C.1 واجهة الويب + Bulk Stock + إشعار الكل يدوياً"] --> P6D["6D Follow-up + Private Coupons"]
    P6D --> P7A["7A Payment Core"]
    P7A --> P7B["7B Binance Pay / ID"]
    P7B --> P7C["7C TRC20 + BEP20 USDT"]
    P7C --> P8A["8A SMM Provider Core"]
    P8A --> P8B["8B First SMM Integration"]
    P8B --> P8C["8C Reliability + Refunds"]
    P8C --> P9["9 Commercial Release Hardening"]
    P9 --> LAUNCH(["🚀 إطلاق المشروع"])
    P10["10 Multi-Bot (HOLD)"] -. مؤجل لما بعد الإطلاق .-> LAUNCH
```

### تفاصيل كل مرحلة قادمة:

#### 🔹 المرحلة الحالية: إغلاق **Phase 6C.1 — Web Admin Controls + Bulk Stock + All-Users Restock Alert**
- ربط `InventoryService` و`RestockSettingsService` في لوحة الويب (`bot/web/`).
- دعم إرسال إشعار توفر الستوك **لجميع مستخدمي البوت** بتفويض يدوي، متضمناً اسم المنتج والسعر وزر عرض المنتج المباشر.
- اختبار كامل ودمج الفرع في `main`.

#### 🔹 **Phase 6D — Follow-up + Private Coupons**
- **Private Coupons:** توسيع جدول `PromoCodes` في `bot/database/models/main.py` لدعم كوبونات خاصة لمستخدمين محددين (Targeted/User-bound) وإدارتها من لوحة التحكم.
- **Follow-up:** نظام متابعة تلقائي بعد الشراء / بعد إكمال الطلب (رسالة متابعة، تذكير بالتقييم Review، أو إرسال كوبون خاص تشجيعي بعد وقت محدد).

#### 🔹 **Phase 7A — Payment Core**
- توحيد بنية بوابات الدفع في طبقة موحّدة (Provider Registry / Payment Intent / Verification / Idempotency / Recovery) فوق جدول `Payments` و`bot/misc/services/payment.py`.

#### 🔹 **Phase 7B — Binance Pay / Binance ID**
- دعم الشحن والدفع عبر **Binance Pay / Binance ID** مع التحقق ومنع تكرار الرصيد (Idempotency).

#### 🔹 **Phase 7C — TRC20 + BEP20 USDT**
- دعم إيداع **USDT** على شبكتي **TRC20 (TRON)** و**BEP20 (BSC)** مع فحص المعاملات والتأكيدات والدقة العشرية.

#### 🔹 **Phase 8A — SMM Provider Core**
- بناء النواة العامة لمزودي خدمات الـ SMM: ربط المنتجات بخدمات المزودين، حدود الكمية، رابط الطلب، ودورة حياة طلب SMM.

#### 🔹 **Phase 8B — First Provider Integration**
- ربط أول مزود SMM فعلي (جلب الخدمات/الأسعار، إرسال الطلبات، وفحص الحالة).

#### 🔹 **Phase 8C — Reliability + Refunds**
- فحص دوري لحالة الطلبات، استرداد تلقائي (Full/Partial Refund) للرصيد عند الإلغاء أو التنفيذ الجزئي، وحماية Circuit Breaker.

#### 🔹 **Phase 9 — Commercial Release Hardening (جاهزية الإطلاق التجاري)**
- **الأمان و`.env`:** تغيير `ADMIN_PASSWORD` الافتراضي، ضبط `SECRET_KEY` و`REDIS_PASSWORD` و`POSTGRES_PASSWORD` الإنتاجية، ومراجعة الصلاحيات وRate Limits.
- **البنية التحتية:** تفعيل `REDIS_ENABLED=1`، تشغيل PostgreSQL + Redis عبر Docker، إعداد Reverse Proxy (Nginx/Caddy) مع HTTPS، وتفعيل `WEBHOOK_ENABLED=1` (اختياري أو مفضل للإنتاج).
- **المراقبة والنسخ الاحتياطي:** `/health` و`/metrics/prometheus` ونسخ احتياطي آلي لقاعدة البيانات.
- **اختبار شامل (E2E QA):** تجربة كاملة لكل مسارات الدفع، الشراء، التسليم التلقائي/اليدوي، SMM، الإحالات، والـ Restock.

#### ⏸️ **Phase 10 — Multi-Bot (HOLD)**
- مؤجلة حالياً لما بعد استقرار النسخة التجارية الأولى وإطلاقها.
