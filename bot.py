#!/usr/bin/env python3
import os
import re
import json
import asyncio
import tempfile
import shutil
import time
import threading
import logging
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import quote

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

UPLOAD_WORKERS = int(os.environ.get("UPLOAD_WORKERS") or 2)
UPLOAD_WORKERS = max(1, min(10, UPLOAD_WORKERS))

logger.info(f"⚡ UPLOAD_WORKERS = {UPLOAD_WORKERS}")

CONFIG_FILE = "user_config.json"
DEFAULT_CONFIG = {
    "destino": "",
    "zip_size_mb": 2048,
    "use_original_name": True,
    "send_mode": "both",
}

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

# ========== USER ID DE TODUS ==========
# El user_id para el bucket S3 es el número sin el prefijo 53
def get_todus_user_id() -> str:
    phone = TODUS_PHONE.strip()
    if phone.startswith("53"):
        return phone[2:]
    return phone

TODUS_USER_ID = get_todus_user_id()
logger.info(f"🆔 ToDus user_id: {TODUS_USER_ID}")

# ========== TODUS LAZY ==========
_todus = None

def get_todus():
    global _todus
    if _todus is None:
        logger.info("🔐 Conectando a toDus...")
        client = ToDusClient2(TODUS_PHONE)
        client.login_with_phone_only()
        try:
            client.set_rate_limit(max_ops=20, window_seconds=1)
        except Exception:
            pass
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

# ========== COMANDOS (sin cambios) ==========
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
        "• `/mode <link|todus|both>` — Qué enviar\n"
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

