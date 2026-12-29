#!/usr/bin/env python3
import os, re, json, asyncio, tempfile, shutil, time, threading, logging
from pathlib import Path
import requests
from flask import Flask
from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.errors import FloodWait, MessageNotModified
from todus import ToDusClient2, FileType

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ========== ENV ==========
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
TODUS_PHONE = os.environ["TODUS_PHONE"]
PORT = int(os.environ.get("PORT") or 10000)

CONFIG_FILE = "user_config.json"
DEFAULT_CONFIG = {
    "destino": "",
    "zip_size_mb": 2048,
    "use_original_name": True,
    "todus_token": ""  # 👈 aquí se guarda el token de 96 caracteres
}

def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE) as f:
                return {**DEFAULT_CONFIG, **json.load(f)}
        except: pass
    return DEFAULT_CONFIG.copy()

def save_config(cfg):
    with open(CONFIG_FILE, "w") as f: json.dump(cfg, f, indent=2)

config = load_config()

# ========== ESTADO DE LOGIN ==========
_login_state = {
    "waiting_pin": False,
    "client": None,
}

# ========== TODUS ==========
_todus = None

def get_todus():
    """Devuelve el cliente toDus autenticado. Si no hay token, lanza excepción."""
    global _todus
    if _todus is not None:
        return _todus

    token = config.get("todus_token", "").strip()
    if not token:
        raise RuntimeError("No hay token de toDus. Ejecuta /login primero.")

    logger.info("🔐 Conectando a toDus con token guardado...")
    client = ToDusClient2(TODUS_PHONE, token)
    client.login()
    _todus = client
    logger.info("✅ toDus conectado (token guardado)")
    return _todus

def reset_todus():
    """Fuerza reconexión en el próximo uso."""
    global _todus
    _todus = None

# ========== BOT ==========
app_bot = Client("todus_personal_bot", api_id=API_ID, api_hash=API_HASH,
                 bot_token=BOT_TOKEN, in_memory=True, max_concurrent_transmissions=4)

def solo_admin(func):
    async def wrapper(client, message):
        if message.from_user.id != ADMIN_ID: return
        return await func(client, message)
    return wrapper

# ========== COMANDOS ==========
@app_bot.on_message(filters.command("start") & filters.private)
@solo_admin
async def start(_, message):
    await message.reply(
        f"⭐ **Bienvenido, {message.from_user.first_name}**\n\n"
        "Bot personal para subir archivos a toDus.\n\n"
        "📥 **Envíame:** un archivo o un enlace directo.\n\n"
        "⚙️ **Comandos:**\n"
        "`/login` — Autenticarse con SMS (una vez)\n"
        "`/destino <numero>` — Tu número toDus\n"
        "`/zip <MB>` — Tamaño de partición (50–2048)\n"
        "`/name` — Alternar nombre original ↔ caption\n"
        "`/config` — Ver configuración"
    )

@app_bot.on_message(filters.command("login") & filters.private)
@solo_admin
async def cmd_login(_, message):
    if _login_state["waiting_pin"]:
        await message.reply("⏳ Ya estás en medio de un login. Envía el PIN o espera.")
        return

    try:
        logger.info("📩 Solicitando código SMS...")
        client = ToDusClient2(TODUS_PHONE)
        client.request_code()  # Solicita el SMS con el PIN de 6 dígitos[reference:2]
        _login_state["client"] = client
        _login_state["waiting_pin"] = True
        await message.reply(
            "📩 **Código SMS enviado.**\n\n"
            "Revisa tu teléfono e **envía el PIN de 6 dígitos** en el chat."
        )
    except Exception as e:
        logger.error(f"Error solicitando SMS: {e}")
        await message.reply(f"❌ Error al pedir el SMS: `{str(e)[:150]}`")

