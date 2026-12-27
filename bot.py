#!/usr/bin/env python3
import os
import re
import json
import asyncio
import tempfile
import shutil
import logging
from pathlib import Path

import requests
from pyrogram import Client, filters
from pyrogram.types import Message
from todus import ToDusClient2, FileType

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ========== VARIABLES DE ENTORNO ==========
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

# ========== CONFIGURACIÓN PERSISTENTE ==========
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

# ========== CLIENTE TODUS ==========
todus = ToDusClient2(TODUS_PHONE)
todus.login_with_phone_only()  # ✅ Login automático solo con el número
logger.info("✅ toDus conectado con login_with_phone_only")

# ========== BOT DE TELEGRAM ==========
app = Client(
    "todus_personal_bot",
    api_id=API_ID,
    api_hash=API_HASH,
    bot_token=BOT_TOKEN,
    in_memory=True,
    max_concurrent_transmissions=4,  # ⚡ Descarga paralela desde Telegram
)

def solo_admin(func):
    async def wrapper(client, message: Message):
        if message.from_user.id != ADMIN_ID:
            return
        return await func(client, message)
    return wrapper

# ========== COMANDOS ==========
@app.on_message(filters.command("start") & filters.private)
@solo_admin
async def start(_, message: Message):
    await message.reply(
        f"⭐ **Bienvenido, {message.from_user.first_name}**\n\n"
        "Bot personal para subir archivos a toDus.\n\n"
        "📥 **Envíame:**\n"
        "• Un archivo (documento, video, audio, foto)\n"
        "• O un enlace directo de descarga\n\n"
        "⚙️ **Comandos:**\n"
        "• `/destino <numero>` — Tu número toDus de destino\n"
        "• `/zip <MB>` — Tamaño de partición (50–2048 MB)\n"
        "• `/name` — Alternar nombre original ↔ caption\n"
        "• `/config` — Ver configuración actual"
    )

@app.on_message(filters.command("destino") & filters.private)
@solo_admin
async def cmd_destino(_, message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.reply("❌ Uso: `/destino 5355741256`")
        return
    numero = args[1].strip()
    if not re.fullmatch(r"\d{8,}", numero):
        await message.reply("❌ Número inválido. Solo dígitos (ej: 5355741256).")
        return
    config["destino"] = numero
    save_config(config)
    await message.reply(f"✅ Destino configurado: `{numero}`")

@app.on_message(filters.command("zip") & filters.private)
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

@app.on_message(filters.command("name") & filters.private)
@solo_admin
async def cmd_name(_, message: Message):
    config["use_original_name"] = not config.get("use_original_name", True)
    save_config(config)
    estado = "nombre original del archivo" if config["use_original_name"] else "caption (texto que acompaña al archivo)"
    await message.reply(f"✅ Modo de nombre: **{estado}**")

@app.on_message(filters.command("config") & filters.private)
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

# ========== UTILIDADES ==========
def dividir_archivo(path: Path, size_mb: int) -> list[Path]:
    """Divide un archivo en partes de `size_mb` MB."""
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

async def subir_y_enviar(partes: list[Path], caption: str, destino: str):
    """Sube cada parte a toDus y envía el mensaje al destino."""
    for i, parte in enumerate(partes, 1):
        data = await asyncio.to_thread(parte.read_bytes)
        url = await asyncio.to_thread(
            todus.upload_file, data, FileType.FILE, None, parte.name
        )
        etiqueta = f"{caption} — Parte {i}/{len(partes)}" if len(partes) > 1 else caption
        file_size = parte.stat().st_size
        await asyncio.to_thread(
            todus.send_file_message,
            destino,
            url,
            FileType.FILE,
            etiqueta,
            parte.name,
            file_size,
        )

# ========== MANEJO DE ARCHIVOS ==========
@app.on_message(
    (filters.document | filters.video | filters.audio | filters.photo | filters.voice)
    & filters.private
)
@solo_admin
async def handle_file(_, message: Message):
    destino = config.get("destino")
    if not destino:
        await message.reply("❌ Primero configura tu destino con `/destino <numero>`.")
        return

    await message.reply("📥 Recibiendo archivo...")
    tmpdir = Path(tempfile.mkdtemp(prefix="todus_"))
    try:
        ruta = Path(await message.download(file_name=str(tmpdir / "archivo")))
        nombre_original = message.document.file_name if message.document else ruta.name
        caption = message.caption or ""
        nombre_a_usar = nombre_original if config.get("use_original_name", True) else (caption or nombre_original)

        size_mb = ruta.stat().st_size / (1024 * 1024)
        await message.reply(f"📦 `{nombre_a_usar}` ({size_mb:.1f} MB)\n✂️ Dividiendo si es necesario...")

        partes = await asyncio.to_thread(dividir_archivo, ruta, config["zip_size_mb"])
        await message.reply(f"☁️ Subiendo {len(partes)} parte(s) a toDus...")

        await subir_y_enviar(partes, caption, destino)
        await message.reply(f"✅ Enviado a `{destino}` ({len(partes)} parte(s)).")
    except Exception as e:
        logger.error(f"Error archivo: {e}")
        await message.reply(f"❌ Error: {str(e)[:150]}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ========== MANEJO DE ENLACES DIRECTOS ==========
@app.on_message(filters.text & filters.regex(r"^https?://") & filters.private)
@solo_admin
async def handle_url(_, message: Message):
    destino = config.get("destino")
    if not destino:
        await message.reply("❌ Primero configura tu destino con `/destino <numero>`.")
        return

    url = message.text.strip()
    await message.reply("🔗 Descargando enlace a máxima velocidad...")
    tmpdir = Path(tempfile.mkdtemp(prefix="todus_url_"))
    try:
        r = requests.get(url, stream=True, timeout=60)
        r.raise_for_status()
        nombre = url.split("/")[-1].split("?")[0] or "archivo"
        ruta = tmpdir / nombre

        with open(ruta, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                f.write(chunk)

        size_mb = ruta.stat().st_size / (1024 * 1024)
        await message.reply(f"📦 `{nombre}` ({size_mb:.1f} MB)\n✂️ Dividiendo...")

        partes = await asyncio.to_thread(dividir_archivo, ruta, config["zip_size_mb"])
        await message.reply(f"☁️ Subiendo {len(partes)} parte(s) a toDus...")

        await subir_y_enviar(partes, nombre, destino)
        await message.reply(f"✅ Enviado a `{destino}`.")
    except Exception as e:
        logger.error(f"Error URL: {e}")
        await message.reply(f"❌ Error: {str(e)[:150]}")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

if __name__ == "__main__":
    logger.info("🚀 Bot personal iniciado")
    app.run()
