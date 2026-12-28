#!/usr/bin/env python3
import os, re, json, asyncio, tempfile, shutil, time, threading, logging
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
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

# Forzamos 1 worker para evitar concurrencia y 403
UPLOAD_WORKERS = int(os.environ.get("UPLOAD_WORKERS") or 1)
UPLOAD_WORKERS = max(1, min(4, UPLOAD_WORKERS))

CONFIG_FILE = "user_config.json"
DEFAULT_CONFIG = {"destino": "", "zip_size_mb": 2048, "use_original_name": True, "send_mode": "both"}

def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE) as f: return {**DEFAULT_CONFIG, **json.load(f)}
        except: pass
    return DEFAULT_CONFIG.copy()

def save_config(cfg):
    with open(CONFIG_FILE, "w") as f: json.dump(cfg, f, indent=2)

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
        "`/destino <numero>` — Tu número toDus\n"
        "`/zip <MB>` — Tamaño de partición (50–2048)\n"
        "`/name` — Alternar nombre original ↔ caption\n"
        "`/mode <link|todus|both>` — Qué enviar\n"
        "`/config` — Ver configuración"
    )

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

@app_bot.on_message(filters.command("mode") & filters.private)
@solo_admin
async def cmd_mode(_, message):
    args = message.text.split(maxsplit=1)
    if len(args) < 2: await message.reply("❌ Uso: `/mode link|todus|both`"); return
    mode = args[1].strip().lower()
    if mode not in ("link", "todus", "both"): await message.reply("❌ Modo inválido."); return
    config["send_mode"] = mode; save_config(config)
    await message.reply(f"✅ Modo: **{mode}**")

@app_bot.on_message(filters.command("config") & filters.private)
@solo_admin
async def cmd_config(_, message):
    modo_nombre = "nombre original" if config.get("use_original_name", True) else "caption"
    await message.reply(
        f"📱 **Configuración**\n\n"
        f"📦 Partición: `{config['zip_size_mb']} MB`\n"
        f"📛 Nombre: `{modo_nombre}`\n"
        f"📤 Envío: `{config.get('send_mode', 'both')}`\n"
        f"🎯 Destino: `{config['destino'] or 'No configurado'}`\n\n"
        f"⚙️ Workers: `{UPLOAD_WORKERS}`"
    )

# ========== PROGRESO ==========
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

class GlobalProgress:
    def __init__(self, message, total_bytes, loop, ud_type="☁️ Subiendo a toDus"):
        self.message = message
        self.total_bytes = total_bytes
        self.loop = loop
        self.ud_type = ud_type
        self._lock = threading.Lock()
        self._part_max = {}
        self._start = time.time()
        self._last_edit = 0
        self._last_percent = -100.0
        self._finished = False

    def make_callback(self, part_id):
        def cb(current, total):
            self.update(part_id, current)
        return cb

    def update(self, part_id, current):
        with self._lock:
            prev = self._part_max.get(part_id, 0)
            if current > prev: self._part_max[part_id] = current
            total_now = sum(self._part_max.values())
        percent = (total_now * 100 / self.total_bytes) if self.total_bytes else 0
        is_done = total_now >= self.total_bytes
        now = time.time()
        if not is_done:
            if now - self._last_edit < PROGRESS_UPDATE_INTERVAL: return
            if abs(percent - self._last_percent) < 1.5: return
        elif self._finished: return
        with self._lock:
            self._last_edit = now
            self._last_percent = percent
        elapsed = now - self._start
        speed = total_now / elapsed if elapsed > 0 else 0
        eta = (self.total_bytes - total_now) / speed if speed > 0 else 0
        text = _format_progress(self.ud_type, total_now, self.total_bytes, speed, eta)
        asyncio.run_coroutine_threadsafe(self._safe_edit(text), self.loop)
        if is_done: self._finished = True

    async def _safe_edit(self, text):
        try: await self.message.edit_text(text)
        except MessageNotModified: pass
        except FloodWait as e: await asyncio.sleep(e.value + 1)

    def force_complete(self):
        with self._lock: self._finished = True
        elapsed = time.time() - self._start
        speed = self.total_bytes / elapsed if elapsed > 0 else 0
        text = _format_progress(self.ud_type, self.total_bytes, self.total_bytes, speed, 0)
        asyncio.run_coroutine_threadsafe(self._safe_edit(text), self.loop)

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

