# WhatsApp Translation Bot

A Flask webhook service that translates WhatsApp messages using the WhatsApp Cloud API and OpenAI. It supports text translation, voice-note transcription followed by translation, per-user language preferences, and custom terminology stored in SQLite.

Image-text translation is also present in the source, but its request format and access to WhatsApp media need correction before that path can be relied on.

## Features

- Automatic text-language detection, with German and Turkish messages translated to English by default.
- Explicit target-language overrides such as `->de: Hello` and `tr: Hello`.
- Voice-note transcription with Whisper, followed by translation.
- Persistent per-user default languages and glossaries.
- Quick-reply buttons for English, Turkish, and German.
- Optional webhook signature verification and an approximate in-memory spending guard.

## Requirements

- Python 3.10+ for the type syntax used in `app.py`.
- A WhatsApp Cloud API setup with a sender phone number and access token.
- An OpenAI API key with access to the models referenced by the source.
- A public HTTPS endpoint for receiving WhatsApp webhook requests.

## Local setup

```bash
git clone https://github.com/ece-akdeniz/WhatsApp-Translator-Bot.git
cd WhatsApp-Translator-Bot
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
```

On Windows, activate the environment with `.venv\Scripts\activate`.

Create an untracked `.env` in the repository root:

```dotenv
WHATSAPP_TOKEN=replace_with_your_whatsapp_access_token
WHATSAPP_PHONE_ID=replace_with_your_sender_phone_number_id
VERIFY_TOKEN=choose_your_webhook_verification_token
OPENAI_API_KEY=replace_with_your_openai_api_key
APP_SECRET=replace_with_your_meta_app_secret
VERIFY_SIGNATURE=true
DEFAULT_TARGET=en
PORT=3000
```

Keep credentials and `db.sqlite` out of Git. The database stores phone identifiers, preferences, and glossary text.

Start the development server:

```bash
python app.py
```

For a WSGI server on a supported deployment platform:

```bash
gunicorn --bind 0.0.0.0:3000 app:app
```

Configure the WhatsApp webhook callback as `https://YOUR_HOST/webhook`, use the same verification token as `VERIFY_TOKEN`, and subscribe the app to incoming messages. The GET route performs verification; the POST route receives message events. A local server requires an HTTPS tunnel or deployed endpoint to receive events.

## Commands

- `/help`: display available commands.
- `/set default=tr`: save a default target language.
- `/set glossary EN:GPU; DE:Grafikprozessor`: save terminology preferences.
- `/get settings`: show the saved language and glossary.
- `buttons`: show the EN / TR / DE language buttons.
- `->de: Hello`, `de->en: Guten Morgen`, or `to=tr: Hello`: override the target for one text message.

The source-language part of `de->en:` is parsed, but only the target and text are passed to translation. With no override, detected German or Turkish text is sent to English; other detected languages use the saved default. Voice notes use the saved default.

## Configuration and implementation notes

Optional settings read by the source are `GLOSSARY`, `MAX_TEXT_CHARS` (default `4000`), and `MONTHLY_BUDGET_USD` (default `0`, disabling the guard).

- `SPENT_USD` resets on restart, is separate in each worker, and does not automatically reset monthly. Its hard-coded token estimate omits audio transcription charges. Treat it as a rough guard, not an enforced account budget.
- Webhook signature checks default to off in the code; the configuration above enables them.
- The image branch mixes Responses-style content blocks with Chat Completions and passes a WhatsApp media URL without its authorization headers. It needs implementation work.
- Only the first message in a webhook payload is handled. There is no message-ID deduplication, and processing happens synchronously.
- Webhook exceptions are logged and acknowledged with HTTP 200, so failed translations may not be retried.
- The repository includes a committed `.venv/`; create a fresh environment for your machine rather than relying on that copy.

No automated test suite or reproducible deployment validation is included in this repository.

## Files

- [app.py](app.py): configuration, webhook routes, translation helpers, command parsing, and SQLite storage.
- [requirements.txt](requirements.txt): Flask, Requests, python-dotenv, OpenAI, and Gunicorn.
