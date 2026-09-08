import os
import logging
import threading
import hashlib
import math
import json
import re
import urllib.request
from urllib.parse import quote
from http.server import BaseHTTPRequestHandler, HTTPServer
from telegram import Update, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto, InputMediaVideo
from telegram.ext import (
    Application,
    CommandHandler,
    CallbackQueryHandler,
    MessageHandler,
    filters,
    ContextTypes
)
from pymongo import MongoClient
import secrets
import string

# --- CONFIGURACIÓN ---
logging.basicConfig(level=logging.INFO)
MY_ID = int(os.getenv("MY_ID", 0))
TOKEN = os.getenv("TOKEN")
MONGO_URL = os.getenv("MONGO_URL")
ADMIN_PASSWORD = "Carlos13mar"
VIEW_PASSWORD_ADMIN = "Carlos13mar02"
PAGE_SIZE = 50
ALBUM_SIZE = 10

# --- SEPARACIÓN AUTOMÁTICA DE BASE DE DATOS POR BOT ---
# Todos los bots pueden compartir el mismo MONGO_URL (mismo cluster de Mongo)
# sin que sus datos se mezclen: cada uno usa su propia "base de datos" dentro
# de ese cluster, nombrada según su propio @username de Telegram (se obtiene
# automáticamente a partir del TOKEN, sin que tengas que configurar nada extra
# en Render). Si por algún motivo no se puede consultar (sin internet en el
# arranque, error de Telegram, etc.) se usa un identificador derivado del
# propio TOKEN, así que en ningún caso dos bots con TOKEN distinto van a
# terminar compartiendo base de datos.
#
# Opcional: si quieres forzar tú mismo el nombre (por ejemplo para reusar la
# base de datos de un bot que le cambiaste el username), define en Render la
# variable de entorno BOT_DB_NAME con el nombre que quieras.

def _sanitizar_nombre_db(texto):
    texto = re.sub(r"[^a-zA-Z0-9_]", "_", texto).strip("_").lower()
    return texto or "bot"

def _obtener_nombre_db():
    forzado = os.getenv("BOT_DB_NAME")
    if forzado:
        return f"bot_{_sanitizar_nombre_db(forzado)}_db"
    try:
        url = f"https://api.telegram.org/bot{TOKEN}/getMe"
        with urllib.request.urlopen(url, timeout=10) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        username = data["result"]["username"]
        return f"bot_{_sanitizar_nombre_db(username)}_db"
    except Exception as e:
        logging.warning(f"No se pudo obtener el username del bot para nombrar la DB, uso fallback: {e}")
        return "bot_" + hashlib.md5((TOKEN or "sin_token").encode("utf-8")).hexdigest()[:12] + "_db"

DB_NAME = _obtener_nombre_db()
logging.info(f"Usando base de datos Mongo: {DB_NAME}")

client = MongoClient(MONGO_URL)
db = client[DB_NAME]
col_categorias = db['categorias']
col_media = db['media']
col_mensajes = db['mensajes_bot']
col_comandos = db['comandos_acceso']
col_botones_data = db['botones_data']
col_estado_bot = db['estado_bot']

admins_autorizados = set()
modo_visualizacion = set()
estado_panel = {}
estado_usuario = {}

# --- PERSISTENCIA DE ADMINS / MODO VISUALIZACIÓN ---

def cargar_estado_admin():
    global admins_autorizados, modo_visualizacion
    doc = col_estado_bot.find_one({"_id": "admins"})
    admins_autorizados = set(doc.get("ids", [])) if doc else set()
    doc2 = col_estado_bot.find_one({"_id": "modo_visualizacion"})
    modo_visualizacion = set(doc2.get("ids", [])) if doc2 else set()

def guardar_admins():
    col_estado_bot.update_one({"_id": "admins"}, {"$set": {"ids": list(admins_autorizados)}}, upsert=True)

def guardar_modo_visualizacion():
    col_estado_bot.update_one({"_id": "modo_visualizacion"}, {"$set": {"ids": list(modo_visualizacion)}}, upsert=True)

# --- SERVIDOR WEB ---
class SimpleHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200); self.end_headers()
        self.wfile.write(f"Bot Almacenamiento Activo ({DB_NAME})".encode("utf-8"))
    def log_message(self, format, *args): pass

def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    HTTPServer(('0.0.0.0', port), SimpleHandler).serve_forever()

# --- HELPERS ---

def is_admin(user_id):
    if user_id in modo_visualizacion:
        return False
    return user_id == MY_ID or user_id in admins_autorizados

def es_admin_registrado(user_id):
    return user_id == MY_ID or user_id in admins_autorizados

def normalizar_key(texto):
    return texto.strip().lower().replace(" ", "_")

def get_mensaje_bot(key):
    doc = col_mensajes.find_one({"key": key})
    if not doc:
        return {"key": key, "text": None, "media_file_id": None, "media_type": None, "botones_raw": None}
    doc.setdefault("text", None)
    doc.setdefault("media_file_id", None)
    doc.setdefault("media_type", None)
    doc.setdefault("botones_raw", None)
    return doc

