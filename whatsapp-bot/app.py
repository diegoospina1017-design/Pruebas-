"""Bot de WhatsApp que responde con Claude.

Recibe mensajes de la API de WhatsApp Business (Cloud API de Meta) por webhook,
se los pasa a Claude y envía la respuesta al mismo chat.
"""

import hashlib
import hmac
import logging
import os
import threading
from collections import OrderedDict, defaultdict, deque

import anthropic
import requests
from dotenv import load_dotenv
from flask import Flask, abort, request

load_dotenv()

# --- Configuración (variables de entorno) ---------------------------------
WHATSAPP_TOKEN = os.environ["WHATSAPP_TOKEN"]  # token de acceso de Meta
PHONE_NUMBER_ID = os.environ["WHATSAPP_PHONE_NUMBER_ID"]  # ID del número emisor
VERIFY_TOKEN = os.environ["WHATSAPP_VERIFY_TOKEN"]  # texto que tú eliges
APP_SECRET = os.environ.get("WHATSAPP_APP_SECRET", "")  # para validar firmas
# Números autorizados (formato internacional sin "+", separados por coma).
# Vacío = cualquiera puede escribirle al bot (y gastar tu saldo de API).
ALLOWED_NUMBERS = {
    n.strip().lstrip("+") for n in os.environ.get("ALLOWED_NUMBERS", "").split(",") if n.strip()
}
GRAPH_VERSION = os.environ.get("GRAPH_API_VERSION", "v21.0")
CLAUDE_MODEL = os.environ.get("BOT_MODEL", "claude-opus-5-5")
CLAUDE_EFFORT = os.environ.get("BOT_EFFORT", "low")
MAX_HISTORY = int(os.environ.get("MAX_HISTORY_MESSAGES", "20"))

SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "Eres Claude, un asistente que conversa por WhatsApp. Responde en el idioma del "
    "usuario, de forma clara y breve, como en un chat. Usa el formato de WhatsApp "
    "(*negrita*, _cursiva_, listas con guiones) y evita tablas y Markdown complejo.",
)

WHATSAPP_MAX_CHARS = 4096

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("whatsapp-bot")

app = Flask(__name__)
claude = anthropic.Anthropic()  # lee ANTHROPIC_API_KEY

# Historial por número, en memoria (se pierde al reiniciar el servidor).
histories: dict[str, deque] = defaultdict(lambda: deque(maxlen=MAX_HISTORY))
locks: dict[str, threading.Lock] = defaultdict(threading.Lock)
# Meta puede reenviar el mismo mensaje; guardamos IDs recientes para no responder dos veces.
seen_ids: OrderedDict[str, None] = OrderedDict()
seen_lock = threading.Lock()


def already_seen(message_id: str) -> bool:
    with seen_lock:
        if message_id in seen_ids:
            return True
        seen_ids[message_id] = None
        if len(seen_ids) > 1000:
            seen_ids.popitem(last=False)
        return False


def valid_signature(raw_body: bytes, header: str | None) -> bool:
    if not APP_SECRET:
        return True  # sin APP_SECRET no se valida (no recomendado en producción)
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(APP_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def send_whatsapp(to: str, text: str) -> None:
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{PHONE_NUMBER_ID}/messages"
    headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
    for start in range(0, len(text), WHATSAPP_MAX_CHARS):
        chunk = text[start : start + WHATSAPP_MAX_CHARS]
        resp = requests.post(
            url,
            headers=headers,
            json={
                "messaging_product": "whatsapp",
                "to": to,
                "type": "text",
                "text": {"body": chunk},
            },
            timeout=30,
        )
        if resp.status_code >= 400:
            log.error("Error enviando a WhatsApp (%s): %s", resp.status_code, resp.text)
            return


def ask_claude(sender: str, user_text: str) -> str:
    history = histories[sender]
    messages = list(history) + [{"role": "user", "content": user_text}]

    response = claude.beta.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        thinking={"type": "adaptive"},
        output_config={"effort": CLAUDE_EFFORT},
        # Si Claude rechaza una petición por políticas, la API reintenta con otro modelo.
        betas=["server-side-fallback-2026-07-01"],
        fallbacks="default",
        messages=messages,
    )

    if response.stop_reason == "refusal":
        return "Lo siento, no puedo ayudar con esa solicitud."

    reply = "".join(b.text for b in response.content if b.type == "text").strip()
    if not reply:
        reply = "(Sin respuesta)"

    history.append({"role": "user", "content": user_text})
    history.append({"role": "assistant", "content": reply})
    return reply


def handle_message(sender: str, text: str) -> None:
    with locks[sender]:  # un mensaje a la vez por conversación
        cmd = text.strip().lower()
        if cmd in ("/reset", "/nuevo", "/borrar"):
            histories.pop(sender, None)
            send_whatsapp(sender, "Listo, empecé una conversación nueva.")
            return
        try:
            reply = ask_claude(sender, text)
        except anthropic.RateLimitError:
            log.exception("Límite de uso de la API de Claude")
            reply = "Estoy recibiendo demasiadas solicitudes. Intenta de nuevo en un momento."
        except anthropic.APIStatusError as e:
            log.exception("Error de la API de Claude (%s)", e.status_code)
            reply = "Hubo un error al consultar a Claude. Intenta de nuevo."
        except anthropic.APIConnectionError:
            log.exception("No se pudo conectar con la API de Claude")
            reply = "No pude conectarme con Claude. Intenta de nuevo."
        send_whatsapp(sender, reply)


@app.get("/webhook")
def verify():
    """Verificación inicial del webhook que hace Meta."""
    if (
        request.args.get("hub.mode") == "subscribe"
        and request.args.get("hub.verify_token") == VERIFY_TOKEN
    ):
        return request.args.get("hub.challenge", ""), 200
    abort(403)


@app.post("/webhook")
def incoming():
    if not valid_signature(request.get_data(), request.headers.get("X-Hub-Signature-256")):
        abort(403)

    payload = request.get_json(silent=True) or {}
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            for msg in change.get("value", {}).get("messages", []):
                sender = msg.get("from", "")
                if already_seen(msg.get("id", "")):
                    continue
                if ALLOWED_NUMBERS and sender not in ALLOWED_NUMBERS:
                    log.info("Mensaje ignorado de número no autorizado: %s", sender)
                    continue
                if msg.get("type") != "text":
                    threading.Thread(
                        target=send_whatsapp,
                        args=(sender, "Por ahora solo entiendo mensajes de texto."),
                        daemon=True,
                    ).start()
                    continue
                text = msg["text"]["body"]
                # Respondemos a Meta de inmediato y procesamos en segundo plano,
                # si no Meta reintenta el envío del webhook.
                threading.Thread(target=handle_message, args=(sender, text), daemon=True).start()

    return "ok", 200


@app.get("/")
def health():
    return "Bot de WhatsApp con Claude funcionando", 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
