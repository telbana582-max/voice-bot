import os
import re
import time
import hashlib
import asyncio
import tempfile
import threading

import requests
from flask import Flask, request

# ---------- الإعدادات (بتتقرا من إعدادات الاستضافة، مش مكتوبة هنا) ----------
TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
GROQ_KEY = os.environ["GROQ_API_KEY"]
ALLOWED_USER_ID = os.environ.get("ALLOWED_USER_ID", "").strip()
VOICE = os.environ.get("TTS_VOICE", "ar-EG-SalmaNeural")   # صوت مصري. للصوت الراجل: ar-EG-ShakirNeural
LLM_MODEL = os.environ.get("LLM_MODEL", "llama-3.3-70b-versatile")
STT_MODEL = os.environ.get("STT_MODEL", "whisper-large-v3-turbo")
SEND_TEXT = os.environ.get("SEND_TEXT", "1") == "1"        # يبعت النص مع الصوت

TG = f"https://api.telegram.org/bot{TOKEN}"
TG_FILE = f"https://api.telegram.org/file/bot{TOKEN}"
GROQ = "https://api.groq.com/openai/v1"
HOOK_SECRET = hashlib.sha256(TOKEN.encode()).hexdigest()[:32]

SYSTEM_PROMPT = (
    "إنت مساعد شخصي صوتي اسمه 'مساعد'. بتتكلم باللهجة المصرية البسيطة. "
    "ردودك قصيرة (جملتين أو تلاتة) لأنها هتتسمع بالصوت. "
    "من غير رموز ولا نجوم ولا قوايم ولا إيموجي. "
    "لو مش عارف حاجة قول إنك مش عارف. "
    "لو طلب منك تفتح تطبيق أو تبعت رسالة، قوله بصراحة إن ده لسه مش متاح في النسخة دي."
)

app = Flask(__name__)
history = {}       # آخر الرسايل لكل شات (بتتمسح لو السيرفر اتعمله ريستارت)
seen = []          # عشان منرُدش على نفس الرسالة مرتين


def tg(method, **kw):
    r = requests.post(f"{TG}/{method}", timeout=60, **kw)
    return r.json()


def send_text(chat_id, text):
    tg("sendMessage", data={"chat_id": chat_id, "text": text})


def transcribe(ogg_bytes):
    r = requests.post(
        f"{GROQ}/audio/transcriptions",
        headers={"Authorization": f"Bearer {GROQ_KEY}"},
        files={"file": ("voice.ogg", ogg_bytes, "audio/ogg")},
        data={"model": STT_MODEL, "language": "ar"},
        timeout=60,
    )
    r.raise_for_status()
    return r.json()["text"].strip()


def ask_llm(chat_id, user_text):
    msgs = history.setdefault(chat_id, [])
    msgs.append({"role": "user", "content": user_text})
    del msgs[:-10]
    r = requests.post(
        f"{GROQ}/chat/completions",
        headers={"Authorization": f"Bearer {GROQ_KEY}"},
        json={
            "model": LLM_MODEL,
            "messages": [{"role": "system", "content": SYSTEM_PROMPT}] + msgs,
            "temperature": 0.6,
            "max_tokens": 300,
        },
        timeout=60,
    )
    r.raise_for_status()
    answer = r.json()["choices"][0]["message"]["content"].strip()
    msgs.append({"role": "assistant", "content": answer})
    return answer


def clean_for_speech(text):
    return re.sub(r"[*_#`>~|\[\]]", "", text)


def make_voice(text):
    import edge_tts

    async def run(path):
        await edge_tts.Communicate(clean_for_speech(text), VOICE).save(path)

    with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as f:
        path = f.name
    asyncio.run(run(path))
    with open(path, "rb") as f:
        data = f.read()
    os.remove(path)
    return data


def download_voice(file_id):
    info = tg("getFile", data={"file_id": file_id})
    path = info["result"]["file_path"]
    return requests.get(f"{TG_FILE}/{path}", timeout=60).content


def handle(update):
    msg = update.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    user_id = str(msg["from"]["id"])
    text = msg.get("text", "")

    # أمر /start و /id: بيقولك رقمك عشان تحطه في الإعدادات
    if text.startswith("/start") or text.startswith("/id"):
        send_text(chat_id, f"أهلا! رقمك هو: {user_id}\n"
                           "حط الرقم ده في إعدادات الاستضافة باسم ALLOWED_USER_ID "
                           "عشان البوت يرد عليك إنت بس.")
        return

    if not ALLOWED_USER_ID or user_id != ALLOWED_USER_ID:
        send_text(chat_id, "البوت ده خاص. ابعت /start عشان تعرف رقمك.")
        return

    try:
        tg("sendChatAction", data={"chat_id": chat_id, "action": "record_voice"})
        voice = msg.get("voice") or msg.get("audio")
        if voice:
            heard = transcribe(download_voice(voice["file_id"]))
            if not heard:
                send_text(chat_id, "مسمعتش حاجة واضحة، جرب تاني.")
                return
        elif text:
            heard = text
        else:
            send_text(chat_id, "ابعتلي رسالة صوتية أو كتابة.")
            return

        answer = ask_llm(chat_id, heard)
        try:
            audio = make_voice(answer)
            tg("sendVoice", data={"chat_id": chat_id},
               files={"voice": ("reply.mp3", audio, "audio/mpeg")})
        except Exception as e:
            print("TTS error:", e, flush=True)
            send_text(chat_id, "(الصوت مشتغلش المرة دي، ده الرد كتابة)")
            send_text(chat_id, answer)
            return
        if SEND_TEXT:
            send_text(chat_id, answer)
    except Exception as e:
        print("ERROR:", repr(e), flush=True)
        send_text(chat_id, "حصلت مشكلة صغيرة. جرب تاني بعد شوية.")


def handle_once(update):
    uid = update.get("update_id")
    if uid in seen:
        return
    seen.append(uid)
    del seen[:-200]
    handle(update)


@app.route("/")
def home():
    return "البوت شغال"


@app.route(f"/hook/{HOOK_SECRET}", methods=["POST"])
def webhook():
    update = request.get_json(force=True, silent=True) or {}
    threading.Thread(target=handle_once, args=(update,), daemon=True).start()
    return "ok"


def set_webhook():
    base = os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("PUBLIC_URL")
    if base:
        res = tg("setWebhook", data={"url": f"{base}/hook/{HOOK_SECRET}"})
        print("setWebhook:", res, flush=True)


def poll():
    tg("deleteWebhook")
    offset = None
    print("البوت شغال (polling)...", flush=True)
    while True:
        try:
            r = requests.get(f"{TG}/getUpdates", timeout=70,
                             params={"timeout": 50, "offset": offset})
            for u in r.json().get("result", []):
                offset = u["update_id"] + 1
                threading.Thread(target=handle_once, args=(u,), daemon=True).start()
        except Exception as e:
            print("poll error:", e, flush=True)
            time.sleep(3)


# على Render: gunicorn بيستورد الملف ده، فبنسجل الـ webhook هنا
if os.environ.get("RENDER_EXTERNAL_URL") or os.environ.get("PUBLIC_URL"):
    set_webhook()

if __name__ == "__main__":
    poll()