def save_mensaje_bot(key, campo, valor):
    col_mensajes.update_one({"key": key}, {"$set": {campo: valor}}, upsert=True)

def get_categorias():
    return list(col_categorias.find().sort("nombre", 1))

def get_categoria(key):
    return col_categorias.find_one({"key": key})

def get_media_categoria(cat_key):
    return list(col_media.find({"categoria_key": cat_key}).sort("orden", 1))

def media_count(cat_key):
    return col_media.count_documents({"categoria_key": cat_key})

def total_paginas(cat_key):
    total = media_count(cat_key)
    if total == 0:
        return 0
    return math.ceil(total / PAGE_SIZE)

# --- BOTONES ---

def guardar_short_id(texto):
    short_id = hashlib.md5(texto.encode("utf-8")).hexdigest()[:16]
    col_botones_data.update_one({"_id": short_id}, {"$set": {"texto": texto}}, upsert=True)
    return short_id

def obtener_texto_por_id(short_id):
    doc = col_botones_data.find_one({"_id": short_id})
    return doc.get("texto") if doc else None

def construir_boton_usuario(titulo, accion, user_id=None):
    accion_lower = accion.lower().strip()
    if accion_lower == "menu":
        return InlineKeyboardButton(titulo, callback_data="usr_menu")
    if accion_lower.startswith("popup:"):
        short_id = guardar_short_id(accion.split(":", 1)[1].strip())
        return InlineKeyboardButton(titulo, callback_data=f"cpopup_{short_id}")
    if accion_lower.startswith("share:"):
        url = f"https://t.me/share/url?url=&text={quote(accion.split(':', 1)[1].strip())}"
        return InlineKeyboardButton(titulo, url=url)
    cat = col_categorias.find_one({"key": normalizar_key(accion)})
    if cat:
        return InlineKeyboardButton(titulo, callback_data=f"usr_cat_{cat['key']}")
    url = accion.strip()
    if not url.startswith("http"):
        url = "https://" + url
    return InlineKeyboardButton(titulo, url=url)

def parsear_botones_usuario(texto_botones, user_id=None):
    if not texto_botones: return None
    keyboard = []
    for fila in texto_botones.strip().split("\n"):
        fila = fila.strip()
        if not fila: continue
        row = []
        for parte in fila.split("&&"):
            parte = parte.strip()
            if " - " not in parte: continue
            titulo, accion = parte.split(" - ", 1)
            titulo = titulo.strip(); accion = accion.strip()
            if titulo and accion:
                row.append(construir_boton_usuario(titulo, accion, user_id))
        if row: keyboard.append(row)
    return InlineKeyboardMarkup(keyboard) if keyboard else None

async def enviar_mensaje_doc(bot, chat_id, doc, user_id=None, pagina=None):
    texto = doc.get("text") or ""
    if user_id and "{MENTION}" in texto:
        texto = texto.replace("{MENTION}", f"[usuario](tg://user?id={user_id})")
    if pagina is not None and "{PAGINA}" in texto:
        texto = texto.replace("{PAGINA}", str(pagina))
    texto = texto or None
    media_file_id = doc.get("media_file_id")
    media_type = doc.get("media_type")
    botones_raw = doc.get("botones_raw")
    markup = parsear_botones_usuario(botones_raw, user_id) if botones_raw else None

    if media_type == "photo" and media_file_id:
        await bot.send_photo(chat_id=chat_id, photo=media_file_id, caption=texto, reply_markup=markup, parse_mode="Markdown")
    elif media_type == "video" and media_file_id:
        await bot.send_video(chat_id=chat_id, video=media_file_id, caption=texto, reply_markup=markup, parse_mode="Markdown")
    elif texto:
        await bot.send_message(chat_id=chat_id, text=texto, reply_markup=markup, parse_mode="Markdown")

# --- ENVÍO RESPETANDO ORDEN (álbumes para foto/video consecutivos, documentos como tope) ---

GROUPABLE = {"photo", "video"}

async def enviar_media_en_albums(bot, chat_id, items):
    buffer = []

    async def flush_buffer():
        if not buffer:
            return
        for i in range(0, len(buffer), ALBUM_SIZE):
            chunk = buffer[i:i + ALBUM_SIZE]
            try:
                if len(chunk) == 1:
                    item = chunk[0]
                    if item["tipo"] == "photo":
                        await bot.send_photo(chat_id=chat_id, photo=item["file_id"])
                    elif item["tipo"] == "video":
                        await bot.send_video(chat_id=chat_id, video=item["file_id"])
                else:
                    media_group = []
                    for item in chunk:
                        if item["tipo"] == "photo":
                            media_group.append(InputMediaPhoto(item["file_id"]))
                        elif item["tipo"] == "video":
                            media_group.append(InputMediaVideo(item["file_id"]))
                    if media_group:
                        await bot.send_media_group(chat_id=chat_id, media=media_group)
            except Exception as e:
                logging.warning(f"Error enviando álbum: {e}")
        buffer.clear()

    for item in items:
        if item["tipo"] in GROUPABLE:
            buffer.append(item)
        else:
            # Documento (.rar, etc.) actúa como tope: corta el álbum acumulado y se envía aparte
            await flush_buffer()
            try:
                await bot.send_document(chat_id=chat_id, document=item["file_id"])
            except Exception as e:
                logging.warning(f"Error enviando documento: {e}")

    await flush_buffer()