def _subir_parte_sync(todus, parte, callback):
    """Sube una parte con todus-sdk. Reintenta hasta 3 veces."""
    last_err = None
    for attempt in range(3):
        try:
            if hasattr(todus, "upload_file_path"):
                try:
                    return todus.upload_file_path(
                        str(parte), FileType.FILE, progress_callback=callback, file_name=parte.name
                    )
                except TypeError:
                    pass
            data = parte.read_bytes()
            try:
                return todus.upload_file(
                    data, FileType.FILE, progress_callback=callback, file_name=parte.name
                )
            except TypeError:
                return todus.upload_file(data, FileType.FILE, None, parte.name)
        except Exception as e:
            last_err = e
            logger.warning(f"Intento {attempt+1} fallido para {parte.name}: {e}")
            time.sleep(2)
    raise last_err

def _resolver_url_real(todus, url_corta):
    for name in ("get_real_download_url", "resolve_url", "get_download_url", "get_file_url"):
        if hasattr(todus, name):
            try: return getattr(todus, name)(url_corta)
            except Exception as e: logger.warning(f"{name} falló: {e}")
    return url_corta

async def subir_y_enviar_paralelo(partes, caption, destino, status_msg, total_mb):
    todus = get_todus()
    send_mode = config.get("send_mode", "both")
    loop = asyncio.get_running_loop()
    total_bytes = sum(p.stat().st_size for p in partes)
    progress = GlobalProgress(status_msg, total_bytes, loop, "☁️ Subiendo a toDus")

    urls = {}
    errors = []

    # ⚡ Workers=1 por defecto para evitar concurrencia y 403
    with ThreadPoolExecutor(max_workers=UPLOAD_WORKERS) as executor:
        futuros = {
            executor.submit(_subir_parte_sync, todus, parte, progress.make_callback(parte.name)): parte
            for parte in partes
        }
        for futuro in as_completed(futuros):
            parte = futuros[futuro]
            try:
                url_corta = futuro.result()
                url_real = _resolver_url_real(todus, url_corta)
                urls[parte.name] = url_real
                logger.info(f"✅ Subida {parte.name} -> {url_real}")
            except Exception as e:
                logger.error(f"❌ Error subiendo {parte.name}: {e}")
                errors.append((parte.name, str(e)))

    if not errors: progress.force_complete()

    if errors:
        try:
            await status_msg.edit_text(
                f"❌ Error en {len(errors)} de {len(partes)} parte(s).\n"
                f"```{errors[0][0]}: {errors[0][1][:100]}```"
            )
        except Exception: pass
        return []

    enlaces_ordenados = [urls[p.name] for p in partes if p.name in urls]

    # Enviar a toDus si el modo lo permite
    if send_mode in ("todus", "both") and destino:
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

    try: await status_msg.edit_text("\n\n".join(bloques))
    except MessageNotModified: pass
    return enlaces_ordenados

# ========== ARCHIVOS ==========
@app_bot.on_message(
    (filters.document | filters.video | filters.audio | filters.photo | filters.voice) & filters.private
)
@solo_admin
async def handle_file(_, message):
    send_mode = config.get("send_mode", "both")
    destino = config.get("destino")
    if send_mode in ("todus", "both") and not destino:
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

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) ({UPLOAD_WORKERS} worker)...")
        await subir_y_enviar_paralelo(partes, caption, destino or "", status_msg, size_mb)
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
    send_mode = config.get("send_mode", "both")
    destino = config.get("destino")
    if send_mode in ("todus", "both") and not destino:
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

        await status_msg.edit_text(f"☁️ Subiendo {len(partes)} parte(s) ({UPLOAD_WORKERS} worker)...")
        await subir_y_enviar_paralelo(partes, nombre, destino or "", status_msg, size_mb)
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
    logger.info(f"⚡ Workers: {UPLOAD_WORKERS}")
    app_bot.run()
