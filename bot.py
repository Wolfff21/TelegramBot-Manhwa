#!/usr/bin/env python3
import os, sys, time, asyncio, tempfile, threading, json, re
import requests, img2pdf, unicodedata, shutil, concurrent.futures
from io import BytesIO
from PIL import Image
from flask import Flask, request
from pyppeteer import launch
from pyppeteer_stealth import stealth
from pyrogram import Client
import logging

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ========== ENV ==========
TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
ADMIN_ID = int(os.environ.get("ADMIN_ID", 0))
GROUP_ID = int(os.environ.get("GROUP_ID", 0))
GROUP_LINK = os.environ.get("GROUP_LINK", "").strip()
API_ID = os.environ.get("API_ID")
API_HASH = os.environ.get("API_HASH")

if not TOKEN or not API_ID or not API_HASH or not ADMIN_ID:
    logger.error("❌ Faltan variables de entorno críticas")
    sys.exit(1)

API_URL = f"https://api.telegram.org/bot{TOKEN}"
TEMP_DIR = '/tmp/manhwa_bot'
os.makedirs(TEMP_DIR, exist_ok=True)

# ========== ESTADO ==========
user_sessions = {}
download_semaphore = threading.Semaphore(2)

# ========== CONFIG ==========
CONFIG_FILE = 'sites.json'
DEFAULT_CONFIG = {
    "sites": {},
    "support_message_id": None,
    "settings": {
        "global_maintenance": False,
        "user_agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "max_images": 0,
        "download_delay": 0.5,
        "doh_enabled": True
    }
}

def load_config():
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, 'r') as f:
                conf = json.load(f)
            if "settings" not in conf:
                conf["settings"] = {}
            for k, v in DEFAULT_CONFIG["settings"].items():
                conf["settings"].setdefault(k, v)
            conf.setdefault("support_message_id", None)
            return conf
        except Exception as e:
            logger.error(f"Error leyendo config: {e}")
    return json.loads(json.dumps(DEFAULT_CONFIG))

def save_config(config):
    with open(CONFIG_FILE, 'w') as f:
        json.dump(config, f, indent=2)

CONFIG = load_config()

# ========== TELEGRAM HELPERS ==========
def escape_md(text):
    if not text:
        return ""
    return re.sub(r'([_*\[\]`])', r'\\\1', str(text))

def _tg_request(method, payload, allow_plain_fallback=True):
    try:
        r = requests.post(f"{API_URL}/{method}", json=payload, timeout=10)
        resp = r.json()
        if not resp.get('ok') and allow_plain_fallback and payload.get('parse_mode'):
            desc = resp.get('description', '')
            if 'parse' in desc.lower() or 'entity' in desc.lower():
                payload2 = payload.copy()
                payload2.pop('parse_mode', None)
                r = requests.post(f"{API_URL}/{method}", json=payload2, timeout=10)
                resp = r.json()
        return resp
    except Exception as e:
        logger.error(f"{method} error: {e}")
        return {'ok': False, 'description': str(e)}

def send_message(chat_id, text, reply_markup=None):
    payload = {'chat_id': chat_id, 'text': text, 'parse_mode': 'Markdown', 'disable_web_page_preview': True}
    if reply_markup:
        payload['reply_markup'] = reply_markup
    resp = _tg_request('sendMessage', payload)
    if not resp.get('ok'):
        logger.error(f"❌ sendMessage: {resp.get('description')}")

def edit_message(chat_id, message_id, text, reply_markup=None):
    payload = {'chat_id': chat_id, 'message_id': message_id, 'text': text, 'parse_mode': 'Markdown', 'disable_web_page_preview': True}
    if reply_markup:
        payload['reply_markup'] = reply_markup
    resp = _tg_request('editMessageText', payload)
    if not resp.get('ok'):
        desc = resp.get('description', '')
        if 'message is not modified' not in desc:
            logger.error(f"❌ editMessage: {desc}")