# --- SELECTOR DE PÁGINAS ---

def menu_selector_paginas(cat_key, back_cb="usr_menu"):
    total_pag = total_paginas(cat_key)
    keyboard = []
    row = []
    for i in range(1, total_pag + 1):
        row.append(InlineKeyboardButton(str(i), callback_data=f"usr_pag_{cat_key}_{i}"))
        if len(row) == 5:
            keyboard.append(row); row = []
    if row:
        keyboard.append(row)
    keyboard.append([InlineKeyboardButton("⬅️ Atrás", callback_data=back_cb)])
    return InlineKeyboardMarkup(keyboard)

async def enviar_selector_paginas(bot, chat_id, cat_key, texto="Selecciona tu página:", back_cb="usr_menu"):
    if total_paginas(cat_key) == 0:
        markup = InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Atrás", callback_data=back_cb)]])
        await bot.send_message(chat_id=chat_id, text="Esta categoría aún no tiene contenido.", reply_markup=markup)
        return
    await bot.send_message(chat_id=chat_id, text=texto, reply_markup=menu_selector_paginas(cat_key, back_cb))

# --- MENÚ USUARIO ---

async def enviar_menu_usuario(bot, chat_id, user_id):
    """
    El texto y los botones del menú son completamente independientes:
    - El texto usa el personalizado si existe, o el mensaje de bienvenida por defecto.
    - Los botones usan 'botones_raw' si el admin los configuró manualmente;
      si no, se genera automáticamente la lista de categorías.
    Editar uno nunca borra ni afecta al otro.
    """
    doc = get_mensaje_bot("menu")
    texto = doc.get("text")
    media_file_id = doc.get("media_file_id")
    media_type = doc.get("media_type")
    botones_raw = doc.get("botones_raw")

    if user_id and texto and "{MENTION}" in texto:
        texto = texto.replace("{MENTION}", f"[usuario](tg://user?id={user_id})")

    cats = get_categorias()

    if botones_raw:
        markup = parsear_botones_usuario(botones_raw, user_id)
    elif cats:
        keyboard = []
        row = []
        for cat in cats:
            row.append(InlineKeyboardButton(cat["nombre"], callback_data=f"usr_cat_{cat['key']}"))
            if len(row) == 2:
                keyboard.append(row); row = []
        if row: keyboard.append(row)
        markup = InlineKeyboardMarkup(keyboard)
    else:
        markup = None

    if not texto:
        texto = "¡Bienvenido! Estas son las categorías disponibles:" if cats or botones_raw else "No hay categorías disponibles aún."

    if media_type == "photo" and media_file_id:
        await bot.send_photo(chat_id=chat_id, photo=media_file_id, caption=texto, reply_markup=markup, parse_mode="Markdown")
    elif media_type == "video" and media_file_id:
        await bot.send_video(chat_id=chat_id, video=media_file_id, caption=texto, reply_markup=markup, parse_mode="Markdown")
    else:
        await bot.send_message(chat_id=chat_id, text=texto, reply_markup=markup, parse_mode="Markdown")

async def enviar_pagina_categoria(bot, chat_id, user_id, cat_key, pagina):
    media_list = get_media_categoria(cat_key)
    total = len(media_list)
    inicio = pagina * PAGE_SIZE
    fin = min(inicio + PAGE_SIZE, total)
    pagina_media = media_list[inicio:fin]

    if not pagina_media:
        await enviar_selector_paginas(bot, chat_id, cat_key)
        return

    doc_inicial = get_mensaje_bot(f"inicial_{cat_key}")
    if doc_inicial.get("text") or doc_inicial.get("media_file_id"):
        await enviar_mensaje_doc(bot, chat_id, doc_inicial, user_id, pagina + 1)

    await enviar_media_en_albums(bot, chat_id, pagina_media)

    doc_final = get_mensaje_bot(f"final_{cat_key}")
    if doc_final.get("text") or doc_final.get("media_file_id") or doc_final.get("botones_raw"):
        await enviar_mensaje_doc(bot, chat_id, doc_final, user_id, pagina + 1)

    await enviar_selector_paginas(bot, chat_id, cat_key)

# --- TECLADOS ADMIN ---

def menu_admin_principal():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📁 Crear/Editar Categoría", callback_data="adm_categorias")],
        [InlineKeyboardButton("✏️ Editar Mensajes", callback_data="adm_mensajes")],
        [InlineKeyboardButton("🔑 Crear Comando de Acceso", callback_data="adm_crear_cmd")],
        [InlineKeyboardButton("📋 Gestionar Comandos", callback_data="adm_gestionar_cmds")],
    ])

