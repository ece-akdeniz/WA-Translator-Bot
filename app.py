import os, hmac, hashlib, sqlite3, json, io, re
from flask import Flask, request
import requests
from dotenv import load_dotenv
from openai import OpenAI

load_dotenv()

# ---- Config ----
WABA_TOKEN = os.environ["WHATSAPP_TOKEN"]
PHONE_ID = os.environ["WHATSAPP_PHONE_ID"]
VERIFY_TOKEN = os.environ["VERIFY_TOKEN"]
OPENAI_API_KEY = os.environ["OPENAI_API_KEY"]

DEFAULT_TARGET = os.getenv("DEFAULT_TARGET", "en").lower()
GLOBAL_GLOSSARY = os.getenv("GLOSSARY", "").strip()
VERIFY_SIGNATURE = os.getenv("VERIFY_SIGNATURE", "false").lower() == "true"
APP_SECRET = os.getenv("APP_SECRET", "")
MAX_TEXT = int(os.getenv("MAX_TEXT_CHARS", "4000"))
MONTHLY_BUDGET_USD = float(os.getenv("MONTHLY_BUDGET_USD", "0"))

GRAPH_BASE = "https://graph.facebook.com/v21.0"

# ---- App & OpenAI client ----
app = Flask(__name__)
client = OpenAI(api_key=OPENAI_API_KEY)

# ---- Simple budget guard (approx) ----
SPENT_USD = 0.0
def est_cost_usd(prompt_tokens, completion_tokens):
    # gpt-4o-mini pricing (cheap & great for translation)
    return (prompt_tokens / 1_000_000) * 0.15 + (completion_tokens / 1_000_000) * 0.60

# ---- SQLite: users + glossary ----
DB_PATH = "db.sqlite"
conn = sqlite3.connect(DB_PATH, check_same_thread=False)
conn.execute("""CREATE TABLE IF NOT EXISTS users (phone TEXT PRIMARY KEY, default_target TEXT)""")
conn.execute("""CREATE TABLE IF NOT EXISTS glossary (phone TEXT PRIMARY KEY, terms TEXT)""")
conn.commit()

def get_user_default(phone):
    row = conn.execute("SELECT default_target FROM users WHERE phone=?", (phone,)).fetchone()
    return (row[0] if row else None) or DEFAULT_TARGET

def set_user_default(phone, target):
    conn.execute(
        "INSERT INTO users(phone, default_target) VALUES(?, ?) "
        "ON CONFLICT(phone) DO UPDATE SET default_target=excluded.default_target",
        (phone, target.lower()),
    ); conn.commit()

def get_user_glossary(phone):
    row = conn.execute("SELECT terms FROM glossary WHERE phone=?", (phone,)).fetchone()
    return row[0] if row else None

def set_user_glossary(phone, terms):
    conn.execute(
        "INSERT INTO glossary(phone, terms) VALUES(?, ?) "
        "ON CONFLICT(phone) DO UPDATE SET terms=excluded.terms",
        (phone, terms),
    ); conn.commit()

# ---- Helpers ----
def clamp(text: str, n=MAX_TEXT) -> str:
    return text if len(text) <= n else text[: n - 3] + "..."

def wa_headers():
    return {"Authorization": f"Bearer {WABA_TOKEN}"}

def send_wa_text(to, body):
    url = f"{GRAPH_BASE}/{PHONE_ID}/messages"
    data = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "text",
        "text": {"body": clamp(body)}
    }
    requests.post(url, headers=wa_headers(), json=data, timeout=30)

def send_lang_buttons(to, caption="Choose target language"):
    url = f"{GRAPH_BASE}/{PHONE_ID}/messages"
    data = {
        "messaging_product": "whatsapp",
        "to": to,
        "type": "interactive",
        "interactive": {
            "type": "button",
            "body": {"text": caption},
            "action": {
                "buttons": [
                    {"type": "reply", "reply": {"id": "to_en", "title": "EN"}},
                    {"type": "reply", "reply": {"id": "to_tr", "title": "TR"}},
                    {"type": "reply", "reply": {"id": "to_de", "title": "DE"}},
                ]
            }
        }
    }
    requests.post(url, headers=wa_headers(), json=data, timeout=30)

def verify_signature(req) -> bool:
    if not VERIFY_SIGNATURE:
        return True
    sig = req.headers.get("X-Hub-Signature-256", "")
    if not sig.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(APP_SECRET.encode(), req.data, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)

# ---- Commands & parsing ----
PAIR_RE = re.compile(r"^\s*([a-z]{2})\s*->\s*([a-z]{2})\s*:\s*(.+)$", re.I)      # de->en: ...
TARGET_ONLY_RE = re.compile(r"^\s*->\s*([a-z]{2})\s*:\s*(.+)$", re.I)             # ->de: ...
INLINE_RE = re.compile(r"^\s*(?:to\s*=\s*)?([a-z]{2})\s*:\s*(.+)$", re.I)         # tr: hello / to=de: hello