@app_bot.on_message(filters.command("mode") & filters.private)
@solo_admin
async def cmd_mode(_, message: Message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2:
        await message.reply("❌ Uso: `/mode link|todus|both`")
        return
    mode = args[1].strip().lower()
    if mode not in ("link", "todus", "both"):
        await message.reply("❌ Modo inválido. Usa: `link`, `todus` o `both`")
        return
    config["send_mode"] = mode
    save_config(config)
    await message.reply(f"✅ Modo de envío: **{mode}**")

@app_bot.on_message(filters.command("config") & filters.private)
@solo_admin
async def cmd_config(_, message: Message):
    modo_nombre = "nombre original" if config.get("use_original_name", True) else "caption"
    texto = (
        "📱 **Configuración actual**\n\n"
        f"📦 Tamaño de partición: `{config['zip_size_mb']} MB`\n"
        f"📛 Modo de nombre: `{modo_nombre}`\n"
        f"📤 Modo de envío: `{config.get('send_mode', 'both')}`\n"
        f"🎯 Destino toDus: `{config['destino'] or 'No configurado'}`\n\n"
        f"⚙️ **Ajustes del servidor** (via env)\n"
        f"⚡ Workers paralelos: `{UPLOAD_WORKERS}`\n"
        f"🆔 User ID S3: `{TODUS_USER_ID}`\n\n"
        "Cambiar con:\n"
        "`/destino <numero>`\n"
        "`/zip <MB>`\n"
        "`/name`\n"
        "`/mode <link|todus|both>`"
    )
    await message.reply(texto)

# ========== PROGRESO ==========
PROGRESS_UPDATE_INTERVAL = 4
_progress_state = {}

def _fmt_size(bytes_num: float) -> str:
    for unit in ["B", "KB", "MB", "GB"]:
        if bytes_num < 1024:
            return f"{bytes_num:.1f}{unit}"
        bytes_num /= 1024
    return f"{bytes_num:.1f}TB"

def _build_bar(percent: float, width: int = 12) -> str:
    filled = int(width * percent / 100)
    return "█" * filled + "░" * (width - filled)

def _format_progress_text(ud_type: str, current: int, total: int, speed_bps: float, eta_seconds: float) -> str:
    percent = (current / total * 100) if total else 0
    bar = _build_bar(percent)
    speed_mb = speed_bps / (1024 * 1024)
    if eta_seconds > 0 and eta_seconds < 86400 * 30:
        eta_str = f"{int(eta_seconds // 60)}m {int(eta_seconds % 60)}s"
    else:
        eta_str = "∞"
    return (
        f"**{ud_type}**\n"
        f"`{bar}` **{percent:.1f}%**\n"
        f"📦 `{_fmt_size(current)}` / `{_fmt_size(total)}`\n"
        f"⚡ `{speed_mb:.2f} MB/s`  |  ⏱️ `{eta_str}`"
    )

async def tg_progress_callback(current: int, total: int, message: Message, ud_type: str):
    if total == 0:
        return
    msg_id = message.id
    now = time.time()
    state = _progress_state.setdefault(msg_id, {'start_time': now, 'last_update': 0})
    if current < total and (now - state['last_update']) < PROGRESS_UPDATE_INTERVAL:
        return
    elapsed = now - state['start_time']
    speed_bps = current / elapsed if elapsed > 0 else 0
    eta = (total - current) / speed_bps if speed_bps > 0 else 0
    text = _format_progress_text(ud_type, current, total, speed_bps, eta)
    try:
        await message.edit_text(text)
    except MessageNotModified:
        pass
    except FloodWait as e:
        await asyncio.sleep(e.value + 1)
    state['last_update'] = now
    if current >= total:
        _progress_state.pop(msg_id, None)

class GlobalProgress:
    def __init__(self, message: Message, total_bytes: int, loop, ud_type: str = "☁️ Subiendo a toDus"):
        self.message = message
        self.total_bytes = total_bytes
        self.loop = loop
        self.ud_type = ud_type
        self._lock = threading.Lock()
        self._part_max = {}
        self._start_time = time.time()
        self._last_edit = 0
        self._last_edit_percent = -100.0
        self._finished = False

    def make_callback(self, part_id: str):
        def cb(current: int, total: int):
            self.update(part_id, current)
        return cb

    def update(self, part_id: str, current: int):
        with self._lock:
            prev = self._part_max.get(part_id, 0)
            if current > prev:
                self._part_max[part_id] = current
            total_now = sum(self._part_max.values())

        percent = (total_now * 100 / self.total_bytes) if self.total_bytes else 0
        is_done = total_now >= self.total_bytes
        now = time.time()
        if not is_done:
            if now - self._last_edit < PROGRESS_UPDATE_INTERVAL:
                return
            if abs(percent - self._last_edit_percent) < 1.5:
                return
        elif self._finished:
            return

        with self._lock:
            self._last_edit = now
            self._last_edit_percent = percent

        elapsed = now - self._start_time
        speed_bps = total_now / elapsed if elapsed > 0 else 0
        eta = (self.total_bytes - total_now) / speed_bps if speed_bps > 0 else 0
        text = _format_progress_text(self.ud_type, total_now, self.total_bytes, speed_bps, eta)
        asyncio.run_coroutine_threadsafe(self._safe_edit(text), self.loop)
        if is_done:
            self._finished = True

    async def _safe_edit(self, text: str):
        try:
            await self.message.edit_text(text)
        except MessageNotModified:
            pass
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)

    def force_complete(self):
        with self._lock:
            self._finished = True
        elapsed = time.time() - self._start_time
        speed_bps = self.total_bytes / elapsed if elapsed > 0 else 0
        text = _format_progress_text(self.ud_type, self.total_bytes, self.total_bytes, speed_bps, 0)
        asyncio.run_coroutine_threadsafe(self._safe_edit(text), self.loop)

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