def menu_categorias_admin():
    cats = get_categorias()
    keyboard = []
    for cat in cats:
        n = media_count(cat["key"])
        keyboard.append([InlineKeyboardButton(
            f"📁 {cat['nombre']} ({n} archivos)",
            callback_data=f"adm_cat_{cat['key']}"
        )])
    keyboard.append([InlineKeyboardButton("➕ Nueva Categoría", callback_data="adm_nueva_cat")])
    keyboard.append([InlineKeyboardButton("⬅️ Atrás", callback_data="adm_back_main")])
    return InlineKeyboardMarkup(keyboard)

def menu_editar_categoria(cat_key):
    cat = get_categoria(cat_key)
    n = media_count(cat_key)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"📤 Subir media ({n} archivos)", callback_data=f"adm_subir_{cat_key}")],
        [InlineKeyboardButton("🗑️ Vaciar categoría", callback_data=f"adm_vaciar_{cat_key}")],
        [InlineKeyboardButton("❌ Eliminar categoría", callback_data=f"adm_eliminar_{cat_key}")],
        [InlineKeyboardButton("⬅️ Atrás", callback_data="adm_categorias")],
    ])

def menu_confirmar(cb_ok, cb_cancel, label_ok="✅ Confirmar", label_cancel="⬅️ Volver atrás"):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label_ok, callback_data=cb_ok)],
        [InlineKeyboardButton(label_cancel, callback_data=cb_cancel)],
    ])

def menu_mensajes_admin():
    cats = get_categorias()
    keyboard = [
        [InlineKeyboardButton("🏠 Editar Menú Principal", callback_data="adm_editar_menu")],
    ]
    for cat in cats:
        keyboard.append([
            InlineKeyboardButton(f"📁 {cat['nombre']} - Inicial", callback_data=f"adm_msg_inicial_{cat['key']}"),
            InlineKeyboardButton("Final", callback_data=f"adm_msg_final_{cat['key']}")
        ])
    keyboard.append([InlineKeyboardButton("⬅️ Atrás", callback_data="adm_back_main")])
    return InlineKeyboardMarkup(keyboard)

def menu_editor_mensaje(msg_key, back_cb):
    doc = get_mensaje_bot(msg_key)
    tiene_media = "✅" if doc.get("media_file_id") else "❌"
    tiene_texto = "✅" if doc.get("text") else "❌"
    tiene_botones = "✅" if doc.get("botones_raw") else "❌"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"📝 Texto {tiene_texto}", callback_data=f"adm_msgedit_texto_{msg_key}")],
        [InlineKeyboardButton(f"🖼️ Multimedia {tiene_media}", callback_data=f"adm_msgedit_media_{msg_key}")],
        [InlineKeyboardButton(f"🗑️ Quitar Multimedia", callback_data=f"adm_msgedit_media_quitar_{msg_key}")],
        [InlineKeyboardButton(f"🔘 Botones {tiene_botones}", callback_data=f"adm_msgedit_botones_{msg_key}")],
        [InlineKeyboardButton("👀 Vista Previa", callback_data=f"adm_msgedit_preview_{msg_key}")],
        [InlineKeyboardButton("⬅️ Atrás", callback_data=back_cb)],
    ])

def boton_atras(cb):
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Cancelar y Atrás", callback_data=cb)]])

def boton_listo(cb):
    return InlineKeyboardMarkup([[InlineKeyboardButton("✅ Listo", callback_data=cb)]])

# --- MANEJADORES ---

async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    user_id = update.effective_user.id
    if update.effective_chat.type != "private": return

    if is_admin(user_id):
        await update.message.reply_text(
            "🗄️ **Panel de Almacenamiento**",
            parse_mode="Markdown",
            reply_markup=menu_admin_principal()
        )
        return

    if user_id in estado_usuario and estado_usuario[user_id].get("acceso"):
        await enviar_menu_usuario(context.bot, update.effective_chat.id, user_id)
    else:
        await update.message.reply_text(
            "🔐 Envía tu contraseña de acceso o la contraseña de administrador."
        )

