#!/usr/bin/env python3
import os
import re
import json
import asyncio
import tempfile
import shutil
import time
import logging
from pathlib import Path

import requests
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

CONFIG_FILE = "user_config.json"
DEFAULT_CONFIG = {
    "destino": "",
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

# ========== TODUS LAZY ==========
_todus = None

def get_todus():
    global _todus
    if _todus is None:
        logger.info("🔐 Conectando a toDus...")
        client = ToDusClient2(TODUS_PHONE)
        client.login_with_phone_only()
        _todus = client
        logger.info("✅ toDus conectado")
    return _todus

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
        "Bot personal para subir archivos a toDus y obtener enlaces directos.\n\n"
        "📥 **Envíame:**\n"
        "• Un archivo (documento, video, audio, foto)\n"
        "• O un enlace directo de descarga\n\n"
        "⚙️ **Comandos:**\n"
        "• `/destino <numero>` — Tu número toDus de destino\n"
        "• `/zip <MB>` — Tamaño de partición (50–2048 MB)\n"
        "• `/name` — Alternar nombre original ↔ caption\n"
        "• `/config` — Ver configuración actual"
    )

@app_bot.on_message(filters.command("destino") & filters.private)
@solo_admin
async def cmd_destino(_, message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.reply("❌ Uso: `/destino 5355741256`")
        return
    numero = args[1].strip()
    if not re.fullmatch(r"\d{8,}", numero):
        await message.reply("❌ Número inválido. Solo dígitos.")
        return
    config["destino"] = numero
    save_config(config)
    await message.reply(f"✅ Destino configurado: `{numero}`")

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
        f"🎯 Destino toDus: `{config['destino'] or 'No configurado'}`\n\n"
        "Cambiar con:\n"
        "`/destino <numero>`\n"
        "`/zip <MB>`\n"
        "`/name`"
    )
    await message.reply(texto)

# ========== PROGRESO ==========
PROGRESS_UPDATE_INTERVAL = 8  # segundos entre ediciones
_last_update_by_msg = {}

def _fmt_size(bytes_num: int) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if bytes_num < 1024:
            return f"{bytes_num:.1f}{unit}"
        bytes_num /= 1024
    return f"{bytes_num:.1f}TB"

def _build_bar(percent: float, width: int = 12) -> str:
    filled = int(width * percent / 100)
    return "█" * filled + "░" * (width - filled)

async def progress_callback(current: int, total: int, message: Message, ud_type: str):
    """Callback para Pyrogram. Edita el mensaje con throttling."""
    if total == 0:
        return
    percent = current * 100 / total
    msg_key = message.id

    now = time.time()
    last = _last_update_by_msg.get(msg_key, 0.0)
    if current < total and now - last < PROGRESS_UPDATE_INTERVAL:
        return

    _last_update_by_msg[msg_key] = now
    bar = _build_bar(percent)
    text = (
        f"**{ud_type}**\n"
        f"`{bar}` **{percent:.1f}%**\n"
        f"📦 `{_fmt_size(current)}` / `{_fmt_size(total)}`"
    )
    try:
        await message.edit_text(text)
    except MessageNotModified:
        pass
    except FloodWait as e:
        await asyncio.sleep(e.value + 1)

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

async def subir_y_enviar(partes: list[Path], caption: str, destino: str, status_msg: Message):
    """Sube cada parte a toDus, obtiene la URL real y la envía como texto."""
    todus = get_todus()
    enlaces = []

    for i, parte in enumerate(partes, 1):
        # 1. Subir a toDus (sin barra de progreso nativa, pero editamos estado)
        await status_msg.edit_text(f"☁️ Subiendo parte {i}/{len(partes)} a toDus...")
        data = await asyncio.to_thread(parte.read_bytes)
        # upload_file devuelve una URL corta (token)
        url_corta = await asyncio.to_thread(
            todus.upload_file, data, FileType.FILE, None, parte.name
        )

        # 2. Obtener la URL real de descarga (S3 público)
        try:
            url_real = todus.get_real_download_url(url_corta)
        except Exception as e:
            logger.warning(f"get_real_download_url falló: {e}. Usando URL corta.")
            url_real = url_corta

        enlaces.append(url_real)

        # 3. Enviar el enlace real al destino toDus (opcional, por si quieres que llegue a la app)
        etiqueta = f"{caption} — Parte {i}/{len(partes)}" if len(partes) > 1 else caption
        file_size = parte.stat().st_size
        try:
            await asyncio.to_thread(
                todus.send_file_message,
                destino, url_real, FileType.FILE, etiqueta, parte.name, file_size,
            )
        except Exception as e:
            logger.warning(f"No se pudo enviar mensaje a toDus: {e}")

    # 4. Enviar los enlaces reales como texto en Telegram
    if len(enlaces) == 1:
        texto = f"✅ **Enlace de descarga directa:**\n`{enlaces[0]}`"
    else:
        texto = "✅ **Enlaces de descarga directa:**\n" + "\n".join(
            f"`Parte {i}:` {url}" for i, url in enumerate(enlaces, 1)
        )
    await status_msg.edit_text(texto)
    return enlaces

