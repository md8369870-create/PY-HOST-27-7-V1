# PY Host 24/7 — Railway-তে চালানোর ধাপ

## ১) GitHub-এ আপলোড
এই ফোল্ডারের সব ফাইল (`server.py`, `Dockerfile`, `railway.json`, `requirements.txt`, `.gitignore`, `.dockerignore`, `README.md` আর `web` ফোল্ডার) একটা নতুন GitHub repository-তে আপলোড করুন।
**`serviceAccountKey.json` কখনো GitHub-এ দেবেন না।**

## ২) Firebase থেকে চাবি নিন
Firebase Console → Project settings → Service accounts → **Generate new private key**।
যে `.json` ফাইল নামবে সেটা টেক্সট এডিটরে খুলে **পুরো লেখাটা কপি** করুন।
(Authentication → Sign-in method-এ **Email/Password** চালু থাকতে হবে। Realtime Database-এর rules `false` থাকলেই ঠিক আছে।)

## ৩) Railway
1. railway.com → **New Project → Deploy from GitHub repo** → আপনার repository।
2. সার্ভিসে ঢুকে **Variables** ট্যাবে দুটো যোগ করুন:
   - `FIREBASE_KEY_JSON` = (ধাপ ২-এ কপি করা পুরো লেখা)
   - `PORT` = `8080`
3. **Volume যোগ করুন** (খুব জরুরি, নাহলে প্রতিবার deploy-এ বটের ফাইল মুছে যাবে): প্রজেক্টে **+ New → Volume**, সার্ভিসটা বেছে **Mount path = `/data`** দিন।
4. **Settings → Networking → Generate Domain** চাপুন। পোর্ট চাইলে `8080` দিন।
5. সার্ভিস নিজে Redeploy হবে। শেষ হলে ওই ডোমিন খুললেই ইউজার প্যানেল।

## ঐচ্ছিক Variables
| নাম | কাজ | ডিফল্ট |
|---|---|---|
| `FREE_MB` | প্রতি ইউজারের স্টোরেজ (MB) | 512 |
| `FREE_DAYS` | অ্যাকাউন্টের মেয়াদ (দিন), 0 = কখনো শেষ হয় না | 0 |
| `MAX_BOTS` | প্রতি ইউজারের সর্বোচ্চ বট | 5 |
| `BOT_RAM_MB` | প্রতিটা বটের RAM সীমা (MB) | 512 |
| `SIGNUP_OPEN` | `0` দিলে নতুন সাইনআপ বন্ধ | 1 |
