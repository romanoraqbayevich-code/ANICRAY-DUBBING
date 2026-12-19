# AniCray Dubbing — Telegram bot + katalog sayti

- **Bot** (`main.py`, `database.py`) — FadeHost'da ishlaydi. Qismlar Telegramda `file_id` bilan saqlanadi (cheksiz, bepul).
- **Baza** — Supabase (faqat matn: nom, kod, fasl, qism raqami). Hajmi juda kichik.
- **Sayt** (`docs/`) — GitHub Pages'da. Bazadan o'qib katalog ko'rsatadi; "Botda tomosha qilish" tugmasi botga olib boradi.
- Admin botga qism yuborsa, u saytda **o'zi paydo bo'ladi** (ikkalasi bitta bazadan o'qiydi).

## 1. Supabase
1. Loyiha oching → **Project Settings → Database → Connection string → Session pooler** URI ni nusxalang (`DATABASE_URL`).
2. **Project Settings → API** dan `Project URL` va `anon public` kalitni oling (sayt uchun).
3. Jadvallar va xavfsizlik sozlamalari **bot birinchi ishga tushganda avtomatik** yaratiladi
   (eski jadvallar saqlanadi, takrorlangan qismlar tozalanadi). Alohida SQL yozish shart emas.

## 2. Bot (FadeHost)
1. Kodni GitHub repoga yuklang → FadeHost'da **Telegram bot** tanlab, repoga ulang.
2. Environment variables:

| Nomi | Majburiy | Izoh |
|---|---|---|
| `BOT_TOKEN` | ha | @BotFather tokeni |
| `ADMIN_ID` | ha | sizning Telegram ID |
| `DATABASE_URL` | ha | Supabase Session pooler URI |
| `STORAGE_CHANNEL_ID` | yo'q | yopiq zaxira kanal ID (`-100...`) |
| `WEBAPP_URL` | yo'q | sayt manzili (`https://...github.io/...`) |
| `PROTECT_CONTENT` | yo'q | `1` — videoni saqlash/uzatish taqiqlanadi |

3. Start buyrug'i: `python main.py` (Python 3.10+).

### Yopiq zaxira kanal (ixtiyoriy)
Kanal yarating (yopiq), botni **admin** qiling, kanal ID sini `STORAGE_CHANNEL_ID` ga yozing.
Har yangi qism shu kanalga ham nusxalanadi. Bot almashsa yoki `file_id` ishlamay qolsa, bot videoni
kanaldagi nusxadan o'zi oladi. Eski (kanalga nusxalanmagan) qismlar faqat `file_id` bilan ishlaydi.

### Majburiy obuna
- Kanalda bot **admin** bo'lishi kerak, aks holda tekshiruv o'tkazib yuboriladi (logda ogohlantirish chiqadi).
- **Zayavka kanal**: foydalanuvchi so'rov yuborishi bilan bot buni eslab qoladi va obuna deb hisoblaydi
  (bot kanalda "Foydalanuvchilarni qo'shish" huquqiga ega admin bo'lishi kerak).

## 3. Sayt (GitHub Pages)
1. `docs/config.js` ni to'ldiring: `SUPABASE_URL`, `SUPABASE_ANON_KEY`, `BOT_USERNAME`.
   (`anon` kalit faqat `public_anime` va `public_episodes` view'larini o'qiy oladi. `file_id`, foydalanuvchilar va
   admin jadvallari yopiq.)
2. GitHub: **Settings → Pages → Deploy from a branch → `main` / `/docs`**.
3. Chiqqan manzilni (`https://<login>.github.io/<repo>/`) `WEBAPP_URL` ga yozing → botda "🌐 Saytni ochish" tugmasi
   va menyu tugmasi paydo bo'ladi (Mini App).
4. Anime qo'shganda **poster havolasini** kiriting (ixtiyoriy). Bo'lmasa, sayt rangli bosh harf ko'rsatadi.

## Buyruqlar
`/cancel` — joriy amalni bekor qilish · `/maintenance on|off` — profilaktika rejimi (admin) · `/del_KOD` — anime o'chirish (tasdiq bilan).

## Eslatma
Anime kodi: lotin harflari, raqam, `-` va `_` (40 belgigacha). Kod bo'sh joy yoki `:` ni o'z ichiga olmaydi.