def edit_message_safe(chat_id, message_id, text):
    payload = {
        'chat_id': chat_id,
        'message_id': message_id,
        'text': text,
        'parse_mode': 'Markdown',
        'disable_web_page_preview': True
    }
    resp = _tg_request('editMessageText', payload)
    if resp.get('ok'):
        return True
    desc = resp.get('description', '')
    if 'message is not modified' in desc:
        return True
    return False

def answer_callback(callback_id):
    try:
        requests.post(f"{API_URL}/answerCallbackQuery", json={'callback_query_id': callback_id}, timeout=5)
    except:
        pass

def format_filename(title):
    if not title:
        return "Capitulo"
    clean = unicodedata.normalize('NFKD', title).encode('ASCII', 'ignore').decode('utf-8')
    clean = clean.strip().replace(' ', '_')
    for c in '<>:"/\\|?*':
        clean = clean.replace(c, '')
    return re.sub(r'_+', '_', clean)[:60].rstrip('_')

# ========== MENSAJE DE SITIOS EN EL GRUPO ==========
def build_sites_message():
    sites = list(CONFIG['sites'].values())
    if not sites:
        return "🌐 **Sitios disponibles:**\n\n📭 Todavía no hay sitios configurados."

    header = "🌐 **Sitios disponibles:**\n\n"
    footer = "\n\n📥 Envíame un enlace de capítulo *por privado* para descargarlo en PDF."

    MAX_TOTAL = 4000
    lines = []
    used = len(header) + len(footer)

    for i, s in enumerate(sites, 1):
        name = escape_md(s.get('name', 'Sitio'))
        pattern = str(s.get('url_pattern', '')).replace('`', "'")
        line = f"{i}. **{name}** — `{pattern}`"

        if used + len(line) + 1 > MAX_TOTAL:
            remaining = len(sites) - (i - 1)
            lines.append(f"\n_... y {remaining} más_")
            break

        lines.append(line)
        used += len(line) + 1

    return header + "\n".join(lines) + footer

def update_support_message():
    if not GROUP_ID:
        logger.info("GROUP_ID no configurado. Omitiendo mensaje de sitios.")
        return

    text = build_sites_message()
    msg_id = CONFIG.get('support_message_id')

    if msg_id:
        if edit_message_safe(GROUP_ID, msg_id, text):
            logger.info("✅ Mensaje de sitios actualizado en el grupo.")
            return
        logger.warning("⚠️ No se pudo editar el mensaje del grupo. Enviando uno nuevo...")

    payload = {
        'chat_id': GROUP_ID,
        'text': text,
        'parse_mode': 'Markdown',
        'disable_web_page_preview': True
    }
    resp = _tg_request('sendMessage', payload)
    if resp.get('ok'):
        new_id = resp['result']['message_id']
        CONFIG['support_message_id'] = new_id
        save_config(CONFIG)
        logger.info(f"✅ Nuevo mensaje de sitios enviado (id={new_id}).")
    else:
        logger.error(f"❌ Fallo al enviar mensaje de sitios: {resp.get('description')}")

def refresh_support_message_async():
    threading.Thread(target=update_support_message).start()