@app_bot.on_message(filters.text & filters.private & ~filters.regex(r"^/"))
@solo_admin
async def handle_text(_, message):
    # Si estamos esperando el PIN, lo procesamos
    if _login_state["waiting_pin"]:
        pin = message.text.strip()
        if not re.fullmatch(r"\d{6}", pin):
            await message.reply("❌ El PIN debe ser de 6 dígitos numéricos. Intenta de nuevo.")
            return

        client = _login_state.get("client")
        if not client:
            await message.reply("❌ No hay una solicitud de login activa. Usa /login.")
            _login_state["waiting_pin"] = False
            return

        try:
            logger.info(f"🔑 Validando PIN {pin}...")
            client.validate_code(pin)  # El token largo queda en client.password[reference:3]
            token = getattr(client, "password", None)
            if not token:
                raise RuntimeError("El SDK no devolvió el token largo.")

            config["todus_token"] = token
            save_config(config)
            _login_state["waiting_pin"] = False
            _login_state["client"] = None
            reset_todus()  # Forzar que la próxima conexión use el nuevo token

            await message.reply(
                "✅ **Autenticación exitosa.**\n\n"
                "El token se ha guardado. Ya puedes enviar archivos a toDus."
            )
            logger.info("✅ Token de toDus guardado correctamente.")
        except Exception as e:
            logger.error(f"Error validando PIN: {e}")
            await message.reply(f"❌ Error al validar el PIN: `{str(e)[:150]}`")
            _login_state["waiting_pin"] = False
            _login_state["client"] = None
        return

    # Si no estamos esperando PIN, este mensaje no es para nosotros (se ignora)
    # Podrías añadir aquí otros manejadores de texto si los necesitas.

