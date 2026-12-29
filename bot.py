#!/usr/bin/env python3
import os
import re
import json
import time
import asyncio
import tempfile
import shutil
import threading
import logging
from pathlib import Path
from urllib.parse import quote

import requests
from urllib3.exceptions import InsecureRequestWarning
from flask import Flask
from pyrogram import Client, filters
from pyrogram.types import Message
from pyrogram.errors import FloodWait, MessageNotModified

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Silenciar warnings de SSL (usamos verify=False por el self-signed de toDus)
requests.packages.urllib3.disable_warnings(InsecureRequestWarning)

# ========== ENV ==========
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
ADMIN_ID = int(os.environ["ADMIN_ID"])
TODUS_PHONE = os.environ.get("TODUS_PHONE", "").strip()
TODUS_USER_ID_ENV = os.environ.get("TODUS_USER_ID", "").strip()
PORT = int(os.environ.get("PORT") or 10000)  # ✅ cubre PORT vacío

# Derivar user_id del S3: prioriza TODUS_USER_ID; si no, quita el 53 a TODUS_PHONE
if TODUS_USER_ID_ENV:
    TODUS_USER_ID = TODUS_USER_ID_ENV
elif TODUS_PHONE.startswith("53"):
    TODUS_USER_ID = TODUS_PHONE[2:]
else:
    TODUS_USER_ID = TODUS_PHONE

if not TODUS_USER_ID:
    logger.error("❌ Falta TODUS_PHONE o TODUS_USER_ID")
    raise SystemExit(1)

logger.info(f"🆔 ToDus user_id (S3): {TODUS_USER_ID}")

S3_BASE = "https://s3.todus.cu/stream"

CONFIG_FILE = "user_config.json"
DEFAULT_CONFIG = {
    "zip_size_mb": 2048,
    "use_original_name": True,
}

# ========== CONFIG PERSISTENTE ==========
def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r") as f:
                return {**DEFAULT_CONFIG, **json.load(f)}
        except Exception:
            pass
    return DEFAULT_CONFIG.copy()

def save_config(cfg):
    with open(CONFIG_FILE, "w") as f:
        json.dump(cfg, f, indent=2)

config = load_config()

# ========== BOT ==========
app_bot = Client(
    "todus_personal_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,
    max_concurrent_transmissions=4,
)

def solo_admin(func):
    async def wrapper(client, message: Message):
        if message.from_user.id != ADMIN_ID:
            return
        return await func(client, message)
    return wrapper

# ========== COMANDOS ==========
@app_bot.on_message(filters.command("start") & filters.private)
@solo_admin
async def start(_, message: Message):
    await message.reply(
        f"⭐ **Bienvenido, {message.from_user.first_name}**\n\n"
        "Bot personal para subir archivos al S3 de toDus.\n\n"
        "📥 **Envíame:**\n"
        "• Un archivo (documento, video, audio, foto)\n"
        "• O un enlace directo de descarga\n\n"
        "🔗 Recibirás **enlaces directos** listos para ADM.\n\n"
        "⚙️ **Comandos:**\n"
        "• `/zip <MB>` — Tamaño de partición (50–2048 MB)\n"
        "• `/name` — Alternar nombre original ↔ caption\n"
        "• `/config` — Ver configuración actual"
    )

