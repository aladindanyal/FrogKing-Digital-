# 🚀 دليل النشر والإطلاق التجاري (Commercial Deployment Guide)

هذا الدليل يوضح خطوات إطلاق البوت على سيرفر إنتاج (VPS — Ubuntu 22.04 / 24.04) بأعلى درجات الأمان والاستقرار.

---

## 1. قائمة فحص الأمان قبل الإطلاق (`.env` Checklist)

تأكد من تعديل القيم التالية في ملف `.env` على السيرفر (لا تترك أي قيمة افتراضية!):

| المتغير | القيمة المطلوبة للإنتاج |
|---|---|
| `ADMIN_USERNAME` | اسم مستخدم قوي غير `admin` |
| `ADMIN_PASSWORD` | كلمة مرور قوية (16+ حرف وأرقام ورموز) |
| `ADMIN_SECRET_KEY` | مفتاح عشوائي طويل (ولّده بـ `openssl rand -hex 32`) |
| `POSTGRES_PASSWORD` | كلمة مرور قوية لقاعدة البيانات |
| `REDIS_ENABLED` | `1` (مهم جداً لحفظ جلسات المستخدمين وتفعيل الكاش) |
| `REDIS_PASSWORD` | كلمة مرور قوية لـ Redis |
| `DEBUG` | `0` |
| `PAY_CURRENCY` | `USD` |
| `BOT_LOCALE` | `en` أو `ar` حسب لغة جمهورك الافتراضية |
| `CHANNEL_URL` / `HELPER_ID` | رابط قناتك الرسمية ومعرف الدعم الفني |
| `BINANCE_API_KEY` / `SECRET` | (اختياري) مفاتيح **Read-Only** فقط لتفعيل التحقق التلقائي لـ Binance Pay |
| `BYBIT_API_KEY` / `SECRET` | (اختياري) مفاتيح **Read-Only** فقط لتفعيل التحقق التلقائي لـ Bybit UID |

---

## 2. التشغيل على السيرفر عبر Docker Compose (مع Redis)

```bash
# 1. استنساخ المشروع
git clone <YOUR_REPO_URL> frogking-ai-shop-bot
cd frogking-ai-shop-bot

# 2. إنشاء وتعديل ملف .env
cp .env.example .env
nano .env

# 3. التشغيل بالإنتاج مع تفعيل Redis + PostgreSQL + Bot
docker compose --profile redis up -d --build

# 4. التحقق من الصحة واللوج
docker ps
curl http://127.0.0.1:9090/health
docker logs --tail 30 frogking-ai-shop-bot-bot-1
```

---

## 3. تفعيل النطاق وشهادة HTTPS (Nginx + Certbot)

1. انسخ ملف الإعداد الجاهز [deploy/nginx.conf.example](deploy/nginx.conf.example) إلى `/etc/nginx/sites-available/shop-bot`.
2. استبدل `shop.yourdomain.com` بنطاقك الحقيقي، ثم فعّله:
   ```bash
   sudo ln -s /etc/nginx/sites-available/shop-bot /etc/nginx/sites-enabled/
   sudo nginx -t && sudo systemctl reload nginx
   sudo certbot --nginx -d shop.yourdomain.com
   ```
3. الآن لوحة التحكم متاحة بأمان عبر `https://shop.yourdomain.com/admin`.

---

## 4. النسخ الاحتياطي التلقائي اليومي لقاعدة البيانات (Automated Backups)

السيرفر يحتوي على سكربت جاهز [scripts/backup_db.sh](scripts/backup_db.sh) يأخذ نسخة احتياطية مضغوطة يومياً ويحتفظ بآخر 14 يوم تلقائياً:

```bash
chmod +x scripts/backup_db.sh
crontab -e
```
أضف السطر التالي للتشغيل يومياً الساعة 03:00 فجراً بتوقيت UTC:
```cron
0 3 * * * /path/to/frogking-ai-shop-bot/scripts/backup_db.sh >> /var/log/shop_db_backup.log 2>&1
```

**لاستعادة نسخة احتياطية عند الحاجة:**
```bash
docker exec -i frogking-ai-shop-bot-db-1 pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists < backups/shop_db_YYYYMMDD_HHMMSS.dump
```

---

## 5. إعدادات ما بعد الإطلاق داخل لوحة الويب (`/admin`)

1. **Payment Center (`/admin/payment-center`):**
   - أدخل عنوان **Trust Wallet BEP20 (`0x...`)** وعنوان **TRC20 (`T...`)** وفعّلهما.
   - فعّل **⭐ Telegram Stars** وحدد السعر (الافتراضي `80` نجمة = `$1`).
   - (اختياري) أدخل **Binance Pay UID** / **Bybit UID** بعد إضافة مفاتيح Read-Only في `.env`.
2. **SMM Center (`/admin/smm-center`):**
   - أضف مزوّديك واستورد الخدمات بضغطة زر مع نسبة الربح المطلوبة.
3. **Coupons Center & Follow-up Center:**
   - فعّل المتابعة التلقائية بعد الشراء واسترجاع السلات المتروكة من `/admin/followup-center`.