async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not update.message: return
    user_id = update.effective_user.id if update.effective_user else None
    text = update.message.text or ""
    chat = update.effective_chat
    if chat.type != "private": return

    txt = text.strip()

    if txt == ADMIN_PASSWORD:
        admins_autorizados.add(user_id)
        guardar_admins()
        modo_visualizacion.discard(user_id)
        guardar_modo_visualizacion()
        estado_panel[user_id] = {"step": "idle"}
        await update.message.reply_text(
            "✅ Modo administrador activado.",
            reply_markup=menu_admin_principal()
        )
        return

    if txt == VIEW_PASSWORD_ADMIN:
        if es_admin_registrado(user_id):
            modo_visualizacion.add(user_id)
            guardar_modo_visualizacion()
            if user_id not in estado_usuario:
                estado_usuario[user_id] = {}
            estado_usuario[user_id]["acceso"] = True
            await update.message.reply_text("👁️ Modo visualización activado.")
            await enviar_menu_usuario(context.bot, chat.id, user_id)
        else:
            await update.message.reply_text("❌ Contraseña incorrecta.")
        return

    if not is_admin(user_id):
        cmd_doc = col_comandos.find_one({"code": txt, "activo": True})
        if cmd_doc:
            if cmd_doc.get("usado"):
                await update.message.reply_text("⚠️ Esta contraseña ya fue usada.")
                return
            col_comandos.update_one({"code": txt}, {"$set": {"usado": True, "user_id": user_id}})
            if user_id not in estado_usuario:
                estado_usuario[user_id] = {}
            estado_usuario[user_id]["acceso"] = True
            await update.message.reply_text("✅ Acceso concedido.")
            await enviar_menu_usuario(context.bot, chat.id, user_id)
            return
        await update.message.reply_text("❌ Contraseña incorrecta.")
        return

    if user_id not in estado_panel:
        estado_panel[user_id] = {"step": "idle"}

    step = estado_panel[user_id].get("step", "idle")

    if step == "esperando_nombre_cat":
        nombre = text.strip()
        if not nombre:
            await update.message.reply_text("⚠️ Nombre inválido."); return
        key = normalizar_key(nombre)
        col_categorias.update_one({"key": key}, {"$set": {"key": key, "nombre": nombre}}, upsert=True)
        estado_panel[user_id]["step"] = "idle"
        estado_panel[user_id]["cat_temp"] = key
        await update.message.reply_text(
            f"✅ Categoría *{nombre}* creada/actualizada.",
            parse_mode="Markdown",
            reply_markup=menu_editar_categoria(key)
        )
        return

    if step == "subiendo_media":
        cat_key = estado_panel[user_id].get("cat_temp")
        msg = update.message
        file_id = None; file_unique_id = None; tipo = None

        if msg.photo:
            file_id = msg.photo[-1].file_id
            file_unique_id = msg.photo[-1].file_unique_id
            tipo = "photo"
        elif msg.video:
            file_id = msg.video.file_id
            file_unique_id = msg.video.file_unique_id
            tipo = "video"
        elif msg.document:
            file_id = msg.document.file_id
            file_unique_id = msg.document.file_unique_id
            tipo = "document"

        if file_id:
            if col_media.find_one({"categoria_key": cat_key, "file_unique_id": file_unique_id}):
                pass  # Duplicado: se ignora en silencio
            else:
                orden = media_count(cat_key)
                col_media.insert_one({
                    "categoria_key": cat_key,
                    "file_id": file_id,
                    "file_unique_id": file_unique_id,
                    "tipo": tipo,
                    "orden": orden
                })
        else:
            await update.message.reply_text(
                "⚠️ Solo se aceptan fotos, videos o archivos.",
                reply_markup=boton_listo(f"adm_subir_listo_{cat_key}")
            )
        return

    if step.startswith("msgedit_"):
        partes = step.split("_", 2)
        tipo_edicion = partes[1]
        msg_key = partes[2]

        if tipo_edicion == "texto":
            save_mensaje_bot(msg_key, "text", text.strip() or None)
            estado_panel[user_id]["step"] = "idle"
            back = estado_panel[user_id].get("back_cb", "adm_mensajes")
            await update.message.reply_text(
                "✅ Texto guardado.",
                reply_markup=menu_editor_mensaje(msg_key, back)
            )
        elif tipo_edicion == "media":
            if update.message.photo:
                save_mensaje_bot(msg_key, "media_file_id", update.message.photo[-1].file_id)
                save_mensaje_bot(msg_key, "media_type", "photo")
            elif update.message.video:
                save_mensaje_bot(msg_key, "media_file_id", update.message.video.file_id)
                save_mensaje_bot(msg_key, "media_type", "video")
            else:
                await update.message.reply_text("⚠️ Envía una foto o video."); return
            estado_panel[user_id]["step"] = "idle"
            back = estado_panel[user_id].get("back_cb", "adm_mensajes")
            await update.message.reply_text(
                "✅ Multimedia guardada.",
                reply_markup=menu_editor_mensaje(msg_key, back)
            )
        elif tipo_edicion == "botones":
            save_mensaje_bot(msg_key, "botones_raw", text.strip() or None)
            estado_panel[user_id]["step"] = "idle"
            back = estado_panel[user_id].get("back_cb", "adm_mensajes")
            await update.message.reply_text(
                "✅ Botones guardados.",
                reply_markup=menu_editor_mensaje(msg_key, back)
            )
        return

# --- CALLBACK HANDLER ---