@app_bot.on_message(filters.command("zip") & filters.private)
@solo_admin
async def cmd_zip(_, message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.reply("❌ Uso: `/zip 250` (entre 50 y 2048 MB)")
        return
    try:
        size = int(args[1].strip())
    except ValueError:
        await message.reply("❌ Debe ser un número entero.")
        return
    if not 50 <= size <= 2048:
        await message.reply("❌ El tamaño debe estar entre 50 y 2048 MB.")
        return
    config["zip_size_mb"] = size
    save_config(config)
    await message.reply(f"✅ Tamaño de partición: `{size} MB`")

@app_bot.on_message(filters.command("name") & filters.private)
@solo_admin
async def cmd_name(_, message: Message):
    config["use_original_name"] = not config.get("use_original_name", True)
    save_config(config)
    estado = "nombre original del archivo" if config["use_original_name"] else "caption"
    await message.reply(f"✅ Modo de nombre: **{estado}**")

@app_bot.on_message(filters.command("config") & filters.private)
@solo_admin
async def cmd_config(_, message: Message):
    modo = "nombre original" if config.get("use_original_name", True) else "caption"
    texto = (
        "📱 **Configuración actual**\n\n"
        f"📦 Tamaño de partición: `{config['zip_size_mb']} MB`\n"
        f"📛 Modo de nombre: `{modo}`\n"
        f"🆔 User ID S3: `{TODUS_USER_ID}`\n\n"
        "Cambiar con:\n"
        "`/zip <MB>`\n"
        "`/name`"
    )
    await message.reply(texto)

# ========== PROGRESO ==========
PROGRESS_UPDATE_INTERVAL = 4
_progress_state = {}

def _fmt_size(b: float) -> str:
    for u in ["B", "KB", "MB", "GB"]:
        if b < 1024:
            return f"{b:.1f}{u}"
        b /= 1024
    return f"{b:.1f}TB"

def _build_bar(p: float, w: int = 12) -> str:
    f = int(w * p / 100)
    return "█" * f + "░" * (w - f)

def _format_progress(ud_type, current, total, speed, eta):
    percent = (current / total * 100) if total else 0
    bar = _build_bar(percent)
    speed_mb = speed / (1024 * 1024)
    eta_str = f"{int(eta//60)}m {int(eta%60)}s" if 0 < eta < 86400*30 else "∞"
    return (
        f"**{ud_type}**\n"
        f"`{bar}` **{percent:.1f}%**\n"
        f"📦 `{_fmt_size(current)}` / `{_fmt_size(total)}`\n"
        f"⚡ `{speed_mb:.2f} MB/s` | ⏱️ `{eta_str}`"
    )

async def tg_progress_callback(current, total, message, ud_type):
    if total == 0:
        return
    now = time.time()
    state = _progress_state.setdefault(message.id, {'start': now, 'last': 0})
    if current < total and (now - state['last']) < PROGRESS_UPDATE_INTERVAL:
        return
    elapsed = now - state['start']
    speed = current / elapsed if elapsed > 0 else 0
    eta = (total - current) / speed if speed > 0 else 0
    try:
        await message.edit_text(_format_progress(ud_type, current, total, speed, eta))
    except MessageNotModified:
        pass
    except FloodWait as e:
        await asyncio.sleep(e.value + 1)
    state['last'] = now
    if current >= total:
        _progress_state.pop(message.id, None)

# ========== UTILIDADES ==========
def dividir_archivo(path: Path, size_mb: int) -> list[Path]:
    size_bytes = size_mb * 1024 * 1024
    total = path.stat().st_size
    if total <= size_bytes:
        return [path]
    partes = []
    with open(path, "rb") as f:
        parte_num = 1
        while True:
            chunk = f.read(size_bytes)
            if not chunk:
                break
            parte_path = path.with_name(f"{path.name}.part{parte_num:03d}")
            with open(parte_path, "wb") as pf:
                pf.write(chunk)
            partes.append(parte_path)
            parte_num += 1
    return partes

# ========== SUBIDA DIRECTA A S3 (users/df/<id>/) ==========
def _subir_parte_s3(parte: Path) -> str:
    """
    Sube una parte a la ruta persistente users/df/<id>/ con PUT anónimo.
    - verify=False para evitar SSLEOFError de s3.todus.cu
    - streaming desde disco
    - reintentos con backoff
    - HEAD check para confirmar persistencia
    """
    filename_encoded = quote(parte.name, safe="")
    url = f"{S3_BASE}/users/df/{TODUS_USER_ID}/{filename_encoded}"
    size = parte.stat().st_size

    logger.info(f"⬆️ Subiendo {parte.name} ({size/1024/1024:.1f} MB) → {url}")

    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(size),
    }

    last_err = None
    for intento in range(1, 4):
        try:
            with open(parte, "rb") as f:
                resp = requests.put(
                    url, data=f, headers=headers, verify=False, timeout=600
                )
            if resp.status_code in (200, 201):
                logger.info(f"✅ PUT OK (intento {intento}) - {parte.name}")
                break
            if resp.status_code == 429 or resp.status_code >= 500:
                logger.warning(
                    f"⚠️ HTTP {resp.status_code} (intento {intento}). "
                    f"Rate limit: {resp.headers.get('x-ratelimit-remaining')}"
                )
                time.sleep(min(30, 2 ** (intento - 1)))
                last_err = f"HTTP {resp.status_code}"
                continue
            resp.raise_for_status()
        except (requests.ConnectionError, requests.Timeout, requests.exceptions.SSLError) as e:
            logger.warning(f"⚠️ Error red/SSL (intento {intento}): {e}")
            last_err = str(e)
            if intento < 3:
                time.sleep(min(30, 2 ** (intento - 1)))
                continue
        except Exception as e:
            logger.error(f"❌ Error PUT: {e}")
            raise
    else:
        raise RuntimeError(f"Fallo la subida tras 3 intentos: {last_err}")

    # HEAD check: confirmar que el archivo persistió
    try:
        head = requests.head(url, verify=False, timeout=30)
        if head.status_code != 200:
            logger.warning(
                f"⚠️ HEAD {head.status_code} para {url} - el archivo puede haberse barrido"
            )
            raise RuntimeError(f"Archivo no persistió (HEAD {head.status_code})")
    except requests.RequestException as e:
        logger.warning(f"⚠️ HEAD check falló (no crítico): {e}")

    logger.info(f"🔗 URL final: {url}")
    return url