# ========== ARCHIVOS ==========
@app_bot.on_message(
    (filters.document | filters.video | filters.audio | filters.photo | filters.voice)
    & filters.private
)
@solo_admin
async def handle_file(_, message: Message):
    destino = config.get("destino")
    if not destino:
        await message.reply("❌ Primero configura tu destino con `/destino <numero>`.")
        return

    # Mensaje de estado único
    status_msg = await message.reply("⏳ **Iniciando proceso...**")
    tmpdir = Path(tempfile.mkdtemp(prefix="todus_"))
    try:
        # Descargar desde Telegram con barra de progreso
        await status_msg.edit_text("📥 **Descargando desde Telegram...**")
        ruta = Path(await message.download(
            file_name=str(tmpdir / "archivo"),
            progress=progress_callback,
            progress_args=(status_msg, "📥 Descargando desde Telegram")
        ))

        nombre_original = message.document.file_name if message.document else ruta.name
        caption = message.caption or ""
        nombre_a_usar = nombre_original if config.get("use_original_name", True) else (caption or nombre_original)
        size_mb = ruta.stat().st_size / (1024 * 1024)

        await status_msg.edit_text(f"📦 `{nombre_a_usar}` ({size_mb:.1f} MB)\n✂️ Dividiendo...")
        partes = await asyncio.to_thread(dividir_archivo, ruta, config["zip_size_mb"])

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) a toDus...")
        enlaces = await subir_y_enviar(partes, caption, destino, status_msg)

        await status_msg.edit_text(
            f"✅ **Listo** — {len(partes)} parte(s)\n"
            f"🔗 Enlaces enviados en el mensaje anterior.\n"
            f"📦 Total: {size_mb:.1f} MB"
        )
    except Exception as e:
        logger.error(f"Error archivo: {e}")
        await status_msg.edit_text(f"❌ Error: `{str(e)[:150]}`")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ========== URLS ==========
@app_bot.on_message(filters.text & filters.regex(r"^https?://") & filters.private)
@solo_admin
async def handle_url(_, message: Message):
    destino = config.get("destino")
    if not destino:
        await message.reply("❌ Primero configura tu destino con `/destino <numero>`.")
        return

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
        last_update = 0
        start_time = time.time()

        with open(ruta, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.time()
                    if total_size and (now - last_update >= PROGRESS_UPDATE_INTERVAL):
                        percent = downloaded * 100 / total_size
                        bar = _build_bar(percent)
                        try:
                            await status_msg.edit_text(
                                f"**📥 Descargando enlace**\n"
                                f"`{bar}` **{percent:.1f}%**\n"
                                f"📦 `{_fmt_size(downloaded)}` / `{_fmt_size(total_size)}`"
                            )
                        except MessageNotModified:
                            pass
                        last_update = now

        size_mb = ruta.stat().st_size / (1024 * 1024)
        await status_msg.edit_text(f"📦 `{nombre}` ({size_mb:.1f} MB)\n✂️ Dividiendo...")
        partes = await asyncio.to_thread(dividir_archivo, ruta, config["zip_size_mb"])

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) a toDus...")
        enlaces = await subir_y_enviar(partes, nombre, destino, status_msg)

        await status_msg.edit_text(
            f"✅ **Listo** — {len(partes)} parte(s)\n"
            f"🔗 Enlaces enviados en el mensaje anterior."
        )
    except Exception as e:
        logger.error(f"Error URL: {e}")
        await status_msg.edit_text(f"❌ Error: `{str(e)[:150]}`")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ========== MAIN ==========
if __name__ == "__main__":
    logger.info("🚀 Bot de Telegram iniciado")
    app_bot.run()
