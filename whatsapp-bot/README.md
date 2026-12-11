# Bot de WhatsApp con Claude

Escríbele a tu número de WhatsApp Business y Claude te responde en el mismo chat.

```
Tu WhatsApp ──► Meta (Cloud API) ──► webhook /webhook (este servidor) ──► API de Claude
     ▲                                                                        │
     └──────────────────────── respuesta ◄────────────────────────────────────┘
```

**Qué hace**
- Responde mensajes de texto con Claude (modelo `claude-opus-5-5`).
- 📷 **Fotos y stickers:** Claude ve la imagen. El texto que escribas junto a la foto es tu pregunta.
- 📄 **PDF, TXT y CSV:** Claude lee el archivo (PDF hasta 25 MB). Word y Excel aún no: guárdalos como PDF.
- 🎤 **Notas de voz:** se transcriben en tu servidor con Whisper y Claude responde a lo que dijiste. El bot te muestra primero lo que entendió (`🎤 _..._`).
- Después de enviar una foto o un PDF, puedes seguir preguntando sobre él en los mensajes siguientes.
- Recuerda las últimas 20 entradas de cada conversación. Escribe `/reset` (o `/nuevo`) para empezar de cero.
- Solo contesta a los números de `ALLOWED_NUMBERS`. Así nadie más gasta tu saldo.
- Comprueba con la firma de Meta que los mensajes vienen realmente de WhatsApp.

**Qué no hace (por ahora)**
- No lee videos, ubicaciones ni contactos.
- No responde con audio: siempre contesta por texto.
- No es la misma conversación que tienes en claude.ai o Claude Code. Es un Claude "nuevo", sin acceso a tus archivos, Gmail, Notion, etc.
- El historial vive en memoria y se borra si el servidor se reinicia.

---

## 1. Lo que necesitas

| Qué | Dónde se consigue |
|---|---|
| Clave de la API de Claude (`ANTHROPIC_API_KEY`) | console.anthropic.com → API Keys. Se cobra por uso, aparte de tu plan de claude.ai. |
| Token de WhatsApp (`WHATSAPP_TOKEN`) | developers.facebook.com → tu app → WhatsApp → API Setup |
| ID del número (`WHATSAPP_PHONE_NUMBER_ID`) | En la misma página (API Setup), "Phone number ID" |
| App Secret (`WHATSAPP_APP_SECRET`) | Tu app → App settings → Basic → App secret |
| Un servidor con HTTPS público | Render, Railway, Fly.io, una VM… (o `ngrok` para probar desde tu PC) |

> El token temporal de "API Setup" vence en 24 h. Para dejarlo funcionando, crea un **token permanente** con un *System User* en Business Settings y dale el permiso `whatsapp_business_messaging`.

## 2. Probar en tu computador

```bash
cd whatsapp-bot
python -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env               # y llena los valores
python app.py                      # queda escuchando en http://localhost:8000
```

En otra terminal, publica el puerto con HTTPS:

```bash
ngrok http 8000                    # copia la URL https://xxxx.ngrok-free.app
```

## 3. Conectar el webhook en Meta

1. developers.facebook.com → tu app → **WhatsApp → Configuration**.
2. En **Webhook**, pulsa *Edit*:
   - **Callback URL:** `https://TU-DOMINIO/webhook`
   - **Verify token:** el mismo texto que pusiste en `WHATSAPP_VERIFY_TOKEN`
3. Pulsa *Verify and save*. Si sale bien, el servidor ya habló con Meta.
4. En **Webhook fields**, suscríbete a **`messages`**.
5. Si tu app está en modo desarrollo, agrega tu número personal como destinatario de prueba en *API Setup*.

Listo. Escríbele al número del bot desde tu WhatsApp. 🎉

## 4. Dejarlo en la nube (ejemplo con Render)

1. New → **Web Service** → conecta este repositorio. Usa *Root directory* `whatsapp-bot`.
2. Build command: `pip install -r requirements.txt`
3. Start command: `gunicorn app:app --workers 1 --threads 8 --timeout 120`
4. En *Environment*, agrega las mismas variables del `.env`.
5. Cambia la Callback URL en Meta por `https://tu-servicio.onrender.com/webhook`.

> Usa **1 worker**: el historial está en memoria y cada worker tendría el suyo. Si después quieres varios workers o que el historial sobreviva a reinicios, se puede pasar a Redis o a una base de datos.

## 5. Ajustes opcionales

| Variable | Por defecto | Para qué |
|---|---|---|
| `BOT_MODEL` | `claude-opus-5-5` | Modelo de Claude. `claude-haiku-5-5` es mucho más barato y rápido. |
| `BOT_EFFORT` | `low` | Cuánto "piensa" Claude: `low`, `medium`, `high`. Más alto da mejores respuestas, pero más lentas y caras. |
| `MAX_HISTORY_MESSAGES` | `20` | Cuántos mensajes recientes recuerda por chat. |
| `SYSTEM_PROMPT` | (chat breve en el idioma del usuario) | Personalidad o instrucciones del bot. |
| `WHISPER_MODEL` | `base` | Modelo para notas de voz: `tiny` (rápido, menos preciso), `base` o `small` (más preciso, necesita ~1 GB de RAM). |
| `WHISPER_LANGUAGE` | (detectar) | Pon `es` para forzar español y transcribir un poco mejor. |
| `SHOW_TRANSCRIPTION` | `true` | Si el bot te muestra la transcripción antes de responder. |

### Sobre las notas de voz

- La primera nota de voz tarda más: el servidor descarga el modelo de Whisper (~150 MB con `base`) desde huggingface.co. Después queda en memoria.
- El audio no sale de tu servidor: solo el texto transcrito va a Claude.
- En planes gratuitos con poca RAM (512 MB) usa `WHISPER_MODEL=tiny`. Si no quieres notas de voz, borra las líneas de `faster-whisper` y `av` en `requirements.txt` y el bot avisará que no están activadas.

## Problemas comunes

- **Meta no verifica el webhook:** revisa que la URL termine en `/webhook`, que sea HTTPS y que el verify token sea idéntico.
- **El bot no responde:** revisa los logs del servidor. Puede que tu número no esté en `ALLOWED_NUMBERS` (sin `+`, con código de país), que el token de WhatsApp haya vencido o que no estés suscrito al campo `messages`.
- **Error 131030 de WhatsApp:** en modo desarrollo, el número destino debe estar en la lista de destinatarios de prueba.
- **Error 403 en `/webhook`:** el `WHATSAPP_APP_SECRET` no coincide con el de tu app.
- **"No pude descargar el archivo":** el token de WhatsApp venció o no tiene el permiso `whatsapp_business_messaging`.
- **El servidor se reinicia al mandar una nota de voz:** se quedó sin memoria. Usa `WHISPER_MODEL=tiny` o un plan con más RAM.