async def subir_y_enviar(partes: list[Path], status_msg: Message, total_mb: float):
    enlaces = []
    for i, parte in enumerate(partes, 1):
        await status_msg.edit_text(
            f"☁️ Subiendo parte {i}/{len(partes)} a S3...\n📦 `{parte.name}`"
        )
        try:
            url = await asyncio.wait_for(
                asyncio.to_thread(_subir_parte_s3, parte),
                timeout=900,  # 15 min por parte
            )
            enlaces.append(url)
        except asyncio.TimeoutError:
            logger.error(f"⏱️ Timeout subiendo {parte.name}")
            await status_msg.edit_text(f"❌ Timeout subiendo parte {i}/{len(partes)}")
            return []
        except Exception as e:
            logger.error(f"❌ Error subiendo {parte.name}: {e}")
            await status_msg.edit_text(f"❌ Error parte {i}: `{str(e)[:150]}`")
            return []

    # Mensaje final con enlaces
    if len(enlaces) == 1:
        texto = (
            f"✅ **Enlace de descarga directa:**\n"
            f"`{enlaces[0]}`\n\n"
            f"📦 Total: {total_mb:.1f} MB"
        )
    else:
        bloques = "\n".join(f"`Parte {i}:` {u}" for i, u in enumerate(enlaces, 1))
        texto = (
            f"✅ **Enlaces de descarga directa:**\n{bloques}\n\n"
            f"📦 Total: {total_mb:.1f} MB · {len(partes)} parte(s)"
        )
    try:
        await status_msg.edit_text(texto)
    except MessageNotModified:
        pass
    return enlaces

# ========== ARCHIVOS ==========
@app_bot.on_message(
    (filters.document | filters.video | filters.audio | filters.photo | filters.voice)
    & filters.private
)
@solo_admin
async def handle_file(_, message: Message):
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
        nombre_a_usar = (
            nombre_original
            if config.get("use_original_name", True)
            else (caption or nombre_original)
        )
        # Renombrar si aplica el modo caption
        if nombre_a_usar and nombre_a_usar != ruta.name:
            # preservar extensión original
            ext = "".join(ruta.suffixes)
            nuevo = tmpdir / f"{nombre_a_usar}{ext}"
            ruta.rename(nuevo)
            ruta = nuevo

        size_mb = ruta.stat().st_size / (1024 * 1024)
        await status_msg.edit_text(f"📦 `{ruta.name}` ({size_mb:.1f} MB)\n✂️ Dividiendo...")
        partes = await asyncio.to_thread(dividir_archivo, ruta, config["zip_size_mb"])

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) a S3...")
        await subir_y_enviar(partes, status_msg, size_mb)
    except Exception as e:
        logger.error(f"Error archivo: {e}")
        try:
            await status_msg.edit_text(f"❌ Error: `{str(e)[:150]}`")
        except:
            pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ========== URLS ==========
@app_bot.on_message(filters.text & filters.regex(r"^https?://") & filters.private)
@solo_admin
async def handle_url(_, message: Message):
    url = message.text.strip()
    status_msg = await message.reply("⏳ **Descargando enlace...**")
    tmpdir = Path(tempfile.mkdtemp(prefix="todus_url_"))
    try:
        r = requests.get(url, stream=True, timeout=60)
        r.raise_for_status()
        nombre = url.split("/")[-1].split("?")[0] or "archivo"
        nombre = quote(nombre, safe="")  # evitar caracteres raros en el nombre
        from urllib.parse import unquote
        nombre = unquote(nombre)
        ruta = tmpdir / nombre

        total_size = int(r.headers.get("content-length", 0))
        downloaded = 0
        start = time.time()
        last = 0
        with open(ruta, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.time()
                    if total_size and (now - last >= PROGRESS_UPDATE_INTERVAL):
                        elapsed = now - start
                        speed = downloaded / elapsed if elapsed > 0 else 0
                        eta = (total_size - downloaded) / speed if speed > 0 else 0
                        text = _format_progress("📥 Descargando enlace", downloaded, total_size, speed, eta)
                        try:
                            await status_msg.edit_text(text)
                        except MessageNotModified:
                            pass
                        last = now

        size_mb = ruta.stat().st_size / (1024 * 1024)
        await status_msg.edit_text(f"📦 `{nombre}` ({size_mb:.1f} MB)\n✂️ Dividiendo...")
        partes = await asyncio.to_thread(dividir_archivo, ruta, config["zip_size_mb"])

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) a S3...")
        await subir_y_enviar(partes, status_msg, size_mb)
    except Exception as e:
        logger.error(f"Error URL: {e}")
        try:
            await status_msg.edit_text(f"❌ Error: `{str(e)[:150]}`")
        except:
            pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ========== SERVIDOR HTTP FALSO ==========
flask_app = Flask(__name__)

@flask_app.route("/")
def health():
    return "Bot ToDus S3 activo", 200

def run_flask():
    flask_app.run(host="0.0.0.0", port=PORT, use_reloader=False)

# ========== MAIN ==========
if __name__ == "__main__":
    threading.Thread(target=run_flask, daemon=True).start()
    logger.info(f"🌐 Flask escuchando en puerto {PORT}")
    logger.info(f"🆔 User ID S3: {TODUS_USER_ID}")
    logger.info("🚀 Bot de Telegram iniciado")
    app_bot.run()