# ========== SUBIDA DIRECTA A S3 (SIN PRE-FIRMA) ==========
def _subir_parte_s3(parte: Path, callback) -> str:
    """
    Sube una parte directamente a s3.todus.cu/stream con PUT anónimo.
    Formato obligatorio: users/df/<user_id>/<filename>
    """
    filename = quote(parte.name, safe="")
    url = f"https://s3.todus.cu/stream/users/df/{TODUS_USER_ID}/{filename}"

    total = parte.stat().st_size
    uploaded = 0
    chunk_size = 1024 * 1024  # 1 MB

    headers = {
        "Content-Type": "application/octet-stream",
        "Content-Length": str(total),
    }

    with open(parte, "rb") as f:
        def reader():
            nonlocal uploaded
            while True:
                chunk = f.read(chunk_size)
                if not chunk:
                    break
                uploaded += len(chunk)
                callback(uploaded, total)
                yield chunk

        resp = requests.put(url, data=reader(), headers=headers, timeout=600)
        resp.raise_for_status()

    # Verificar que el objeto persistió (opcional, pero recomendado)
    try:
        head = requests.head(url, timeout=30)
        if head.status_code != 200:
            logger.warning(f"HEAD post-subida devolvió {head.status_code} para {url}")
    except Exception as e:
        logger.warning(f"HEAD check falló: {e}")

    logger.info(f"✅ Subida S3 OK: {url}")
    return url

async def subir_y_enviar_paralelo(partes: list[Path], caption: str, destino: str, status_msg: Message, total_mb: float):
    send_mode = config.get("send_mode", "both")
    loop = asyncio.get_running_loop()

    total_bytes = sum(p.stat().st_size for p in partes)
    progress = GlobalProgress(status_msg, total_bytes, loop, "☁️ Subiendo a toDus")

    urls = {}
    errors = []

    with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as executor:
        futuros = {
            executor.submit(_subir_parte_s3, parte, progress.make_callback(parte.name)): parte
            for parte in partes
        }
        for futuro in as_completed(futuros):
            parte = futuros[futuro]
            try:
                url_real = futuro.result()
                urls[parte.name] = url_real
            except Exception as e:
                logger.error(f"❌ Error subiendo {parte.name}: {e}")
                errors.append((parte.name, str(e)))

    if not errors:
        progress.force_complete()

    if errors:
        try:
            await status_msg.edit_text(
                f"❌ Error en {len(errors)} de {len(partes)} parte(s).\n"
                f"```{errors[0][0]}: {errors[0][1][:100]}```"
            )
        except Exception:
            pass
        return []

    enlaces_ordenados = [urls[p.name] for p in partes if p.name in urls]

    # Enviar a toDus si el modo lo permite (usando la URL directa de S3)
    if send_mode in ("todus", "both") and destino:
        todus = get_todus()
        for i, (parte, url_real) in enumerate(zip(partes, enlaces_ordenados), 1):
            etiqueta = f"{caption} — Parte {i}/{len(partes)}" if len(partes) > 1 else caption
            file_size = parte.stat().st_size
            try:
                await asyncio.to_thread(
                    todus.send_file_message,
                    destino, url_real, FileType.FILE, etiqueta, parte.name, file_size,
                )
            except Exception as e:
                logger.warning(f"No se pudo enviar mensaje a toDus: {e}")

    bloques = []
    if send_mode in ("link", "both"):
        if len(enlaces_ordenados) == 1:
            bloques.append(f"✅ **Enlace de descarga directa:**\n`{enlaces_ordenados[0]}`")
        else:
            bloques.append(
                "✅ **Enlaces de descarga directa:**\n"
                + "\n".join(f"`Parte {i}:` {u}" for i, u in enumerate(enlaces_ordenados, 1))
            )
    if send_mode in ("todus", "both") and destino:
        bloques.append(f"📱 **Enviado a toDus:** `{destino}`")
    bloques.append(f"📦 Total: {total_mb:.1f} MB · {len(partes)} parte(s)")

    try:
        await status_msg.edit_text("\n\n".join(bloques))
    except MessageNotModified:
        pass
    return enlaces_ordenados

# ========== ARCHIVOS ==========
@app_bot.on_message(
    (filters.document | filters.video | filters.audio | filters.photo | filters.voice)
    & filters.private
)
@solo_admin
async def handle_file(_, message: Message):
    send_mode = config.get("send_mode", "both")
    destino = config.get("destino")
    if send_mode in ("todus", "both") and not destino:
        await message.reply("❌ Primero configura tu destino con `/destino <numero>`.")
        return

    status_msg = await message.reply("⏳ **Iniciando proceso...**")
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

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) en paralelo ({UPLOAD_WORKERS} workers)...")
        await subir_y_enviar_paralelo(partes, caption, destino or "", status_msg, size_mb)

    except Exception as e:
        logger.error(f"Error archivo: {e}")
        try:
            await status_msg.edit_text(f"❌ Error: `{str(e)[:150]}`")
        except Exception:
            pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ========== URLS ==========