@app_bot.on_message(filters.command("destino") & filters.private)
@solo_admin
async def cmd_destino(_, message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2: await message.reply("❌ Uso: `/destino 5355741256`"); return
    numero = args[1].strip()
    if not re.fullmatch(r"\d{8,}", numero): await message.reply("❌ Número inválido."); return
    config["destino"] = numero; save_config(config)
    await message.reply(f"✅ Destino: `{numero}`")

@app_bot.on_message(filters.command("zip") & filters.private)
@solo_admin
async def cmd_zip(_, message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2: await message.reply("❌ Uso: `/zip 250`"); return
    try: size = int(args[1].strip())
    except: await message.reply("❌ Número entero."); return
    if not 50 <= size <= 2048: await message.reply("❌ Entre 50 y 2048 MB."); return
    config["zip_size_mb"] = size; save_config(config)
    await message.reply(f"✅ Tamaño: `{size} MB`")

@app_bot.on_message(filters.command("name") & filters.private)
@solo_admin
async def cmd_name(_, message):
    config["use_original_name"] = not config.get("use_original_name", True)
    save_config(config)
    await message.reply(f"✅ Modo: **{'nombre original' if config['use_original_name'] else 'caption'}**")

@app_bot.on_message(filters.command("config") & filters.private)
@solo_admin
async def cmd_config(_, message):
    modo_nombre = "nombre original" if config.get("use_original_name", True) else "caption"
    has_token = "✅" if config.get("todus_token") else "❌"
    await message.reply(
        f"📱 **Configuración**\n\n"
        f"📦 Partición: `{config['zip_size_mb']} MB`\n"
        f"📛 Nombre: `{modo_nombre}`\n"
        f"🎯 Destino: `{config['destino'] or 'No configurado'}`\n"
        f"🔑 Token toDus: {has_token}"
    )

# ========== PROGRESO (SOLO DESCARGA) ==========
PROGRESS_UPDATE_INTERVAL = 4
_progress_state = {}

def _fmt_size(b):
    for u in ["B","KB","MB","GB"]:
        if b < 1024: return f"{b:.1f}{u}"
        b /= 1024
    return f"{b:.1f}TB"

def _build_bar(p, w=12):
    f = int(w * p / 100)
    return "█" * f + "░" * (w - f)

def _format_progress(ud_type, current, total, speed, eta):
    percent = (current / total * 100) if total else 0
    bar = _build_bar(percent)
    speed_mb = speed / (1024*1024)
    eta_str = f"{int(eta//60)}m {int(eta%60)}s" if 0 < eta < 86400*30 else "∞"
    return f"**{ud_type}**\n`{bar}` **{percent:.1f}%**\n📦 `{_fmt_size(current)}` / `{_fmt_size(total)}`\n⚡ `{speed_mb:.2f} MB/s` | ⏱️ `{eta_str}`"

async def tg_progress_callback(current, total, message, ud_type):
    if total == 0: return
    now = time.time()
    state = _progress_state.setdefault(message.id, {'start': now, 'last': 0})
    if current < total and (now - state['last']) < PROGRESS_UPDATE_INTERVAL: return
    elapsed = now - state['start']
    speed = current / elapsed if elapsed > 0 else 0
    eta = (total - current) / speed if speed > 0 else 0
    try: await message.edit_text(_format_progress(ud_type, current, total, speed, eta))
    except MessageNotModified: pass
    except FloodWait as e: await asyncio.sleep(e.value + 1)
    state['last'] = now
    if current >= total: _progress_state.pop(message.id, None)

# ========== UTILIDADES ==========
def dividir_archivo(path, size_mb):
    size_bytes = size_mb * 1024 * 1024
    total = path.stat().st_size
    if total <= size_bytes: return [path]
    partes = []
    with open(path, "rb") as f:
        num = 1
        while True:
            chunk = f.read(size_bytes)
            if not chunk: break
            p = path.with_name(f"{path.name}.part{num:03d}")
            with open(p, "wb") as pf: pf.write(chunk)
            partes.append(p)
            num += 1
    return partes

def _subir_parte_sync(todus, parte):
    data = parte.read_bytes()
    logger.info(f"⬆️ Subiendo {parte.name} ({len(data)/1024/1024:.1f} MB)...")
    url = todus.upload_file(data, FileType.FILE, None, parte.name)
    logger.info(f"✅ Subida OK {parte.name}")
    return url

def _resolver_url_real(todus, url_corta):
    for name in ("get_real_download_url", "resolve_url", "get_download_url", "get_file_url"):
        if hasattr(todus, name):
            try: return getattr(todus, name)(url_corta)
            except Exception as e: logger.warning(f"{name} falló: {e}")
    return url_corta

async def subir_y_enviar(partes, caption, destino, status_msg, total_mb):
    todus = get_todus()
    enlaces = []

    for i, parte in enumerate(partes, 1):
        await status_msg.edit_text(f"☁️ Subiendo parte {i}/{len(partes)}...")
        try:
            fut = asyncio.to_thread(_subir_parte_sync, todus, parte)
            url_corta = await asyncio.wait_for(fut, timeout=600)
        except asyncio.TimeoutError:
            logger.error(f"⏱️ Timeout subiendo {parte.name}")
            await status_msg.edit_text(f"❌ Timeout al subir parte {i}/{len(partes)}")
            return []
        except Exception as e:
            logger.error(f"❌ Error subiendo {parte.name}: {e}")
            await status_msg.edit_text(f"❌ Error parte {i}/{len(partes)}: {str(e)[:100]}")
            return []

        url_real = _resolver_url_real(todus, url_corta)
        enlaces.append(url_real)

        etiqueta = f"{caption} — Parte {i}/{len(partes)}" if len(partes) > 1 else caption
        file_size = parte.stat().st_size
        try:
            logger.info(f"📤 Enviando a toDus ({destino}) parte {i}...")
            await asyncio.wait_for(
                asyncio.to_thread(
                    todus.send_file_message,
                    destino, url_real, FileType.FILE, etiqueta, parte.name, file_size,
                ),
                timeout=120,
            )
            logger.info(f"✅ Enviado a toDus parte {i}")
        except asyncio.TimeoutError:
            logger.warning(f"⏱️ Timeout enviando a toDus (parte {i})")
        except Exception as e:
            logger.warning(f"No se pudo enviar a toDus: {e}")

    try: await status_msg.edit_text(
        f"✅ **Enviado a toDus**\n\n"
        f"📱 Destino: `{destino}`\n"
        f"📦 Total: {total_mb:.1f} MB · {len(partes)} parte(s)"
    )
    except MessageNotModified: pass
    return enlaces

# ========== ARCHIVOS ==========
@app_bot.on_message(
    (filters.document | filters.video | filters.audio | filters.photo | filters.voice) & filters.private
)
@solo_admin
async def handle_file(_, message):
    destino = config.get("destino")
    if not destino:
        await message.reply("❌ Configura `/destino <numero>` primero."); return

    status_msg = await message.reply("⏳ **Iniciando...**")
    tmpdir = Path(tempfile.mkdtemp(prefix="todus_"))
    try:
        await status_msg.edit_text("📥 **Descargando desde Telegram...**")
        ruta = Path(await message.download(
            file_name=str(tmpdir / "archivo"),
            progress=tg_progress_callback,
            progress_args=(status_msg, "📥 Descargando desde Telegram")
        ))
        nombre_original = message.document.file_name if message.document else ruta.name
        caption = message.caption or ""
        nombre_a_usar = nombre_original if config.get("use_original_name", True) else (caption or nombre_original)
        size_mb = ruta.stat().st_size / (1024 * 1024)

        await status_msg.edit_text(f"📦 `{nombre_a_usar}` ({size_mb:.1f} MB)\n✂️ Dividiendo...")
        partes = await asyncio.to_thread(dividir_archivo, ruta, config["zip_size_mb"])

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) a toDus...")
        await subir_y_enviar(partes, caption, destino, status_msg, size_mb)
    except Exception as e:
        logger.error(f"Error archivo: {e}")
        try: await status_msg.edit_text(f"❌ Error: `{str(e)[:150]}`")
        except: pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ========== URLS ==========
@app_bot.on_message(filters.text & filters.regex(r"^https?://") & filters.private)
@solo_admin
async def handle_url(_, message):
    destino = config.get("destino")
    if not destino:
        await message.reply("❌ Configura `/destino <numero>` primero."); return

    url = message.text.strip()
    status_msg = await message.reply("⏳ **Descargando enlace...**")
    tmpdir = Path(tempfile.mkdtemp(prefix="todus_url_"))
    try:
        r = requests.get(url, stream=True, timeout=60)
        r.raise_for_status()
        nombre = url.split("/")[-1].split("?")[0] or "archivo"
        ruta = tmpdir / nombre
        total_size = int(r.headers.get("content-length", 0))
        downloaded = 0
        start = time.time()
        last = 0
        with open(ruta, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024*1024):
                if chunk:
                    f.write(chunk); downloaded += len(chunk)
                    now = time.time()
                    if total_size and (now - last >= PROGRESS_UPDATE_INTERVAL):
                        elapsed = now - start
                        speed = downloaded / elapsed if elapsed > 0 else 0
                        eta = (total_size - downloaded) / speed if speed > 0 else 0
                        text = _format_progress("📥 Descargando enlace", downloaded, total_size, speed, eta)
                        try: await status_msg.edit_text(text)
                        except MessageNotModified: pass
                        last = now

        size_mb = ruta.stat().st_size / (1024 * 1024)
        await status_msg.edit_text(f"📦 `{nombre}` ({size_mb:.1f} MB)\n✂️ Dividiendo...")
        partes = await asyncio.to_thread(dividir_archivo, ruta, config["zip_size_mb"])

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) a toDus...")
        await subir_y_enviar(partes, nombre, destino, status_msg, size_mb)
    except Exception as e:
        logger.error(f"Error URL: {e}")
        try: await status_msg.edit_text(f"❌ Error: `{str(e)[:150]}`")
        except: pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ========== FLASK ==========
flask_app = Flask(__name__)
@flask_app.route("/")
def health(): return "Bot toDus activo", 200

def run_flask():
    flask_app.run(host="0.0.0.0", port=PORT, use_reloader=False)

if __name__ == "__main__":
    threading.Thread(target=run_flask, daemon=True).start()
    logger.info(f"🌐 Flask en puerto {PORT}")
    logger.info("🚀 Bot iniciado")
    app_bot.run()
