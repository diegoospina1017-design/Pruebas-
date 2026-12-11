"""Bot de WhatsApp que responde con Claude.

Recibe mensajes de la API de WhatsApp Business (Cloud API de Meta) por webhook,
se los pasa a Claude y envía la respuesta al mismo chat.

Entiende: texto, fotos (y stickers), PDF, archivos de texto/CSV y notas de voz
(las notas de voz se transcriben en este servidor con Whisper).
"""

import base64
import hashlib
import hmac
import logging
import os
import tempfile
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
# Se guarda en pares (pregunta + respuesta), por eso se redondea a número par.
MAX_HISTORY = max(2, int(os.environ.get("MAX_HISTORY_MESSAGES", "20")) // 2 * 2)

# Notas de voz: modelo de Whisper local (tiny, base, small, medium...).
WHISPER_MODEL = os.environ.get("WHISPER_MODEL", "base")
WHISPER_LANGUAGE = os.environ.get("WHISPER_LANGUAGE", "") or None  # vacío = detectar
SHOW_TRANSCRIPTION = os.environ.get("SHOW_TRANSCRIPTION", "true").lower() == "true"

SYSTEM_PROMPT = os.environ.get(
    "SYSTEM_PROMPT",
    "Eres Claude, un asistente que conversa por WhatsApp. Responde en el idioma del "
    "usuario, de forma clara y breve, como en un chat. Usa el formato de WhatsApp "
    "(*negrita*, _cursiva_, listas con guiones) y evita tablas y Markdown complejo. "
    "El usuario puede enviarte fotos, PDF y notas de voz (te llegan ya transcritas).",
)

WHATSAPP_MAX_CHARS = 4096
IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
TEXT_DOC_TYPES = {"text/plain", "text/csv", "application/json", "text/markdown"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_PDF_BYTES = 25 * 1024 * 1024
MAX_TEXT_DOC_BYTES = 500 * 1024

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


class UserFacingError(Exception):
    """Error cuyo mensaje se le envía tal cual al usuario por WhatsApp."""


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


# --- WhatsApp ---------------------------------------------------------------
def graph_headers() -> dict:
    return {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}


def send_whatsapp(to: str, text: str) -> None:
    url = f"https://graph.facebook.com/{GRAPH_VERSION}/{PHONE_NUMBER_ID}/messages"
    for start in range(0, len(text), WHATSAPP_MAX_CHARS):
        chunk = text[start : start + WHATSAPP_MAX_CHARS]
        resp = requests.post(
            url,
            headers=graph_headers(),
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


def download_media(media_id: str, max_bytes: int) -> tuple[bytes, str]:
    """Descarga un archivo de WhatsApp. Devuelve (contenido, mime_type)."""
    meta = requests.get(
        f"https://graph.facebook.com/{GRAPH_VERSION}/{media_id}",
        headers=graph_headers(),
        timeout=30,
    )
    meta.raise_for_status()
    info = meta.json()
    if int(info.get("file_size", 0)) > max_bytes:
        raise UserFacingError(
            f"El archivo es muy grande (máximo {max_bytes // (1024 * 1024)} MB)."
        )
    data = requests.get(info["url"], headers=graph_headers(), timeout=120)
    data.raise_for_status()
    if len(data.content) > max_bytes:
        raise UserFacingError(
            f"El archivo es muy grande (máximo {max_bytes // (1024 * 1024)} MB)."
        )
    mime = info.get("mime_type", "").split(";")[0].strip()
    return data.content, mime


# --- Notas de voz (Whisper local) -----------------------------------------------
_whisper = None
_whisper_lock = threading.Lock()


def transcribe(audio: bytes) -> str:
    global _whisper
    try:
        from faster_whisper import WhisperModel
    except ImportError:
        raise UserFacingError(
            "Las notas de voz no están activadas en el servidor (falta instalar faster-whisper)."
        )
    with _whisper_lock:
        if _whisper is None:
            log.info("Cargando Whisper '%s' (solo la primera vez)...", WHISPER_MODEL)
            _whisper = WhisperModel(WHISPER_MODEL, device="cpu", compute_type="int8")
        with tempfile.NamedTemporaryFile(suffix=".ogg") as f:
            f.write(audio)
            f.flush()
            segments, _ = _whisper.transcribe(f.name, language=WHISPER_LANGUAGE)
            return " ".join(s.text.strip() for s in segments).strip()


# --- Convertir un mensaje de WhatsApp en contenido para Claude --------------------
def build_content(sender: str, msg: dict) -> list[dict] | None:
    """Devuelve los bloques de contenido para Claude, o None si no hay nada que preguntar."""
    kind = msg.get("type")

    if kind == "text":
        return [{"type": "text", "text": msg["text"]["body"]}]

    if kind in ("image", "sticker"):
        media = msg[kind]
        data, mime = download_media(media["id"], MAX_IMAGE_BYTES)
        if mime not in IMAGE_TYPES:
            raise UserFacingError("No pude leer ese formato de imagen.")
        caption = media.get("caption") or "El usuario envió esta imagen sin comentario."
        return [
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": mime,
                    "data": base64.standard_b64encode(data).decode(),
                },
            },
            {"type": "text", "text": caption},
        ]

    if kind == "document":
        doc = msg["document"]
        filename = doc.get("filename", "documento")
        caption = doc.get("caption") or f"El usuario envió el archivo «{filename}» sin comentario."
        mime = doc.get("mime_type", "").split(";")[0].strip()
        if mime == "application/pdf":
            data, _ = download_media(doc["id"], MAX_PDF_BYTES)
            return [
                {
                    "type": "document",
                    "source": {
                        "type": "base64",
                        "media_type": "application/pdf",
                        "data": base64.standard_b64encode(data).decode(),
                    },
                    "title": filename,
                },
                {"type": "text", "text": caption},
            ]
        if mime in TEXT_DOC_TYPES:
            data, _ = download_media(doc["id"], MAX_TEXT_DOC_BYTES)
            text = data.decode("utf-8", errors="replace")
            return [{"type": "text", "text": f"Archivo «{filename}»:\n\n{text}\n\n{caption}"}]
        raise UserFacingError(
            "Por ahora leo PDF, TXT y CSV. Si es Word o Excel, guárdalo como PDF y envíamelo."
        )

    if kind == "audio":
        data, _ = download_media(msg["audio"]["id"], 16 * 1024 * 1024)
        text = transcribe(data)
        if not text:
            raise UserFacingError("No logré entender la nota de voz. ¿Me la repites o la escribes?")
        if SHOW_TRANSCRIPTION:
            send_whatsapp(sender, f"🎤 _{text}_")
        return [{"type": "text", "text": f"[Nota de voz transcrita] {text}"}]

    raise UserFacingError(
        "Puedo leer texto, fotos, PDF y notas de voz. Ese tipo de mensaje aún no lo entiendo."
    )


# --- Claude ---------------------------------------------------------------------
def ask_claude(sender: str, content: list[dict]) -> str:
    history = histories[sender]
    messages = list(history) + [{"role": "user", "content": content}]

    response = claude.beta.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=16000,
        system=SYSTEM_PROMPT,
        thinking={"type": "adaptive"},
        output_config={"effort": CLAUDE_EFFORT},
        # Reutiliza lo ya enviado (p. ej. una foto o PDF) en las preguntas siguientes: más barato.
        cache_control={"type": "ephemeral"},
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

    history.append({"role": "user", "content": content})
    history.append({"role": "assistant", "content": reply})
    return reply


def handle_message(sender: str, msg: dict) -> None:
    with locks[sender]:  # un mensaje a la vez por conversación
        if msg.get("type") == "text":
            cmd = msg["text"]["body"].strip().lower()
            if cmd in ("/reset", "/nuevo", "/borrar"):
                histories.pop(sender, None)
                send_whatsapp(sender, "Listo, empecé una conversación nueva.")
                return
        try:
            content = build_content(sender, msg)
            reply = ask_claude(sender, content)
        except UserFacingError as e:
            reply = str(e)
        except requests.RequestException:
            log.exception("Error descargando un archivo de WhatsApp")
            reply = "No pude descargar el archivo que enviaste. Intenta de nuevo."
        except anthropic.RateLimitError:
            log.exception("Límite de uso de la API de Claude")
            reply = "Estoy recibiendo demasiadas solicitudes. Intenta de nuevo en un momento."
        except anthropic.APIStatusError as e:
            log.exception("Error de la API de Claude (%s)", e.status_code)
            reply = "Hubo un error al consultar a Claude. Intenta de nuevo."
        except anthropic.APIConnectionError:
            log.exception("No se pudo conectar con la API de Claude")
            reply = "No pude conectarme con Claude. Intenta de nuevo."
        except Exception:
            log.exception("Error inesperado procesando el mensaje")
            reply = "Ocurrió un error inesperado. Intenta de nuevo."
        send_whatsapp(sender, reply)


# --- Rutas --------------------------------------------------------------------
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
                # Respondemos a Meta de inmediato y procesamos en segundo plano,
                # si no Meta reintenta el envío del webhook.
                threading.Thread(target=handle_message, args=(sender, msg), daemon=True).start()

    return "ok", 200


@app.get("/")
def health():
    return "Bot de WhatsApp con Claude funcionando", 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8000")))