@app_bot.on_message(filters.text & filters.regex(r"^https?://") & filters.private)
@solo_admin
async def handle_url(_, message: Message):
    send_mode = config.get("send_mode", "both")
    destino = config.get("destino")
    if send_mode in ("todus", "both") and not destino:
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
        start_time = time.time()
        last_update = 0

        with open(ruta, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.time()
                    if total_size and (now - last_update >= PROGRESS_UPDATE_INTERVAL):
                        elapsed = now - start_time
                        speed = downloaded / elapsed if elapsed > 0 else 0
                        eta = (total_size - downloaded) / speed if speed > 0 else 0
                        text = _format_progress_text("📥 Descargando enlace", downloaded, total_size, speed, eta)
                        try:
                            await status_msg.edit_text(text)
                        except MessageNotModified:
                            pass
                        last_update = now

        size_mb = ruta.stat().st_size / (1024 * 1024)
        await status_msg.edit_text(f"📦 `{nombre}` ({size_mb:.1f} MB)\n✂️ Dividiendo...")
        partes = await asyncio.to_thread(dividir_archivo, ruta, config["zip_size_mb"])

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) en paralelo ({UPLOAD_WORKERS} workers)...")
        await subir_y_enviar_paralelo(partes, nombre, destino or "", status_msg, size_mb)

    except Exception as e:
        logger.error(f"Error URL: {e}")
        try:
            await status_msg.edit_text(f"❌ Error: `{str(e)[:150]}`")
        except Exception:
            pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ========== URLS ==========
@app_bot.on_message(filters.text & filters.regex(r"^https?://") & filters.private)
@solo_admin
async def handle_url(_, message: Message):
    send_mode = config.get("send_mode", "both")
    destino = config.get("destino")
    if send_mode in ("todus", "both") and not destino:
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
        start_time = time.time()
        last_update = 0

        with open(ruta, "wb") as f:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.time()
                    if total_size and (now - last_update >= PROGRESS_UPDATE_INTERVAL):
                        elapsed = now - start_time
                        speed = downloaded / elapsed if elapsed > 0 else 0
                        eta = (total_size - downloaded) / speed if speed > 0 else 0
                        text = _format_progress_text("📥 Descargando enlace", downloaded, total_size, speed, eta)
                        try:
                            await status_msg.edit_text(text)
                        except MessageNotModified:
                            pass
                        last_update = now

        size_mb = ruta.stat().st_size / (1024 * 1024)
        await status_msg.edit_text(f"📦 `{nombre}` ({size_mb:.1f} MB)\n✂️ Dividiendo...")
        partes = await asyncio.to_thread(dividir_archivo, ruta, config["zip_size_mb"])

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) en paralelo ({UPLOAD_WORKERS} workers)...")
        await subir_y_enviar_paralelo(partes, nombre, destino or "", status_msg, size_mb)

    except Exception as e:
        logger.error(f"Error URL: {e}")
        try:
            await status_msg.edit_text(f"❌ Error: `{str(e)[:150]}`")
        except Exception:
            pass
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)

# ========== SERVIDOR HTTP FALSO ==========
flask_app = Flask(__name__)

@flask_app.route("/")
def health():
    return "Bot toDus activo", 200

def run_flask():
    flask_app.run(host="0.0.0.0", port=PORT, use_reloader=False)

# ========== MAIN ==========
if __name__ == "__main__":
    threading.Thread(target=run_flask, daemon=True).start()
    logger.info(f"🌐 Flask escuchando en puerto {PORT}")
    logger.info(f"⚡ Workers paralelos: {UPLOAD_WORKERS}")
    logger.info(f"🆔 User ID S3: {TODUS_USER_ID}")
    logger.info("🚀 Bot de Telegram iniciado")
    app_bot.run()