# ========== SCRAPING ==========
def get_image_urls(url, site_config):
    async def fetch():
        browser = None
        try:
            launch_args = [
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-dev-shm-usage'
            ]

            if CONFIG['settings'].get('doh_enabled', True):
                launch_args += [
                    '--enable-features=DnsOverHttps',
                    '--dns-over-https-templates=https://cloudflare-dns.com/dns-query'
                ]

            browser = await launch(
                headless=True,
                args=launch_args,
                handleSIGINT=False,
                handleSIGTERM=False,
                handleSIGHUP=False
            )
            page = await browser.newPage()
            await stealth(page)
            await page.setUserAgent(CONFIG['settings'].get('user_agent'))
            await page.setViewport({'width': 1920, 'height': 1080})

            try:
                await page.goto(url, {'waitUntil': 'networkidle2', 'timeout': 60000})
            except Exception as e:
                logger.warning(f"Timeout de red: {e}")

            title = await page.title()
            if "Just a moment" in title or "Cloudflare" in title or "Attention Required" in title:
                await browser.close()
                return title, [], 'blocked'

            scroll_selector = site_config.get('scroll_selector', site_config['image_selector'])
            prev_count, repeats = 0, 0

            for _ in range(50):
                await page.evaluate('window.scrollTo(0, document.body.scrollHeight)')
                await asyncio.sleep(1.5)
                count = await page.evaluate(f"() => document.querySelectorAll(`{scroll_selector}`).length")
                if count == prev_count:
                    repeats += 1
                    if repeats >= 5:
                        break
                else:
                    repeats = 0
                    prev_count = count

            await asyncio.sleep(2)
            img_sel = site_config['image_selector']
            urls = await page.evaluate(f"""() => {{
                return Array.from(document.querySelectorAll(`{img_sel}`))
                    .map(img => img.src || img.getAttribute('data-src') || img.getAttribute('data-original'))
                    .filter(src => src && src.startsWith('http'));
            }}""")

            title = await page.title()
            await browser.close()
            return title, urls, 'active'

        except Exception as e:
            logger.error(f"❌ Error Pyppeteer: {e}")
            if browser:
                try:
                    await browser.close()
                except:
                    pass
            return None, None, 'error'

    return asyncio.run(fetch())

# ========== DESCARGA ==========
def download_single_image(idx, img_url, tmpdir, delay):
    for attempt in range(3):
        try:
            time.sleep(delay if attempt == 0 else delay * 2)
            headers = {'User-Agent': CONFIG['settings'].get('user_agent')}
            resp = requests.get(img_url, headers=headers, timeout=30)
            resp.raise_for_status()
            img = Image.open(BytesIO(resp.content))
            if img.mode in ("RGBA", "P"):
                img = img.convert("RGB")
            img_path = os.path.join(tmpdir, f"{idx:04d}.jpg")
            img.save(img_path, "JPEG", quality=95)
            return img_path
        except Exception as e:
            logger.warning(f"Intento {attempt+1} img {idx}: {e}")
    return None

def download_and_pdf(image_urls, title, chat_id, message_id):
    clean_title = format_filename(title)
    pdf_name = f"{clean_title}.pdf"
    tmpdir = tempfile.mkdtemp(dir=TEMP_DIR)
    pdf_path = os.path.join(tmpdir, "doc.pdf")
    local_images = []

    max_images = CONFIG['settings'].get('max_images', 0)
    delay = CONFIG['settings'].get('download_delay', 0.5)

    total = len(image_urls)
    if max_images > 0 and total > max_images:
        total = max_images
        image_urls = image_urls[:max_images]

    if total == 0:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None, None, None

    completed = 0
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as executor:
        futures = {
            executor.submit(download_single_image, i, u, tmpdir, delay): i
            for i, u in enumerate(image_urls, 1)
        }
        for future in concurrent.futures.as_completed(futures):
            completed += 1
            r = future.result()
            if r:
                local_images.append(r)
            if completed % 5 == 0 or completed == total:
                edit_message(chat_id, message_id, f"📥 Descargando...\n🖼️ {completed}/{total}")

    if not local_images:
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None, None, None

    local_images.sort()
    edit_message(chat_id, message_id, "📄 Convirtiendo a PDF...")

    try:
        with open(pdf_path, "wb") as f:
            f.write(img2pdf.convert(local_images))
        return pdf_path, pdf_name, tmpdir
    except Exception as e:
        logger.error(f"PDF: {e}")
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None, None, None

# ========== PYROGRAM ==========
async def send_file_pyrogram(chat_id, file_path, file_name, caption):
    async with Client(
        "my_bot_session",
        api_id=int(API_ID),
        api_hash=API_HASH,
        bot_token=TOKEN,
        in_memory=True
    ) as app:
        await app.send_document(
            chat_id=chat_id,
            document=file_path,
            file_name=file_name,
            caption=caption,
            timeout=1200  # 20 min para archivos grandes (100–120 MB+)
        )