def parse_pair_or_target(text):
    m = PAIR_RE.match(text)
    if m:
        return {"from": m.group(1).lower(), "to": m.group(2).lower(), "content": m.group(3)}
    m = TARGET_ONLY_RE.match(text)
    if m:
        return {"from": None, "to": m.group(1).lower(), "content": m.group(2)}
    return None

def parse_inline(text):
    m = INLINE_RE.match(text)
    if m:
        return {"target": m.group(1).lower(), "content": m.group(2)}
    return None

def parse_admin(text):
    m = re.match(r"^\s*/set\s+default\s*=\s*([a-z]{2})\s*$", text, re.I)
    if m: return {"type": "setDefault", "target": m.group(1).lower()}
    m = re.match(r"^\s*/set\s+glossary\s+(.+)$", text, re.I)
    if m: return {"type": "setGlossary", "terms": m.group(1).strip()}
    if re.match(r"^\s*/get\s+settings\s*$", text, re.I): return {"type": "getSettings"}
    if re.match(r"^\s*/help\s*$", text, re.I): return {"type": "help"}
    if re.match(r"^\s*buttons\s*$", text, re.I): return {"type": "buttons"}
    return None

def glossary_block(user_terms: str | None) -> str:
    lines = []
    if GLOBAL_GLOSSARY: lines.append(f"Global glossary: {GLOBAL_GLOSSARY}")
    if user_terms: lines.append(f"User glossary: {user_terms}")
    return ("\n\nTerminology hints (prefer exact matches; don't translate proper names):\n"
            + "\n".join(lines)) if lines else ""

# ---- OpenAI calls ----
def translate_with_openai(text: str, target: str, user_terms: str | None) -> tuple[str, int, int]:
    system = (
        f"You are a professional translator. Translate user input into {target} "
        "with high fidelity, preserving meaning, tone, punctuation, emojis, and formatting. "
        "Output ONLY the translation."
    )
    prompt = f'Translate into {target}:\n"""{text}"""' + glossary_block(user_terms)
    resp = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "system", "content": system},
                  {"role": "user", "content": prompt}],
        temperature=0
    )
    out = resp.choices[0].message.content.strip()
    usage = resp.usage or None
    pt = getattr(usage, "prompt_tokens", 0)
    ct = getattr(usage, "completion_tokens", 0)
    return out, pt, ct

def detect_lang(text: str) -> tuple[str, int, int]:
    r = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{"role": "user", "content":
                   'Detect the language of the following text and answer ONLY with the ISO 639-1 code '
                   '(e.g., "de", "tr", "en"). If uncertain, guess the most likely.\n'
                   f'Text: """{text}"""'}],
        temperature=0
    )
    code = r.choices[0].message.content.strip().lower()[:2] or "en"
    usage = r.usage or None
    return code, getattr(usage, "prompt_tokens", 0), getattr(usage, "completion_tokens", 0)

def transcribe_audio_and_translate(file_bytes: bytes, target: str, user_terms: str | None) -> tuple[str, int, int]:
    bf = io.BytesIO(file_bytes); bf.name = "audio.ogg"
    tr = client.audio.transcriptions.create(model="whisper-1", file=bf)
    text = (getattr(tr, "text", None) or "").strip() or "(empty audio)"
    return translate_with_openai(text, target, user_terms)

def ocr_image_and_translate(image_url: str, target: str, user_terms: str | None) -> tuple[str, int, int]:
    vis = client.chat.completions.create(
        model="gpt-4o-mini",
        messages=[{
            "role": "user",
            "content": [
                {"type": "input_text", "text": "Extract all readable text from this image. Output plain text only."},
                {"type": "input_image", "image_url": image_url}
            ]
        }],
        temperature=0
    )
    extracted = vis.choices[0].message.content.strip()
    # (optional) track usage from vision call too:
    vusage = vis.usage or None
    vpt = getattr(vusage, "prompt_tokens", 0); vct = getattr(vusage, "completion_tokens", 0)
    out, pt, ct = translate_with_openai(extracted, target, user_terms)
    return out, (pt+vpt), (ct+vct)

# ---- WhatsApp media helpers ----
def wa_media_meta(media_id: str) -> dict:
    url = f"{GRAPH_BASE}/{media_id}"
    r = requests.get(url, headers=wa_headers(), timeout=30)
    r.raise_for_status(); return r.json()

def wa_download_url(url: str) -> bytes:
    r = requests.get(url, headers=wa_headers(), timeout=60)
    r.raise_for_status(); return r.content

# ---- Webhook: verify ----
@app.get("/webhook")
def verify():
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")
    if mode == "subscribe" and token == VERIFY_TOKEN:
        return challenge, 200
    return "", 403

