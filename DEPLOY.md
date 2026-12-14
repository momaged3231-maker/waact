# 🚀 دليل نشر WAACT على Vercel + Supabase

النظام الكامل يعمل على Vercel: اللوحة + الذكاء الاصطناعي + RAG (على Supabase) + واتساب حي عبر دالة مزامنة خادمية.

## البنية

```
📱 واتساب ⇄ [api/sync.js على Vercel] ⇄ [FastAPI على Vercel] ⇄ [Supabase Postgres + pgvector]
                     ▲ الجلسة محفوظة في قاعدة البيانات
                     ⏰ cron-job.org يدق كل دقيقة على /api/sync
```

## 1) قاعدة البيانات (Supabase) ✅ منفذة

- المشروع: `gfcctsfgadsupekbkwfe` (منطقة eu-west-1) — الحالة ACTIVE
- 26 جدولًا + امتداد pgvector — تم إنشاؤها بالكامل

## 2) النشر على Vercel

1. ادخل https://vercel.com واضغط **Add New → Project** ثم اختر مستودع `momaged3231-maker/waact`
2. في خطوة Configure، لا تغيّر شيئًا (vercel.json يتكفل بالإعدادات) واضغط **Deploy**
3. بعد أول نشر: **Settings → Environment Variables** وأضف:

| المتغير | القيمة |
|---|---|
| `DATABASE_URL` | `postgresql://postgres.gfcctsfgadsupekbkwfe:IXtH48n89HhFSKug@aws-0-eu-west-1.pooler.supabase.com:5432/postgres` |
| `SECRET_KEY` | نص عشوائي طويل (48 حرفًا) |
| `AUTH_ENABLED` | `true` |
| `AUTH_USERNAME` | اسم المستخدم للوحة |
| `AUTH_PASSWORD` | كلمة مرور قوية |
| `WHATSAPP_WEBHOOK_SECRET` | نص سري عشوائي |
| `CRON_SECRET` | نص سري عشوائي آخر |
| `OPENAI_API_KEY` | مفتاح OpenAI |
| `PUPPETEER_SKIP_DOWNLOAD` | `true` |

4. **Settings → Environment Variables** — مهم: غيّر Scope أو أعد النشر بعد الإضافة (Deployments → Redeploy)

## 3) منبّه المزامنة (كل دقيقة)

1. أنشئ حسابًا مجانيًا على https://cron-job.org
2. أنشئ Cronjob جديد:
   - URL: `https://YOUR-APP.vercel.app/api/sync?secret=CRON_SECRET`
   - Schedule: كل 1 دقيقة
3. شغّله

## 4) ربط واتساب (مسح QR)

1. افتح `https://YOUR-APP.vercel.app/settings` — ستجد قسم **اتصال واتساب** مع رمز QR
2. امسحه من تطبيق واتساب: **الأجهزة المرتبطة → ربط جهاز**
3. بعد ثوانٍ تتحول الحالة إلى متصل — وهكذا يعمل النظام

> ملاحظات واقعية: الردود تصل خلال 1-2 دقيقة (إيقاع المزامنة). لو انقطعت الجلسة ظهر QR جديد في صفحة الإعدادات لمسحه مرة أخرى. خفف الحملات لتجنب مخاطر الحظر.

## 5) المهام المجدولة (Vercel Cron)

موجودة في vercel.json تلقائيًا:
- `/api/cron/reports` يوميًا 8 صباحًا — توليد التقارير
- `/api/cron/followups` يوميًا 10 صباحًا — تذكيرات المتابعات المستحقة للعملاء

## 6) التشغيل المحلي بالدوكر (اختياري)

```bash
cp backend/.env.docker.example backend/.env
# عدّل القيم ثم:
docker compose up -d --build
# اللوحة: http://localhost:8000 — الكونيكتور (QR): http://localhost:3001
```

في الوضع المحلي يعمل APScheduler تلقائيًا (تقارير + متابعات) — لا حاجة لـ Cron خارجي.

## 7) استكشاف الأخطاء

| المشكلة | الحل |
|---|---|
| `/api/sync` يعيد `skipped: lock` | طبيعي — مزامنة سابقة ما زالت شغالة |
| QR لا يظهر | تأكد أن cron-job.org يعمل وأن `WHATSAPP_WEBHOOK_SECRET` مضبوط |
| `auth_failure` متكرر | امسح QR من جديد من صفحة الإعدادات |
| 401 من cron endpoints | CRON_SECRET غير متطابق بين البيئة والرابط |
