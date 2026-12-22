# مفتاح من سيارة آب
منصة المساعد الذكي: موقع ومكالمة وواتساب، ولوحة تحكم `/console`، وستة وكلاء. مستقلة عن `mandoob` ولها قاعدة بياناتها.

| الملف | الدور |
|---|---|
| `server.py` | المسارات العامة: السؤال، والصوت، واستقبال واتساب |
| `brain.py` | محرك الإجابة من البنك المنشور، ومطابقة محلية عند تعذر النموذج |
| `chat.py` | حفظ المحادثات والتحويل للموظف والأسئلة التي بلا جواب |
| `agents.py` | الوكلاء والجدول، و`publish` وهو الطريق الوحيد لتغيير إجابات العملاء |
| `whatsapp.py` | واجهة Meta الرسمية: `/webhooks/whatsapp` |
| `voice.py` | ملفات الصوت الجاهزة، ثم داريجات للنصوص الجديدة |
| `console.py` و`static/console.*` | لوحة التحكم والصلاحيات (مدير، موظف) |
| `db.py` | الجداول. البنك يُزرع من `bank.json` أول مرة فقط، وبعدها يُعدّل من اللوحة |

المتغيرات: `DATABASE_URL`، `SETUP_TOKEN` (رابط أول مدير: `/console#setup=…`، ويتعطل بعد إنشاء أول حساب)، `TRIAL_KEY` (مرحلة التجربة فقط: `/console#trial=…` يدخل كمدير بلا حساب، احذفه قبل الإطلاق)، `MANDOOB_ANTHROPIC_API_KEY`، `AI_MODEL`، `AGENT_MODEL`، `DARIJAT_API_KEY`، `DAILY_AI_LIMIT`، ولواتساب `WA_TOKEN` و`WA_PHONE_ID` و`WA_APP_SECRET` و`WA_VERIFY_TOKEN`.

التشغيل: `uvicorn server:app` من داخل المجلد. الاختبار: `python -m pytest tests` (يحاكي Claude وMeta، و`TEST_DATABASE_URL` لتجربته على PostgreSQL).
الخادم نسخة واحدة فقط، لأن جدول الوكلاء والأقفال داخل العملية.