# ---- Webhook: receive ----
@app.post("/webhook")
def receive():
    global SPENT_USD
    if not verify_signature(request):
        return "", 403

    data = request.get_json(silent=True) or {}
    try:
        msg = data["entry"][0]["changes"][0]["value"].get("messages", [None])[0]
        if not msg:
            return "", 200

        if MONTHLY_BUDGET_USD and SPENT_USD >= MONTHLY_BUDGET_USD:
            # Soft stop: inform user and do nothing
            from_phone = msg.get("from", "")
            send_wa_text(from_phone, "⛔ Translation budget reached. Try again next month or lower model costs.")
            return "", 200

        from_phone = msg["from"]
        preferred = get_user_default(from_phone)
        user_terms = get_user_glossary(from_phone)

        # Quick-reply button to set default
        button_id = msg.get("interactive", {}).get("button_reply", {}).get("id")
        if button_id and button_id.startswith("to_"):
            target = button_id[3:].lower()
            set_user_default(from_phone, target)
            send_wa_text(from_phone, f"✅ Default translation target set to {target.upper()}.")
            return "", 200

        mtype = msg.get("type")

        # ---- TEXT ----
        if mtype == "text":
            body = (msg.get("text", {}) or {}).get("body", "").trim() if hasattr(str, "trim") else (msg.get("text", {}) or {}).get("body", "").strip()
            if not body: return "", 200

            # Admin commands
            admin = parse_admin(body)
            if admin:
                t = admin["type"]
                if t == "setDefault":
                    set_user_default(from_phone, admin["target"])
                    send_wa_text(from_phone, f"✅ Default language saved: {admin['target'].upper()}.")
                elif t == "setGlossary":
                    set_user_glossary(from_phone, admin["terms"])
                    send_wa_text(from_phone, f"✅ Glossary saved.\n{admin['terms']}")
                elif t == "getSettings":
                    curr = get_user_default(from_phone)
                    g = get_user_glossary(from_phone) or "(none)"
                    send_wa_text(from_phone, f"📌 Settings\nDefault: {curr.upper()}\nGlossary: {g}")
                elif t == "help":
                    send_wa_text(from_phone,
"""Help:
• Forward any message → translated to your default.
• Overrides: "de->en: <text>", "tr->de: <text>", "->de: <text>"
• Legacy override: "tr: <text>" or "to=de: <text>"
• Set default: "/set default=tr"
• Set glossary: "/set glossary EN:GPU; DE:Grafikprozessor"
• Show settings: "/get settings"
• Buttons: "buttons" """)
                elif t == "buttons":
                    send_lang_buttons(from_phone, "Pick your default translation language:")
                return "", 200

            # Pair syntax (de->en / tr->de / ->de)
            pair = parse_pair_or_target(body)
            if pair:
                to = pair["to"]; content = pair["content"]
                out, pt, ct = translate_with_openai(content, to, user_terms)
                SPENT_USD += est_cost_usd(pt, ct)
                send_wa_text(from_phone, out)
                return "", 200

            # Inline override (tr: hello / to=de: hello)
            inline = parse_inline(body)
            if inline:
                out, pt, ct = translate_with_openai(inline["content"], inline["target"], user_terms)
                SPENT_USD += est_cost_usd(pt, ct)
                send_wa_text(from_phone, out)
                return "", 200

            # AUTO policy: de->en, tr->en, else -> preferred
            src, dpt, dct = detect_lang(body)
            SPENT_USD += est_cost_usd(dpt, dct)
            target = "en" if src in ("de", "tr") else preferred

            out, pt, ct = translate_with_openai(body, target, user_terms)
            SPENT_USD += est_cost_usd(pt, ct)
            send_wa_text(from_phone, out)
            return "", 200

        # ---- AUDIO / VOICE ----
        if mtype in ("audio", "voice"):
            media = msg.get(mtype, {}) or {}
            mid = media.get("id")
            if not mid:
                send_wa_text(from_phone, "Couldn't access the audio.")
                return "", 200
            meta = wa_media_meta(mid)
            buf = wa_download_url(meta["url"])
            out, pt, ct = transcribe_audio_and_translate(buf, get_user_default(from_phone), user_terms)
            SPENT_USD += est_cost_usd(pt, ct)
            send_wa_text(from_phone, out)
            return "", 200

        # ---- IMAGE (OCR) ----
        if mtype == "image":
            mid = (msg.get("image") or {}).get("id")
            if not mid:
                send_wa_text(from_phone, "Couldn't access the image.")
                return "", 200
            meta = wa_media_meta(mid)
            image_url = meta["url"]
            out, pt, ct = ocr_image_and_translate(image_url, get_user_default(from_phone), user_terms)
            SPENT_USD += est_cost_usd(pt, ct)
            send_wa_text(from_phone, out)
            return "", 200

        # Fallback
        send_wa_text(from_phone, "Send text, a voice note, or an image with text to translate. Type /help for commands.")
        return "", 200

    except Exception as e:
        print("Webhook error:", e)
        return "", 200

if __name__ == "__main__":
    port = int(os.getenv("PORT", "3000"))
    app.run(host="0.0.0.0", port=port)