# ========== PROCESO DE DESCARGA ==========
def process_download(chat_id, message_id, url):
    if not download_semaphore.acquire(blocking=False):
        edit_message(
            chat_id, message_id,
            "⏳ **Servidor ocupado**\n\n"
            "Ya hay 2 descargas en curso. Por favor, intenta de nuevo en unos minutos."
        )
        user_sessions.pop(chat_id, None)
        return

    tmpdir = None
    try:
        if CONFIG['settings'].get('global_maintenance', False):
            edit_message(chat_id, message_id, "🚧 Bot en mantenimiento.")
            return

        site_config = next((s for s in CONFIG['sites'].values() if s['url_pattern'] in url), None)
        if not site_config:
            edit_message(chat_id, message_id, "❌ Sitio no soportado.")
            return

        edit_message(chat_id, message_id, f"🔍 Extrayendo de {escape_md(site_config['name'])}...")
        title, image_urls, status = get_image_urls(url, site_config)

        if status == 'blocked':
            edit_message(chat_id, message_id, "🟠 **Bloqueado por Cloudflare**\nEl sitio está protegiendo sus imágenes.")
            return

        if not image_urls:
            edit_message(chat_id, message_id, "❌ No se encontraron imágenes en este capítulo.")
            return

        pdf_path, pdf_name, tmpdir = download_and_pdf(image_urls, title, chat_id, message_id)
        if not pdf_path:
            edit_message(chat_id, message_id, "❌ Error creando el PDF.")
            return

        file_size_mb = os.path.getsize(pdf_path) / (1024 * 1024)
        logger.info(f"📦 PDF generado: {pdf_name} ({file_size_mb:.1f} MB, {len(image_urls)} págs)")

        edit_message(chat_id, message_id, f"☁️ Subiendo a Telegram...\n📦 `{file_size_mb:.1f} MB`")

        try:
            asyncio.run(send_file_pyrogram(
                chat_id, pdf_path, pdf_name,
                f"✅ **{escape_md(title)}**\n📦 {file_size_mb:.1f} MB"
            ))
            edit_message(chat_id, message_id, f"✅ **Enviado**\n📁 `{pdf_name}`\n📦 `{file_size_mb:.1f} MB`")
        except Exception as e:
            logger.error(f"❌ Pyrogram: {e}")
            edit_message(chat_id, message_id, f"❌ Fallo al subir: `{str(e)[:150]}`")

    except Exception as e:
        logger.error(f"Error general: {e}")
    finally:
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        download_semaphore.release()
        user_sessions.pop(chat_id, None)

# ========== PANELES ==========
def show_admin_panel(chat_id, message_id):
    kb = {'inline_keyboard': [
        [{'text': '📥 Backup Configuración', 'callback_data': 'backup_manual'}],
        [{'text': '📋 Ver Sitios', 'callback_data': 'show_sites'}],
        [{'text': '⚙️ Ajustes del Motor', 'callback_data': 'engine_settings'}],
        [{'text': '🌐 Actualizar Mensaje del Grupo', 'callback_data': 'update_group_msg'}],
    ]}
    edit_message(chat_id, message_id, "👑 **Panel de Administrador**", kb)