async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    user_id = query.from_user.id
    data = query.data
    await query.answer()

    if data.startswith("cpopup_"):
        short_id = data.split("_", 1)[1]
        texto = obtener_texto_por_id(short_id) or "..."
        await query.answer(texto[:200], show_alert=True)
        return

    if data == "usr_menu":
        if user_id not in estado_usuario:
            estado_usuario[user_id] = {}
        estado_usuario[user_id].pop("categoria_key", None)
        try:
            await query.message.delete()
        except: pass
        await enviar_menu_usuario(context.bot, query.message.chat_id, user_id)
        return

    if data.startswith("usr_cat_"):
        cat_key = data.split("usr_cat_", 1)[1]
        if user_id not in estado_usuario:
            estado_usuario[user_id] = {}
        estado_usuario[user_id]["categoria_key"] = cat_key
        try:
            await query.message.delete()
        except: pass
        await enviar_selector_paginas(context.bot, query.message.chat_id, cat_key)
        return

    if data.startswith("usr_pag_"):
        resto = data[len("usr_pag_"):]
        cat_key, pag_str = resto.rsplit("_", 1)
        pagina = int(pag_str) - 1
        if user_id not in estado_usuario:
            estado_usuario[user_id] = {}
        estado_usuario[user_id]["categoria_key"] = cat_key
        try:
            await query.message.delete()
        except: pass
        await enviar_pagina_categoria(context.bot, query.message.chat_id, user_id, cat_key, pagina)
        return

    if not is_admin(user_id):
        await query.answer("⛔ Sin acceso de admin."); return

    if user_id not in estado_panel:
        estado_panel[user_id] = {"step": "idle"}

    if data == "adm_back_main":
        estado_panel[user_id]["step"] = "idle"
        await query.edit_message_text(
            "🗄️ **Panel de Almacenamiento**",
            parse_mode="Markdown",
            reply_markup=menu_admin_principal()
        )
        return

    if data == "adm_categorias":
        await query.edit_message_text(
            "📁 **Categorías**\nSelecciona o crea una:",
            parse_mode="Markdown",
            reply_markup=menu_categorias_admin()
        )
        return

    if data == "adm_nueva_cat":
        estado_panel[user_id]["step"] = "esperando_nombre_cat"
        await query.edit_message_text(
            "📁 Envía el nombre de la nueva categoría:",
            reply_markup=boton_atras("adm_categorias")
        )
        return

    if data.startswith("adm_cat_"):
        cat_key = data.split("adm_cat_", 1)[1]
        estado_panel[user_id]["cat_temp"] = cat_key
        cat = get_categoria(cat_key)
        await query.edit_message_text(
            f"📁 **{cat['nombre']}**\nSelecciona una acción:",
            parse_mode="Markdown",
            reply_markup=menu_editar_categoria(cat_key)
        )
        return

    if data.startswith("adm_subir_listo_"):
        cat_key = data.split("adm_subir_listo_", 1)[1]
        estado_panel[user_id]["step"] = "idle"
        cat = get_categoria(cat_key)
        await query.edit_message_text(
            f"✅ Subida finalizada. Total: {media_count(cat_key)} archivos en *{cat['nombre']}*.",
            parse_mode="Markdown",
            reply_markup=menu_editar_categoria(cat_key)
        )
        return

    if data.startswith("adm_subir_"):
        cat_key = data.split("adm_subir_", 1)[1]
        if cat_key.startswith("listo_"): return
        estado_panel[user_id]["step"] = "subiendo_media"
        estado_panel[user_id]["cat_temp"] = cat_key
        cat = get_categoria(cat_key)
        await query.edit_message_text(
            f"📤 Enviame fotos, videos o archivos para *{cat['nombre']}*.\n"
            f"Los archivos (.rar, etc.) se guardan por separado y respetan el orden de llegada.\n"
            f"Los duplicados serán ignorados automáticamente.\n"
            f"Cuando termines pulsa ✅ Listo.",
            parse_mode="Markdown",
            reply_markup=boton_listo(f"adm_subir_listo_{cat_key}")
        )
        return

    if data.startswith("adm_vaciar_ok_"):
        cat_key = data.split("adm_vaciar_ok_", 1)[1]
        col_media.delete_many({"categoria_key": cat_key})
        cat = get_categoria(cat_key)
        if not cat:
            await query.edit_message_text(
                "⚠️ Esa categoría ya no existe.",
                reply_markup=menu_categorias_admin()
            )
            return
        await query.edit_message_text(
            f"🗑️ Categoría *{cat['nombre']}* vaciada.",
            parse_mode="Markdown",
            reply_markup=menu_editar_categoria(cat_key)
        )
        return

    if data.startswith("adm_vaciar_"):
        cat_key = data.split("adm_vaciar_", 1)[1]
        cat = get_categoria(cat_key)
        if not cat:
            await query.answer("⚠️ Categoría no encontrada.", show_alert=True); return
        n = media_count(cat_key)
        await query.edit_message_text(
            f"⚠️ ¿Seguro que quieres vaciar *{cat['nombre']}*?\n"
            f"Se eliminarán *{n}* archivos. Esta acción no se puede deshacer.",
            parse_mode="Markdown",
            reply_markup=menu_confirmar(f"adm_vaciar_ok_{cat_key}", f"adm_cat_{cat_key}")
        )
        return

    if data.startswith("adm_eliminar_ok_"):
        cat_key = data.split("adm_eliminar_ok_", 1)[1]
        cat = get_categoria(cat_key)
        nombre = cat["nombre"] if cat else cat_key
        col_media.delete_many({"categoria_key": cat_key})
        col_categorias.delete_one({"key": cat_key})
        col_mensajes.delete_many({"key": {"$in": [f"inicial_{cat_key}", f"final_{cat_key}"]}})
        await query.edit_message_text(
            f"❌ Categoría *{nombre}* eliminada junto con todo su contenido.",
            parse_mode="Markdown",
            reply_markup=menu_categorias_admin()
        )
        return

    if data.startswith("adm_eliminar_"):
        cat_key = data.split("adm_eliminar_", 1)[1]
        cat = get_categoria(cat_key)
        if not cat:
            await query.answer("⚠️ Categoría no encontrada.", show_alert=True); return
        n = media_count(cat_key)
        await query.edit_message_text(
            f"⚠️ ¿Seguro que quieres ELIMINAR la categoría *{cat['nombre']}*?\n"
            f"Se borrará la categoría completa con sus *{n}* archivos y mensajes. "
            f"Esta acción no se puede deshacer.",
            parse_mode="Markdown",
            reply_markup=menu_confirmar(f"adm_eliminar_ok_{cat_key}", f"adm_cat_{cat_key}")
        )
        return

    if data == "adm_mensajes":
        await query.edit_message_text(
            "✏️ **Editar Mensajes**\nSelecciona el mensaje a editar:",
            parse_mode="Markdown",
            reply_markup=menu_mensajes_admin()
        )
        return

    if data == "adm_editar_menu":
        await query.edit_message_text(
            "🏠 **Editor de Menú Principal**\n\n"
            "El texto y los botones son independientes: editar uno no afecta al otro.\n\n"
            "Si no configuras botones manualmente, se mostrará automáticamente la lista de categorías.\n\n"
            "Formato de botones:\n"
            "`Nombre - nombreClave` (abre esa categoría)\n"
            "`Nombre - menu` (vuelve al menú)\n"
            "`Nombre - popup:texto`\n\n"
            "Variables de texto: `{MENTION}`",
            parse_mode="Markdown",
            reply_markup=menu_editor_mensaje("menu", "adm_mensajes")
        )
        return

    if data.startswith("adm_msg_inicial_"):
        cat_key = data.split("adm_msg_inicial_", 1)[1]
        estado_panel[user_id]["back_cb"] = "adm_mensajes"
        cat = get_categoria(cat_key)
        await query.edit_message_text(
            f"✏️ Mensaje inicial de *{cat['nombre']}*\n"
            f"(Se envía antes de los archivos)\n\n"
            f"Variables: `{{MENTION}}` `{{PAGINA}}`",
            parse_mode="Markdown",
            reply_markup=menu_editor_mensaje(f"inicial_{cat_key}", "adm_mensajes")
        )
        return

    if data.startswith("adm_msg_final_"):
        cat_key = data.split("adm_msg_final_", 1)[1]
        estado_panel[user_id]["back_cb"] = "adm_mensajes"
        cat = get_categoria(cat_key)
        await query.edit_message_text(
            f"✏️ Mensaje final de *{cat['nombre']}*\n"
            f"(Se envía después de los archivos, antes del selector de páginas)\n\n"
            f"Variables: `{{MENTION}}` `{{PAGINA}}`",
            parse_mode="Markdown",
            reply_markup=menu_editor_mensaje(f"final_{cat_key}", "adm_mensajes")
        )
        return

    if data.startswith("adm_msgedit_"):
        resto = data[len("adm_msgedit_"):]
        if resto.startswith("texto_"):
            msg_key = resto[len("texto_"):]
            estado_panel[user_id]["step"] = f"msgedit_texto_{msg_key}"
            await query.edit_message_text(
                f"📝 Envía el nuevo texto para este mensaje.\n"
                f"Solo se actualizará el texto: los botones y la multimedia quedan intactos.",
                parse_mode="Markdown",
                reply_markup=boton_atras(f"adm_msgedit_preview_{msg_key}")
            )
            return

        if resto.startswith("media_quitar_"):
            msg_key = resto[len("media_quitar_"):]
            back = estado_panel[user_id].get("back_cb", "adm_mensajes")
            save_mensaje_bot(msg_key, "media_file_id", None)
            save_mensaje_bot(msg_key, "media_type", None)
            await query.edit_message_text(
                "🗑️ Multimedia eliminada.",
                reply_markup=menu_editor_mensaje(msg_key, back)
            )
            return

        if resto.startswith("media_"):
            msg_key = resto[len("media_"):]
            estado_panel[user_id]["step"] = f"msgedit_media_{msg_key}"
            await query.edit_message_text(
                "🖼️ Envía la foto o video:",
                reply_markup=boton_atras(f"adm_msgedit_preview_{msg_key}")
            )
            return

        if resto.startswith("botones_"):
            msg_key = resto[len("botones_"):]
            estado_panel[user_id]["step"] = f"msgedit_botones_{msg_key}"
            await query.edit_message_text(
                "🔘 Envía los botones:\n\n"
                "`Nombre - nombreClave` → abre categoría\n"
                "`Nombre - menu` → menú principal\n"
                "`Nombre - popup:texto` → ventana emergente\n\n"
                "Varios en fila: separa con ` && `\n"
                "Varias filas: una por línea",
                parse_mode="Markdown",
                reply_markup=boton_atras(f"adm_msgedit_preview_{msg_key}")
            )
            return

        if resto.startswith("preview_"):
            msg_key = resto[len("preview_"):]
            doc = get_mensaje_bot(msg_key)
            back = estado_panel[user_id].get("back_cb", "adm_mensajes")
            if not (doc.get("text") or doc.get("media_file_id")):
                await query.answer("⚠️ Este mensaje aún no tiene contenido.", show_alert=True)
                return
            await enviar_mensaje_doc(context.bot, user_id, doc, user_id, 1)
            await query.answer("👆 Vista previa enviada.")
            return

    if data == "adm_crear_cmd":
        code = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(10))
        col_comandos.insert_one({"code": code, "usado": False, "user_id": None, "activo": True})
        await query.edit_message_text(
            f"🔑 Comando de acceso creado:\n\n`{code}`\n\nCompártelo con el usuario.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("⬅️ Atrás", callback_data="adm_back_main")
            ]])
        )
        return

    if data == "adm_gestionar_cmds":
        cmds = list(col_comandos.find())
        if not cmds:
            await query.answer("📋 No hay comandos creados.", show_alert=True); return
        keyboard = []
        for c in cmds:
            estado = "✅" if c.get("activo") else "🔴"
            usado = "Usado" if c.get("usado") else "Disponible"
            keyboard.append([InlineKeyboardButton(
                f"{estado} {c['code']} — {usado}",
                callback_data=f"adm_cmd_ver_{c['code']}"
            )])
        keyboard.append([InlineKeyboardButton("⬅️ Atrás", callback_data="adm_back_main")])
        await query.edit_message_text(
            "📋 **Comandos de Acceso**:",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return

    if data.startswith("adm_cmd_ver_"):
        code = data.split("adm_cmd_ver_", 1)[1]
        cmd = col_comandos.find_one({"code": code})
        if not cmd:
            await query.answer("⚠️ No encontrado.", show_alert=True); return
        estado = "✅ Activo" if cmd.get("activo") else "🔴 Desactivado"
        usado_por = f"Usado por ID: `{cmd['user_id']}`" if cmd.get("usado") else "Aún no usado"
        keyboard = []
        if cmd.get("activo"):
            keyboard.append([InlineKeyboardButton("🔴 Desactivar", callback_data=f"adm_cmd_toggle_{code}")])
        else:
            keyboard.append([InlineKeyboardButton("✅ Activar", callback_data=f"adm_cmd_toggle_{code}")])
        keyboard.append([InlineKeyboardButton("🗑️ Eliminar", callback_data=f"adm_cmd_eliminar_{code}")])
        keyboard.append([InlineKeyboardButton("⬅️ Atrás", callback_data="adm_gestionar_cmds")])
        await query.edit_message_text(
            f"🔑 Código: `{code}`\n"
            f"Estado: {estado}\n"
            f"{usado_por}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return

    if data.startswith("adm_cmd_toggle_"):
        code = data.split("adm_cmd_toggle_", 1)[1]
        cmd = col_comandos.find_one({"code": code})
        if cmd:
            nuevo = not cmd.get("activo", True)
            col_comandos.update_one({"code": code}, {"$set": {"activo": nuevo}})
        await query.answer("✅ Estado actualizado.")
        cmd = col_comandos.find_one({"code": code})
        estado = "✅ Activo" if cmd.get("activo") else "🔴 Desactivado"
        usado_por = f"Usado por ID: `{cmd['user_id']}`" if cmd.get("usado") else "Aún no usado"
        keyboard = []
        if cmd.get("activo"):
            keyboard.append([InlineKeyboardButton("🔴 Desactivar", callback_data=f"adm_cmd_toggle_{code}")])
        else:
            keyboard.append([InlineKeyboardButton("✅ Activar", callback_data=f"adm_cmd_toggle_{code}")])
        keyboard.append([InlineKeyboardButton("🗑️ Eliminar", callback_data=f"adm_cmd_eliminar_{code}")])
        keyboard.append([InlineKeyboardButton("⬅️ Atrás", callback_data="adm_gestionar_cmds")])
        await query.edit_message_text(
            f"🔑 Código: `{code}`\n"
            f"Estado: {estado}\n"
            f"{usado_por}",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(keyboard)
        )
        return

    if data.startswith("adm_cmd_eliminar_ok_"):
        code = data.split("adm_cmd_eliminar_ok_", 1)[1]
        col_comandos.delete_one({"code": code})
        await query.edit_message_text(
            f"🗑️ Comando `{code}` eliminado.",
            parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("⬅️ Atrás", callback_data="adm_gestionar_cmds")]]
            )
        )
        return

    if data.startswith("adm_cmd_eliminar_"):
        code = data.split("adm_cmd_eliminar_", 1)[1]
        await query.edit_message_text(
            f"⚠️ ¿Seguro que quieres eliminar el comando `{code}`?\n"
            f"Esta acción no se puede deshacer.",
            parse_mode="Markdown",
            reply_markup=menu_confirmar(f"adm_cmd_eliminar_ok_{code}", f"adm_cmd_ver_{code}")
        )
        return

def main():
    cargar_estado_admin()
    threading.Thread(target=run_web_server, daemon=True).start()
    app = Application.builder().token(TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.ALL, handle_message))

    print(f"Bot Almacenamiento Iniciado... (DB: {DB_NAME})")
    app.run_polling(allowed_updates=Update.ALL_TYPES, drop_pending_updates=True)

if __name__ == '__main__':
    main()