def show_engine_settings(chat_id, message_id):
    max_img = CONFIG['settings'].get('max_images', 0)
    delay = CONFIG['settings'].get('download_delay', 0.5)
    doh = CONFIG['settings'].get('doh_enabled', True)
    ua = CONFIG['settings'].get('user_agent', '')
    ua_short = (ua[:35] + '...') if len(ua) > 35 else ua

    kb = {'inline_keyboard': [
        [{'text': f"🖼️ Límite Imágenes: {max_img}", 'callback_data': 'set_max_img'}],
        [{'text': f"⏱️ Retraso: {delay}s", 'callback_data': 'set_delay'}],
        [{'text': f"🖥️ User-Agent: {ua_short}", 'callback_data': 'set_ua'}],
        [{'text': f"🌐 DNS Cloudflare (DoH): {'✅ ON' if doh else '❌ OFF'}", 'callback_data': 'toggle_doh'}],
        [{'text': '🔙 Volver', 'callback_data': 'admin_panel'}]
    ]}

    txt = (
        f"⚙️ **Ajustes del Motor**\n\n"
        f"🖼️ Límite imágenes: `{max_img}`\n"
        f"⏱️ Retraso: `{delay}s`\n"
        f"🌐 DoH Cloudflare: `{'ON' if doh else 'OFF'}`\n"
        f"🖥️ User-Agent: `{ua_short}`\n\n"
        f"Comandos:\n"
        f"`/setlimit 50`\n"
        f"`/setdelay 1.5`\n"
        f"`/setua Tu_User_Agent`\n"
        f"`/doh on|off`"
    )
    edit_message(chat_id, message_id, txt, kb)

# ========== FLASK ==========
app = Flask(__name__)

@app.route(f'/webhook/{TOKEN}', methods=['POST'])
def webhook():
    global CONFIG
    update = request.json
    if not update:
        return 'ok'

    if 'message' in update and 'document' in update['message']:
        msg = update['message']
        chat_id = msg['chat']['id']
        if chat_id == ADMIN_ID and msg['document']['file_name'] == 'backup_config.json':
            fi = requests.get(f"{API_URL}/getFile?file_id={msg['document']['file_id']}").json()
            content = requests.get(f"https://api.telegram.org/file/bot{TOKEN}/{fi['result']['file_path']}").text
            try:
                new_config = json.loads(content)
                if "sites" in new_config:
                    CONFIG = new_config
                    CONFIG.setdefault("support_message_id", None)
                    CONFIG.setdefault("settings", {})
                    for k, v in DEFAULT_CONFIG["settings"].items():
                        CONFIG["settings"].setdefault(k, v)
                    save_config(CONFIG)
                    send_message(chat_id, "✅ **Configuración restaurada.**")
                    refresh_support_message_async()
            except Exception as e:
                send_message(chat_id, f"❌ Error: {e}")
        return 'ok'

    if 'callback_query' in update:
        cb = update['callback_query']
        chat_id = cb['message']['chat']['id']
        message_id = cb['message']['message_id']
        data = cb['data']
        answer_callback(cb['id'])

        if chat_id != ADMIN_ID:
            return 'ok'

        if data == 'admin_panel':
            show_admin_panel(chat_id, message_id)

        elif data == 'engine_settings':
            show_engine_settings(chat_id, message_id)

        elif data == 'show_settings':
            show_engine_settings(chat_id, message_id)

        elif data == 'set_max_img':
            send_message(chat_id, "🖼️ Envía:\n`/setlimit 50` (0 = ilimitado)")

        elif data == 'set_delay':
            send_message(chat_id, "⏱️ Envía:\n`/setdelay 1.5`")

        elif data == 'set_ua':
            send_message(chat_id, "🖥️ Envía:\n`/setua Tu_User_Agent`")

        elif data == 'toggle_doh':
            CONFIG['settings']['doh_enabled'] = not CONFIG['settings'].get('doh_enabled', True)
            save_config(CONFIG)
            show_engine_settings(chat_id, message_id)

        elif data == 'backup_manual':
            send_message(chat_id, "⏳ Generando backup...")
            tmp_path = os.path.join(TEMP_DIR, 'backup_config.json')
            with open(tmp_path, 'w') as f:
                json.dump(CONFIG, f, indent=2)
            try:
                asyncio.run(send_file_pyrogram(ADMIN_ID, tmp_path, 'backup_config.json', "💾 **Backup**"))
            except Exception as e:
                logger.error(f"Backup: {e}")

        elif data == 'show_sites':
            if not CONFIG['sites']:
                txt = "📭 Sin sitios configurados.\n\nUsa `/addsite` para agregar."
            else:
                txt = "🌐 **Sitios configurados:**\n\n"
                for k, s in CONFIG['sites'].items():
                    txt += f"• **{escape_md(s['name'])}** (`{k}`)\n  `{s['url_pattern']}`\n\n"
            edit_message(chat_id, message_id, txt,
                         {'inline_keyboard': [[{'text': '🔙 Volver', 'callback_data': 'admin_panel'}]]})

        elif data == 'update_group_msg':
            if not GROUP_ID:
                send_message(chat_id, "❌ `GROUP_ID` no está configurado en Render.")
            else:
                send_message(chat_id, "⏳ Actualizando mensaje del grupo...")
                update_support_message()
                send_message(chat_id, "✅ Listo. Revisa el grupo de soporte.")

        return 'ok'

    if 'message' in update and 'text' in update['message']:
        msg = update['message']
        chat_id = msg['chat']['id']
        text = msg['text'].strip()
        chat_type = msg['chat']['type']
        first_name = msg['from'].get('first_name', 'Usuario')

        if chat_id == ADMIN_ID:
            if text == '/admin':
                send_message(chat_id, "👑 Abriendo panel...",
                             {'inline_keyboard': [[{'text': '⚙️ Abrir Panel', 'callback_data': 'admin_panel'}]]})
                return 'ok'

            if text == '/updategroup':
                if not GROUP_ID:
                    send_message(chat_id, "❌ `GROUP_ID` no configurado.")
                else:
                    send_message(chat_id, "⏳ Actualizando mensaje del grupo...")
                    update_support_message()
                    send_message(chat_id, "✅ Listo.")
                return 'ok'

            if text.startswith('/setlimit'):
                try:
                    CONFIG['settings']['max_images'] = int(text[9:].strip())
                    save_config(CONFIG)
                    send_message(chat_id, f"✅ Límite: `{CONFIG['settings']['max_images']}`")
                except:
                    send_message(chat_id, "❌ Uso: `/setlimit 50` (0 = ilimitado)")
                return 'ok'

            if text.startswith('/setdelay'):
                try:
                    CONFIG['settings']['download_delay'] = float(text[9:].strip())
                    save_config(CONFIG)
                    send_message(chat_id, f"✅ Retraso: `{CONFIG['settings']['download_delay']}s`")
                except:
                    send_message(chat_id, "❌ Uso: `/setdelay 1.5`")
                return 'ok'

            if text.startswith('/setua'):
                ua = text[6:].strip()
                if ua:
                    CONFIG['settings']['user_agent'] = ua
                    save_config(CONFIG)
                    send_message(chat_id, "✅ User-Agent global actualizado.")
                else:
                    send_message(chat_id, "❌ Uso: `/setua Tu_User_Agent`")
                return 'ok'

            if text.startswith('/doh'):
                arg = text[4:].strip().lower()
                if arg in ('on', 'off'):
                    CONFIG['settings']['doh_enabled'] = (arg == 'on')
                else:
                    CONFIG['settings']['doh_enabled'] = not CONFIG['settings'].get('doh_enabled', True)
                save_config(CONFIG)
                state = 'ON' if CONFIG['settings']['doh_enabled'] else 'OFF'
                send_message(chat_id, f"✅ DNS Cloudflare (DoH): **{state}**")
                return 'ok'

            if text.startswith('/maintenance'):
                arg = text[12:].strip().lower()
                CONFIG['settings']['global_maintenance'] = (arg == 'on')
                save_config(CONFIG)
                send_message(chat_id, f"✅ Mantenimiento: {'ON' if CONFIG['settings']['global_maintenance'] else 'OFF'}")
                return 'ok'

            if text.startswith('/addsite'):
                parts = text[8:].strip().split('|')
                if len(parts) >= 3:
                    name, pattern, sel = parts[0].strip(), parts[1].strip(), parts[2].strip()
                    key = re.sub(r'[^a-z0-9]', '_', name.lower())
                    existed = key in CONFIG['sites']
                    CONFIG['sites'][key] = {
                        "name": name,
                        "url_pattern": pattern,
                        "image_selector": sel,
                        "scroll_selector": sel
                    }
                    save_config(CONFIG)
                    send_message(chat_id, f"✅ Sitio **{escape_md(name)}** {'actualizado' if existed else 'agregado'}.\nClave: `{key}`")
                    refresh_support_message_async()
                else:
                    send_message(chat_id, "❌ Uso:\n`/addsite Nombre | dominio.com | selector_css`")
                return 'ok'

            if text.startswith('/removesite'):
                key = text[11:].strip().lower()
                if key in CONFIG['sites']:
                    del CONFIG['sites'][key]
                    save_config(CONFIG)
                    send_message(chat_id, f"✅ Sitio `{key}` eliminado.")
                    refresh_support_message_async()
                else:
                    send_message(chat_id, f"❌ Sitio `{key}` no encontrado.")
                return 'ok'

            if text == '/sites':
                if not CONFIG['sites']:
                    send_message(chat_id, "📭 Sin sitios configurados.")
                else:
                    txt = "🌐 **Sitios configurados:**\n\n"
                    for k, s in CONFIG['sites'].items():
                        txt += f"• **{escape_md(s['name'])}** (`{k}`)\n  `{s['url_pattern']}` → `{s['image_selector']}`\n\n"
                    send_message(chat_id, txt)
                return 'ok'

        if text == '/start':
            kb_list = []
            if GROUP_LINK:
                kb_list.append([{'text': '👥 Unirse al grupo de soporte', 'url': GROUP_LINK}])
            kb = {'inline_keyboard': kb_list} if kb_list else None

            welcome = (
                f"¡Hola, **{escape_md(first_name)}**! 👋\n\n"
                f"Este es un simple bot para descargar Manhwa y manga de diferentes sitios.\n\n"
                f"Envíame el enlace del capítulo y te lo entregaré en PDF."
            )
            send_message(chat_id, welcome, kb)
            return 'ok'

        if text.startswith('http'):
            if chat_type in ['group', 'supergroup']:
                send_message(chat_id, "📥 Envíame el enlace por privado.")
                return 'ok'
            if chat_id in user_sessions:
                send_message(chat_id, "⏳ Ya hay una descarga en curso.")
                return 'ok'
            if CONFIG['settings'].get('global_maintenance', False):
                send_message(chat_id, "🚧 Bot en mantenimiento. Intenta más tarde.")
                return 'ok'

            if not any(s['url_pattern'] in text for s in CONFIG['sites'].values()):
                send_message(chat_id, "❌ Sitio no soportado.")
                return 'ok'

            res = requests.post(f"{API_URL}/sendMessage", json={'chat_id': chat_id, 'text': '⏳ Procesando...'})
            message_id = res.json().get('result', {}).get('message_id')
            if message_id:
                user_sessions[chat_id] = True
                threading.Thread(target=process_download, args=(chat_id, message_id, text)).start()

    return 'ok'

@app.route('/')
def index():
    return "Bot PDF activo", 200

def setup_webhook():
    url = os.environ.get("RENDER_EXTERNAL_URL", "")
    if url:
        requests.post(f"{API_URL}/setWebhook", json={'url': f"{url}/webhook/{TOKEN}"})

if __name__ == '__main__':
    setup_webhook()
    try:
        refresh_support_message_async()
    except Exception as e:
        logger.warning(f"No se pudo refrescar mensaje inicial: {e}")

    port_env = os.environ.get("PORT", "10000") or "10000"
    port = int(port_env) if port_env.isdigit() else 10000
    logger.info(f"🚀 Bot iniciado en puerto {port}")
    app.run(host='0.0.0.0', port=port)