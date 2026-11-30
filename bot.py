"""
Bot de rifas Telegram - versión 68
- Varias rifas, SQLite, reservas con caducidad, historial, pagos manuales,
  panel de administración, ganador y confirmación de premio.
- Mensajes privados opcionales desde una cuenta dedicada mediante Telethon.

IMPORTANTE:
La cuenta dedicada debe ser una cuenta propia/autorizada. Telethon inicia sesión
con API_ID/API_HASH y una sesión StringSession. No se debe compartir el archivo
.env ni la sesión con terceros.
"""
import os
import re
import io
import json
import html
import uuid
import asyncio
import logging
import random
import sqlite3
import shutil
import contextvars
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from pathlib import Path

import aiohttp
from aiohttp import web
from dotenv import load_dotenv
from telegram import (
    Update, InlineKeyboardButton, InlineKeyboardMarkup, InputFile,
    ReplyKeyboardMarkup, KeyboardButton
)
from telegram.ext import (
    Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler,
    ChatMemberHandler, ContextTypes, MessageHandler, TypeHandler, filters
)

load_dotenv()
logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO)
)
log = logging.getLogger("rifas")

BOT_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
# Credenciales para reiniciar este servicio desde el panel de Telegram.
RENDER_API_KEY = os.getenv("RENDER_API_KEY", "").strip()
RENDER_TARGET_SERVICE_ID = os.getenv("RENDER_TARGET_SERVICE_ID", os.getenv("RENDER_SERVICE_ID", "")).strip()
ADMIN_ID = int(os.getenv("ADMIN_TELEGRAM_ID", "0"))
DEFAULT_GROUP_ID = int(os.getenv("GROUP_CHAT_ID", "0"))
CHANNEL_CHAT_ID = int(os.getenv("CHANNEL_CHAT_ID", "0"))  # ID numérico del canal
# Se actualiza directamente desde Telegram Bot API; None hasta la primera consulta.
CHANNEL_MEMBER_COUNT = None
# Contador de respaldos en curso: durante ellos el monitor no debe cambiar el estado de las listas.
BACKUP_IN_PROGRESS = 0
CHANNEL_JOIN_URL = os.getenv("CHANNEL_JOIN_URL", "https://t.me/+sRdEndX3bwszY2Ix")
# Grupo comunitario separado del grupo interno usado para organizar las rifas.
COMMUNITY_GROUP_ID = int(os.getenv("COMMUNITY_GROUP_ID", "0"))
COMMUNITY_GROUP_JOIN_URL = os.getenv("COMMUNITY_GROUP_JOIN_URL", "https://t.me/+didZDftOZAhmZjdh")
# En Render, el disco persistente debe montarse normalmente en /var/data.
# Si DB_PATH no se define, usamos esa ubicación en Render y el archivo local fuera de Render.
# IMPORTANTE: /var/data solo es persistente si el servicio tiene un Persistent Disk montado allí.
_IS_RENDER = bool(os.getenv("RENDER_SERVICE_ID") or os.getenv("RENDER", "").lower() in {"1", "true", "yes"})
_DEFAULT_DB_PATH = "/var/data/rifas.sqlite3" if _IS_RENDER else "rifas.sqlite3"
DB_PATH = os.getenv("DB_PATH", _DEFAULT_DB_PATH)
Path(DB_PATH).expanduser().resolve().parent.mkdir(parents=True, exist_ok=True)

def migrate_legacy_database_if_needed():
    """Copia la SQLite anterior a la ruta persistente si el destino aún no existe."""
    target = Path(DB_PATH).expanduser().resolve()
    if target.exists() and target.stat().st_size > 0:
        return
    candidates = [Path("rifas.sqlite3"), Path("/opt/render/project/src/rifas.sqlite3")]
    for source in candidates:
        try:
            source = source.expanduser().resolve()
            if not source.is_file() or source == target or source.stat().st_size == 0:
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            source_conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True, timeout=30)
            target_conn = sqlite3.connect(str(target), timeout=30)
            try:
                source_conn.backup(target_conn)
            finally:
                target_conn.close()
                source_conn.close()
            log.warning(
                "Base de datos anterior migrada automáticamente de %s a %s",
                source, target
            )
            return
        except Exception:
            log.exception("No se pudo migrar la base de datos anterior desde %s", source)

PORT = int(os.getenv("PORT", "10000"))
RESERVATION_MINUTES = 5  # Primera ventana: 5 min para realizar el pago
PAY_BUTTON_MINUTES = 5   # Compatibilidad; el botón de pago no caduca
CURRENCY = "R$"  # Todos los valores de la rifa se expresan en reales brasileños
BACKUP_DIR = os.getenv("BACKUP_DIR", str(Path(DB_PATH).expanduser().parent / "backups"))
BACKUP_TIMEZONE = os.getenv("BACKUP_TIMEZONE", "America/Sao_Paulo")
MAINTENANCE_IMAGE = os.getenv("MAINTENANCE_IMAGE", str(Path(__file__).with_name("aviso_mantenimiento_v59.png")))
OPERATIONAL_IMAGE = os.getenv("OPERATIONAL_IMAGE", str(Path(__file__).with_name("aviso_operativo_v59.png")))
PENDING_RESTORE_PATH = Path(os.getenv("PENDING_RESTORE_PATH", str(Path(DB_PATH).expanduser().parent / "rifas_restore_pending.sqlite3")))
MAINTENANCE_ACTIVE = False
RESTORE_APPLIED_ON_STARTUP = False
_MAINTENANCE_WRITE_ALLOWED = contextvars.ContextVar("maintenance_write_allowed", default=False)
FLORIDA_PICK3_PDF = "https://files.floridalottery.com/exptkt/p3.pdf"
FLORIDA_PICK3_ANDROID_URL = "https://play.google.com/store/apps/details?id=com.flalottery.FLALOTTERY"
FLORIDA_PICK3_IOS_URL = "https://apps.apple.com/us/app/florida-lottery/id476160599"
# El enlace definitivo de descarga será configurado cuando lo proporcione el administrador.
DOWNLOAD_APP_URL = "https://play.google.com/store/apps/details?id=com.directacubana.labolita"
PICK3_AUTO_ANNOUNCE = os.getenv("PICK3_AUTO_ANNOUNCE", "false").lower() == "true"
PICK3_DRAW = os.getenv("PICK3_DRAW", "E").upper()  # M=mediodía, E=noche

# Cuenta dedicada: requiere una sesión autorizada de Telegram.
TELETHON_API_ID = os.getenv("TELETHON_API_ID", "")
TELETHON_API_HASH = os.getenv("TELETHON_API_HASH", "")
TELETHON_SESSION = os.getenv("TELETHON_SESSION", "")

user_client = None
db_lock = asyncio.Lock()
# Una única tarea de indicador de escritura por participante; se cancela al enviar
# la respuesta, al seleccionar otro participante o al vencer el tiempo máximo.
ADMIN_TYPING_TASKS = {}


def now_utc():
    return datetime.now(timezone.utc)


def iso_now():
    return now_utc().isoformat()


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    def _maintenance_authorizer(action, arg1, arg2, database_name, trigger_name):
        if MAINTENANCE_ACTIVE and not _MAINTENANCE_WRITE_ALLOWED.get():
            blocked = {
                sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
                sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TABLE,
                sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_CREATE_VIEW,
                sqlite3.SQLITE_DROP_INDEX, sqlite3.SQLITE_DROP_TABLE,
                sqlite3.SQLITE_DROP_TRIGGER, sqlite3.SQLITE_DROP_VIEW,
                sqlite3.SQLITE_ALTER_TABLE
            }
            if action in blocked:
                return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    conn.set_authorizer(_maintenance_authorizer)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS bot_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS pix_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT NOT NULL,
            key_text TEXT NOT NULL UNIQUE,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS number_picker_messages (
            raffle_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            chat_id INTEGER NOT NULL,
            message_id INTEGER NOT NULL,
            page INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (raffle_id, user_id),
            FOREIGN KEY (raffle_id) REFERENCES raffles(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS number_reservations (
            raffle_id INTEGER NOT NULL,
            number INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            name TEXT DEFAULT '',
            username TEXT DEFAULT '',
            expires_at TEXT NOT NULL,
            PRIMARY KEY (raffle_id, number),
            FOREIGN KEY (raffle_id) REFERENCES raffles(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_number_reservations_user ON number_reservations(user_id, raffle_id);
        CREATE TABLE IF NOT EXISTS raffle_progress_messages (
            raffle_id INTEGER NOT NULL, user_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL,
            PRIMARY KEY (raffle_id,user_id)
        );
        CREATE TABLE IF NOT EXISTS bot_users (
            user_id INTEGER PRIMARY KEY,
            first_name TEXT DEFAULT '',
            username TEXT DEFAULT '',
            joined_at TEXT NOT NULL,
            channel_member INTEGER NOT NULL DEFAULT 0,
            playing_blocked INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS raffles (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            group_id INTEGER NOT NULL,
            total_numbers INTEGER NOT NULL DEFAULT 100,
            price REAL NOT NULL DEFAULT 0,
            prize TEXT DEFAULT '',
            prize_value TEXT DEFAULT '',
            status TEXT NOT NULL DEFAULT 'active',
            draw_source TEXT DEFAULT 'manual',
            created_at TEXT NOT NULL,
            closed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS numbers (
            raffle_id INTEGER NOT NULL,
            number INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'available',
            user_id INTEGER,
            name TEXT DEFAULT '',
            username TEXT DEFAULT '',
            updated_at TEXT NOT NULL,
            PRIMARY KEY (raffle_id, number),
            FOREIGN KEY (raffle_id) REFERENCES raffles(id) ON DELETE CASCADE
        );
        CREATE TABLE IF NOT EXISTS requests (
            id TEXT PRIMARY KEY,
            raffle_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            username TEXT DEFAULT '',
            numbers_json TEXT NOT NULL,
            origin_chat INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            processed_at TEXT,
            FOREIGN KEY (raffle_id) REFERENCES raffles(id)
        );
        CREATE TABLE IF NOT EXISTS purchases (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            raffle_id INTEGER NOT NULL,
            request_id TEXT NOT NULL,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            username TEXT DEFAULT '',
            numbers_json TEXT NOT NULL,
            amount REAL NOT NULL DEFAULT 0,
            payment_receipt_file_id TEXT DEFAULT '',
            status TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY (raffle_id) REFERENCES raffles(id)
        );
        CREATE TABLE IF NOT EXISTS winners (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            raffle_id INTEGER NOT NULL,
            number INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            group_message_id INTEGER,
            prize_received INTEGER NOT NULL DEFAULT 0,
            announced_at TEXT NOT NULL,
            received_at TEXT,
            draw_result TEXT DEFAULT '',
            channel_message_id INTEGER,
            receipt_pending INTEGER NOT NULL DEFAULT 0,
            receipt_file_id TEXT DEFAULT '',
            FOREIGN KEY (raffle_id) REFERENCES raffles(id)
        );
        CREATE TABLE IF NOT EXISTS lottery_results (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            draw_date TEXT NOT NULL,
            draw_type TEXT NOT NULL,
            result TEXT NOT NULL,
            fireball TEXT DEFAULT '',
            source TEXT NOT NULL,
            fetched_at TEXT NOT NULL,
            UNIQUE(draw_date, draw_type)
        );
        CREATE TABLE IF NOT EXISTS audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            admin_id INTEGER,
            action TEXT NOT NULL,
            details TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS user_activity (
            user_id INTEGER PRIMARY KEY,
            first_name TEXT DEFAULT '',
            username TEXT DEFAULT '',
            last_action TEXT NOT NULL,
            last_seen TEXT NOT NULL,
            pending_label TEXT DEFAULT ''
        );
        """)
        activity_columns = {r[1] for r in con.execute("PRAGMA table_info(user_activity)")}
        if "activity_until" not in activity_columns:
            con.execute("ALTER TABLE user_activity ADD COLUMN activity_until TEXT DEFAULT ''")
        # Migración: registra si cada usuario conocido sigue en el canal.
        bot_user_columns = {r[1] for r in con.execute("PRAGMA table_info(bot_users)")}
        if "channel_member" not in bot_user_columns:
            con.execute("ALTER TABLE bot_users ADD COLUMN channel_member INTEGER NOT NULL DEFAULT 0")
        if "playing_blocked" not in bot_user_columns:
            con.execute("ALTER TABLE bot_users ADD COLUMN playing_blocked INTEGER NOT NULL DEFAULT 0")
        # Migraciones para publicación en canal y comprobante de recepción del premio.
        winner_columns = {r[1] for r in con.execute("PRAGMA table_info(winners)")}
        for col, declaration in [
            ("channel_message_id", "INTEGER"),
            ("receipt_pending", "INTEGER NOT NULL DEFAULT 0"),
            ("receipt_file_id", "TEXT DEFAULT ''")
        ]:
            if col not in winner_columns:
                con.execute(f"ALTER TABLE winners ADD COLUMN {col} {declaration}")
        # Flujo de entrega del premio: solicitud, llave PIX y comprobante de transferencia.
        winner_columns = {r[1] for r in con.execute("PRAGMA table_info(winners)")}
        for col, declaration in [
            ("prize_status", "TEXT NOT NULL DEFAULT 'announced'"),
            ("pix_key", "TEXT DEFAULT ''"),
            ("payout_receipt_file_id", "TEXT DEFAULT ''")
        ]:
            if col not in winner_columns:
                con.execute(f"ALTER TABLE winners ADD COLUMN {col} {declaration}")
        # Migraciones compatibles con bases de datos creadas por versiones anteriores.
        winner_columns = {r[1] for r in con.execute("PRAGMA table_info(winners)")}
        for col, declaration in [("prize_status", "TEXT NOT NULL DEFAULT 'announced'"), ("pix_key", "TEXT DEFAULT ''"), ("payout_receipt_file_id", "TEXT DEFAULT ''")]:
            if col not in winner_columns:
                con.execute(f"ALTER TABLE winners ADD COLUMN {col} {declaration}")
        raffle_columns = {r[1] for r in con.execute("PRAGMA table_info(raffles)")}
        if "prize_value" not in raffle_columns:
            con.execute("ALTER TABLE raffles ADD COLUMN prize_value TEXT DEFAULT ''")
        purchase_columns = {r[1] for r in con.execute("PRAGMA table_info(purchases)")}
        if "payment_receipt_file_id" not in purchase_columns:
            con.execute("ALTER TABLE purchases ADD COLUMN payment_receipt_file_id TEXT DEFAULT ''")
        request_columns = {r[1] for r in con.execute("PRAGMA table_info(requests)")}
        for col, declaration in [
            ("key_message_id", "INTEGER"),
            ("group_message_id", "INTEGER"),
            ("pay_button_at", "TEXT"),
            ("payment_deadline_at", "TEXT"),
            ("reported_at", "TEXT"),
            ("claim_receipt_file_id", "TEXT DEFAULT ''"),
            ("payment_receipt_file_id", "TEXT DEFAULT ''"),
            ("price_per_number", "REAL DEFAULT 0"),
            ("total_amount", "REAL DEFAULT 0"),
            ("reported_amount", "REAL DEFAULT 0")
        ]:
            if col not in request_columns:
                con.execute(f"ALTER TABLE requests ADD COLUMN {col} {declaration}")
        # En versiones anteriores, "pending" significaba que el admin ya podía revisar la solicitud.
        con.execute("UPDATE requests SET status='payment_reported' WHERE status='pending'")
        legacy_requests = con.execute(
            "SELECT id,raffle_id,numbers_json FROM requests WHERE status='payment_reported' AND total_amount=0"
        ).fetchall()
        for legacy in legacy_requests:
            try:
                legacy_count = len(json.loads(legacy["numbers_json"]))
                legacy_raffle = con.execute("SELECT price FROM raffles WHERE id=?", (legacy["raffle_id"],)).fetchone()
                legacy_price = float(legacy_raffle["price"]) if legacy_raffle else 0.0
                con.execute(
                    "UPDATE requests SET price_per_number=?,total_amount=? WHERE id=?",
                    (legacy_price, legacy_price * legacy_count, legacy["id"])
                )
            except Exception:
                log.exception("No se pudo migrar el importe de la solicitud antigua %s", legacy["id"])
        # Versión 49: migra la numeración histórica 1..100 a 00..99 una sola vez.
        # Conserva la relación entre cada número, participante, solicitud, compra y ganador.
        number_format = con.execute(
            "SELECT setting_value FROM bot_settings WHERE setting_key='number_format_00_99_v49'"
        ).fetchone()
        if not number_format:
            raffle_ids = [int(x[0]) for x in con.execute("SELECT id FROM raffles").fetchall()]
            for raffle_id in raffle_ids:
                nums = con.execute(
                    "SELECT COUNT(*),MIN(number),MAX(number),SUM(CASE WHEN number=0 THEN 1 ELSE 0 END) "
                    "FROM numbers WHERE raffle_id=?", (raffle_id,)
                ).fetchone()
                if nums and nums[0] and nums[3] == 0 and nums[1] >= 1 and nums[2] <= 100:
                    con.execute("UPDATE numbers SET number=number+1000 WHERE raffle_id=?", (raffle_id,))
                    con.execute("UPDATE numbers SET number=number-1001 WHERE raffle_id=?", (raffle_id,))
            for table in ("requests", "purchases"):
                for old in con.execute(f"SELECT rowid AS _rid,numbers_json FROM {table}").fetchall():
                    try:
                        old_numbers = json.loads(old["numbers_json"] or "[]")
                        new_numbers = [int(n)-1 if 1 <= int(n) <= 100 else int(n) for n in old_numbers]
                        con.execute(f"UPDATE {table} SET numbers_json=? WHERE rowid=?", (json.dumps(new_numbers), old["_rid"]))
                    except Exception:
                        log.exception("No se pudo convertir la numeración histórica de %s", table)
            con.execute("UPDATE winners SET number=number-1 WHERE number BETWEEN 1 AND 100")
            con.execute(
                "INSERT INTO bot_settings(setting_key,setting_value) VALUES('number_format_00_99_v49','1')"
            )
        # Cierra automáticamente listas antiguas que ya tenían todos sus números aprobados.
        con.execute(
            """UPDATE raffles SET status='sold_out',closed_at=COALESCE(closed_at,?)
               WHERE status='active' AND id IN (
                   SELECT n.raffle_id FROM numbers n
                   WHERE n.status='occupied' AND n.number>=0
                     AND n.number<(SELECT r2.total_numbers FROM raffles r2 WHERE r2.id=n.raffle_id)
                   GROUP BY n.raffle_id
                   HAVING COUNT(*) >= (SELECT r.total_numbers FROM raffles r WHERE r.id=n.raffle_id)
               )""",
            (iso_now(),)
        )
        # Impide nombres duplicados (ignorando mayúsculas/minúsculas y espacios externos).
        # El trigger protege también frente a dos creaciones casi simultáneas.
        con.executescript("""
        CREATE TRIGGER IF NOT EXISTS prevent_duplicate_raffle_name_insert
        BEFORE INSERT ON raffles
        WHEN EXISTS (SELECT 1 FROM raffles WHERE lower(trim(name))=lower(trim(NEW.name)))
        BEGIN SELECT RAISE(ABORT, 'duplicate_raffle_name'); END;
        CREATE TRIGGER IF NOT EXISTS prevent_duplicate_raffle_name_update
        BEFORE UPDATE OF name ON raffles
        WHEN EXISTS (SELECT 1 FROM raffles WHERE id<>NEW.id AND lower(trim(name))=lower(trim(NEW.name)))
        BEGIN SELECT RAISE(ABORT, 'duplicate_raffle_name'); END;
        """)
        # Versión 35: las llaves PIX se registran exclusivamente desde el panel.
        # Limpia una sola vez las llaves heredadas de versiones anteriores; no vuelve
        # a borrarlas en reinicios posteriores.
        pix_reset = con.execute(
            "SELECT setting_value FROM bot_settings WHERE setting_key='pix_manual_reset_v35'"
        ).fetchone()
        if not pix_reset:
            con.execute("DELETE FROM pix_keys")
            con.execute("DELETE FROM bot_settings WHERE setting_key IN ('pix_rotation_remaining','pix_rotation_last')")
            con.execute(
                "INSERT INTO bot_settings(setting_key,setting_value) VALUES('pix_manual_reset_v35','1')"
            )
        # El administrador controla manualmente si se aceptan nuevas jugadas.
        con.execute("INSERT OR IGNORE INTO bot_settings(setting_key,setting_value) VALUES('playing_enabled','0')")
        # El número de miembros no se calcula desde SQLite. Tras conectar con Telegram,
        # refresh_channel_member_count() consulta getChatMemberCount solo para informar;
        # nunca bloquea ni desbloquea listas automáticamente.
        local_user_rows = int(con.execute("SELECT COUNT(*) FROM bot_users").fetchone()[0])
        log.info(
            "Base local cargada: %s perfiles del bot; el contador oficial del canal se consultará a Telegram. DB=%s",
            local_user_rows, Path(DB_PATH).expanduser().resolve()
        )
        # No se borran listas al arrancar: init_db solo crea/migra tablas y conserva los registros.


def audit(action, details, admin_id=None):
    with db() as con:
        con.execute(
            "INSERT INTO audit_log(admin_id,action,details,created_at) VALUES(?,?,?,?)",
            (admin_id, action, details, iso_now())
        )


def is_admin(user_id):
    return user_id == ADMIN_ID and ADMIN_ID != 0


def get_active_raffle(group_id=None):
    group_id = group_id or DEFAULT_GROUP_ID
    with db() as con:
        row = con.execute(
            "SELECT * FROM raffles WHERE group_id=? AND status IN ('active','blocked') ORDER BY id DESC LIMIT 1",
            (group_id,)
        ).fetchone()
        return dict(row) if row else None


def get_raffle(raffle_id):
    with db() as con:
        row = con.execute("SELECT * FROM raffles WHERE id=?", (raffle_id,)).fetchone()
        return dict(row) if row else None


def stats(raffle_id):
    with db() as con:
        r = con.execute("SELECT * FROM raffles WHERE id=?", (raffle_id,)).fetchone()
        if not r:
            return None
        # Cuenta únicamente los números válidos de la lista (00–99 en listas de 100).
        # Esto evita que registros heredados fuera del rango, como el número 100,
        # inflen el total de disponibles y produzcan cifras como 101 libres.
        counts = {x["status"]: x["n"] for x in con.execute(
            "SELECT status,COUNT(*) n FROM numbers "
            "WHERE raffle_id=? AND number>=0 AND number<? GROUP BY status",
            (raffle_id, int(r["total_numbers"]))
        )}
        occupied = counts.get("occupied", 0)
        pending = counts.get("pending", 0)
        available = counts.get("available", 0)
        revenue = con.execute(
            "SELECT COALESCE(SUM(amount),0) FROM purchases WHERE raffle_id=? AND status='approved'",
            (raffle_id,)
        ).fetchone()[0]
        return {
            "name": r["name"], "status": r["status"], "total": r["total_numbers"],
            "occupied": occupied, "pending": pending, "available": available,
            "revenue": float(revenue), "price": float(r["price"]), "group_id": r["group_id"]
        }


def progress_bar(occupied, total, width=20):
    """Barra de progreso con segmentos verdes visibles desde el primer número."""
    total = max(int(total or 0), 1)
    count = max(0, min(total, int(occupied or 0)))
    ratio = count / total
    filled = min(width, int(ratio * width + 0.999999)) if count else 0
    percent = int(round(ratio * 100))
    return f"{'🟩' * filled}{'⬜' * (width - filled)} {percent}%"


def is_playing_enabled():
    with db() as con:
        row = con.execute("SELECT setting_value FROM bot_settings WHERE setting_key='playing_enabled'").fetchone()
    return bool(row and row[0] == '1')


def set_playing_enabled(enabled):
    with db() as con:
        con.execute("INSERT INTO bot_settings(setting_key,setting_value) VALUES('playing_enabled',?) "
                    "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
                    ('1' if enabled else '0',))


def participant_progress_label():
    """Texto compacto y no interactivo para informar el avance hacia 100 usuarios."""
    count = eligible_user_count()
    return f"Usuarios registrados: {count}"


def play_status_text():
    return (participant_progress_label() + "\n" +
            f"🎟️ Jugadas: {'HABILITADAS' if is_playing_enabled() else 'BLOQUEADAS'}")


def _get_setting(key):
    with db() as con:
        row = con.execute("SELECT setting_value FROM bot_settings WHERE setting_key=?", (key,)).fetchone()
    return row[0] if row else None


def _set_setting(key, value):
    with db() as con:
        con.execute(
            "INSERT INTO bot_settings(setting_key,setting_value) VALUES(?,?) "
            "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
            (key, str(value))
        )


def admin_user_count_keyboard(count):
    """Teclado persistente con el contador integrado en una opción del panel."""
    return InlineKeyboardMarkup([])


async def update_admin_counter(context, count=None):
    """Actualiza el teclado persistente del administrador con el contador actual."""
    try:
        current = eligible_user_count() if count is None else int(count)
        await context.bot.send_message(
            chat_id=ADMIN_ID,
            text=f"👥 Miembros del canal: {current}",
            reply_markup=admin_keyboard()
        )
    except Exception:
        log.info("No se pudo actualizar automáticamente el contador del panel admin", exc_info=True)


async def update_user_counters(context, count=None):
    """No crea mensajes sueltos: el contador se integra en el teclado persistente del usuario."""
    return


async def broadcast_unlocked_lists(context, raffle_names):
    """Notifica a los participantes cuando el administrador habilita listas concretas."""
    names = list(dict.fromkeys(str(name) for name in raffle_names if name))
    if not names:
        return
    with db() as con:
        user_ids = [int(r[0]) for r in con.execute(
            "SELECT user_id FROM bot_users WHERE channel_member=1 ORDER BY joined_at"
        ).fetchall()]
    names_text = "\n".join(f"🎟️ {name}" for name in names)
    message = (
        "🎉 ¡YA PUEDES JUGAR!\n\n"
        "El administrador ha desbloqueado las siguientes listas:\n\n"
        f"{names_text}\n\n"
        "Entra en «🎟️ Ver listas activas» en el menú del bot para consultar los números disponibles y participar."
    )
    sent = 0
    for user_id in user_ids:
        try:
            await context.bot.send_message(chat_id=user_id, text=message, reply_markup=user_keyboard())
            sent += 1
        except Exception:
            log.info("No se pudo avisar del desbloqueo al usuario %s", user_id, exc_info=True)
        await asyncio.sleep(0.05)
    log.info("Aviso de listas desbloqueadas enviado a %s de %s usuarios", sent, len(user_ids))


async def notify_member_count(context, count):
    """Actualiza los contadores visibles y avisa al admin una sola vez al llegar a 100."""
    await update_admin_counter(context, count)
    await update_user_counters(context, count)
    if count < 100:
        return

    with db() as con:
        already_notified = con.execute(
            "SELECT setting_value FROM bot_settings WHERE setting_key='minimum100_notified'"
        ).fetchone()
        if already_notified and already_notified[0] == '1':
            return
        con.execute(
            "INSERT INTO bot_settings(setting_key,setting_value) VALUES('minimum100_notified','1') "
            "ON CONFLICT(setting_key) DO UPDATE SET setting_value='1'"
        )
    try:
        await context.bot.send_message(
            ADMIN_ID,
            "🎉 ¡SE ALCANZÓ EL MÍNIMO DE 100 USUARIOS!\n\n"
            "Ya puedes desbloquear una lista o todas desde «🔓 Desbloquear jugadas». "
            "Al desbloquearlas, los participantes recibirán automáticamente un aviso.",
            reply_markup=admin_keyboard()
        )
    except Exception:
        log.exception("No se pudo avisar al administrador al alcanzar 100 usuarios")


async def notify_user_ready(context, user_id, count):
    try:
        await context.bot.send_message(
            chat_id=int(user_id),
            text=(
                "🎉 ¡YA SE ALCANZÓ EL MÍNIMO DE 100 USUARIOS!\n\n"
                f"La comunidad tiene {count} usuarios registrados en el bot. "
                "El administrador recibió el aviso para desbloquear las jugadas. Te notificaremos cuando "
                "las habilite; mientras tanto puedes consultar las listas y su disponibilidad."
            ),
            reply_markup=user_keyboard()
        )
        return True
    except Exception:
        log.info("No se pudo notificar por privado al usuario %s", user_id, exc_info=True)
        return False


async def notify_threshold_reached(context, count):
    """Avisa a todos los usuarios registrados que siguen siendo miembros del canal."""
    with db() as con:
        user_ids = [int(r[0]) for r in con.execute(
            "SELECT user_id FROM bot_users WHERE channel_member=1 ORDER BY joined_at"
        ).fetchall()]
    sent = 0
    for user_id in user_ids:
        if await notify_user_ready(context, user_id, count):
            sent += 1
        # Mantiene el envío por debajo del límite global habitual de Telegram.
        await asyncio.sleep(0.05)
    log.info("Aviso de umbral enviado a %s de %s usuarios elegibles", sent, len(user_ids))


async def refresh_channel_member_count(bot, enforce_minimum=True):
    """Consulta Telegram y excluye al propietario y al propio bot del contador."""
    global CHANNEL_MEMBER_COUNT
    if not CHANNEL_CHAT_ID:
        log.error("No se puede consultar el total de miembros: CHANNEL_CHAT_ID no está configurado.")
        return None
    try:
        telegram_total = int(await bot.get_chat_member_count(chat_id=CHANNEL_CHAT_ID))

        # El Bot API no incluye el ID del propietario en getChat; se obtiene
        # consultando los administradores y localizando el status 'creator'.
        excluded_ids = {int(bot.id)}  # el bot administrador nunca es usuario contabilizable
        owner_found = False
        try:
            administrators = await bot.get_chat_administrators(chat_id=CHANNEL_CHAT_ID)
            for administrator in administrators:
                if getattr(administrator, "status", None) == "creator":
                    excluded_ids.add(int(administrator.user.id))
                    owner_found = True
                    break
        except Exception:
            log.exception("No se pudo identificar al propietario del canal para excluirlo del contador.")

        if not owner_found:
            log.warning("Telegram no devolvió el administrador con status creator; no se puede excluir con certeza al propietario.")
        # Ambos IDs son miembros del canal, así que se descuentan del total oficial.
        count = max(0, telegram_total - len(excluded_ids))
        CHANNEL_MEMBER_COUNT = count
        log.info(
            "Telegram informa %s miembros; se excluyen %s cuentas (propietario detectado=%s). Total contabilizado=%s.",
            telegram_total, len(excluded_ids), owner_found, count
        )
        # El contador es exclusivamente informativo: nunca debe cambiar el estado
        # de las listas ni deshabilitar las jugadas. El administrador decide cuándo
        # bloquear o desbloquear desde su panel, independientemente del total.
        if count < 100:
            log.info(
                "Contador actualizado: %s usuarios contabilizables. No se bloquean listas automáticamente; el estado queda bajo control del administrador.",
                count
            )
        return count
    except Exception:
        log.exception("No se pudo consultar el total de miembros del canal mediante Telegram.")
        return CHANNEL_MEMBER_COUNT


async def get_three_counts(bot):
    """Devuelve (usuarios registrados, canal, grupo), descontando bot y propietario."""
    if not CHANNEL_CHAT_ID or not COMMUNITY_GROUP_ID:
        return None
    with db() as con:
        registered = int(con.execute(
            "SELECT COUNT(*) FROM bot_users WHERE channel_member=1"
        ).fetchone()[0])
    async def human_count(chat_id):
        total = int(await bot.get_chat_member_count(chat_id=chat_id))
        excluded = {int(bot.id)}
        try:
            admins = await bot.get_chat_administrators(chat_id=chat_id)
            for a in admins:
                if getattr(a, "status", None) == "creator":
                    excluded.add(int(a.user.id))
                    break
        except Exception:
            log.exception("No se pudo identificar al propietario del chat %s", chat_id)
        return max(0, total - len(excluded))
    channel = await human_count(CHANNEL_CHAT_ID)
    group = await human_count(COMMUNITY_GROUP_ID)
    return registered, channel, group


async def synchronize_automatic_play_gate(bot):
    """Solo habilita jugadas si los tres contadores son iguales y >=100."""
    counts = await get_three_counts(bot)
    if not counts:
        set_playing_enabled(False)
        return None
    should_enable = counts[0] == counts[1] == counts[2] and counts[0] >= 100
    was_enabled = is_playing_enabled()
    set_playing_enabled(should_enable)
    if should_enable and not was_enabled:
        try:
            await bot.send_message(
                chat_id=ADMIN_ID,
                text=f"🎉 Jugadas habilitadas automáticamente. Los tres contadores coinciden: {counts[0]} usuarios.",
                reply_markup=admin_keyboard()
            )
        except Exception:
            log.exception("No se pudo avisar al administrador del desbloqueo automático")
    elif not should_enable and was_enabled:
        log.warning("Jugadas bloqueadas automáticamente por discrepancia o descenso del mínimo: %s", counts)
    return counts


async def channel_member_count_monitor(bot):
    """Revisa el total del canal cada minuto como respaldo de los eventos inmediatos."""
    while True:
        await asyncio.sleep(60)
        previous_count = eligible_user_count()
        current_count = await refresh_channel_member_count(bot)
        try:
            three_counts = await synchronize_automatic_play_gate(bot)
            if three_counts:
                log.info("Contadores de habilitación (bot/canal/grupo): %s", three_counts)
        except Exception:
            log.exception("No se pudieron sincronizar los tres contadores")
        if current_count is not None and current_count != previous_count:
            log.info("El contador cambió durante la comprobación automática: %s -> %s", previous_count, current_count)
            try:
                await bot.send_message(
                    chat_id=ADMIN_ID,
                    text=f"👥 Miembros del canal: {current_count}",
                    reply_markup=admin_keyboard()
                )
            except Exception:
                log.exception("No se pudo actualizar el contador del administrador tras la comprobación automática")


async def sync_known_channel_members(bot):
    """Revisa automáticamente al arrancar a TODOS los usuarios ya registrados.

    El total registrado se conserva aunque la API de Telegram falle al consultar
    la membresía del canal. channel_member solo se actualiza cuando la consulta
    devuelve un resultado concluyente.
    """
    with db() as con:
        user_ids = [int(r[0]) for r in con.execute(
            "SELECT user_id FROM bot_users ORDER BY joined_at"
        ).fetchall()]
    registered_total = len(user_ids)
    if not CHANNEL_CHAT_ID:
        log.warning(
            "Arranque: se encontraron %s usuarios registrados. No se pudo verificar el canal "
            "porque CHANNEL_CHAT_ID no está configurado; los registros se conservaron.",
            registered_total
        )
        return

    verified = 0
    api_errors = 0
    for user_id in user_ids:
        try:
            allowed, reason = await channel_access_status(bot, user_id)
            if str(reason).startswith("api_error:") or reason == "config_missing":
                api_errors += 1
                continue
            with db() as con:
                con.execute(
                    "UPDATE bot_users SET channel_member=? WHERE user_id=?",
                    (1 if allowed else 0, user_id)
                )
            if allowed:
                verified += 1
        except Exception:
            api_errors += 1
            log.exception("No se pudo sincronizar membresía del usuario %s", user_id)
        # Evita ráfagas excesivas de consultas a Telegram en bases grandes.
        await asyncio.sleep(0.03)

    total_after = eligible_user_count()
    log.info(
        "RECONCILIACIÓN DE ARRANQUE: %s usuarios registrados encontrados; "
        "%s miembros del canal verificados; %s consultas con error; contador=%s.",
        registered_total, verified, api_errors, total_after
    )


async def channel_access_status(bot, user_id):
    """Devuelve (acceso, motivo) para no confundir un fallo de API con falta de membresía."""
    if not CHANNEL_CHAT_ID:
        log.error("CHANNEL_CHAT_ID no configurado; no se puede verificar el acceso al canal")
        return False, "config_missing"
    try:
        member = await bot.get_chat_member(chat_id=CHANNEL_CHAT_ID, user_id=user_id)
        status = member.status
        # En supergrupos Telegram puede devolver 'restricted' con is_member=True.
        if status in {"member", "administrator", "creator"} or (status == "restricted" and getattr(member, "is_member", False)):
            return True, status
        return False, status
    except Exception as exc:
        log.exception("No se pudo verificar membresía del usuario %s en CHANNEL_CHAT_ID=%s", user_id, CHANNEL_CHAT_ID)
        return False, f"api_error:{type(exc).__name__}"


async def has_channel_access(bot, user_id):
    allowed, _reason = await channel_access_status(bot, user_id)
    return allowed


async def community_access_status(bot, user_id):
    """Comprueba pertenencia al grupo comunitario sin confundir errores de API con ausencia."""
    if not COMMUNITY_GROUP_ID:
        log.error("COMMUNITY_GROUP_ID no configurado; no se puede verificar el grupo comunitario")
        return False, "config_missing"
    try:
        member = await bot.get_chat_member(chat_id=COMMUNITY_GROUP_ID, user_id=user_id)
        status = member.status
        if status in {"member", "administrator", "creator"} or (status == "restricted" and getattr(member, "is_member", False)):
            return True, status
        return False, status
    except Exception as exc:
        log.exception("No se pudo verificar membresía del usuario %s en grupo comunitario %s", user_id, COMMUNITY_GROUP_ID)
        return False, f"api_error:{type(exc).__name__}"


async def has_required_community_access(bot, user_id):
    channel_ok, _ = await channel_access_status(bot, user_id)
    if not channel_ok:
        return False
    group_ok, _ = await community_access_status(bot, user_id)
    return group_ok


async def channel_diagnostic_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Diagnóstico del canal para el administrador, sin exponerlo a participantes."""
    if not update.effective_user or not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ No autorizado.")
        return
    if not CHANNEL_CHAT_ID:
        await update.effective_message.reply_text(
            "❌ CHANNEL_CHAT_ID está vacío o es 0. Configura el ID numérico del canal en las variables de entorno."
        )
        return
    try:
        chat = await context.bot.get_chat(CHANNEL_CHAT_ID)
        bot_member = await context.bot.get_chat_member(CHANNEL_CHAT_ID, context.bot.id)
        status = bot_member.status
        bot_admin = status in {"administrator", "creator"}
        with db() as con:
            verified_channel_members = int(con.execute(
                "SELECT COUNT(*) FROM bot_users WHERE channel_member=1"
            ).fetchone()[0])
        await update.effective_message.reply_text(
            "🔎 DIAGNÓSTICO DEL CANAL\n"
            f"Canal detectado: {chat.title or 'sin título'}\n"
            f"ID configurado: {CHANNEL_CHAT_ID}\n"
            f"Estado del bot: {status}\n"
            f"Bot administrador: {'sí' if bot_admin else 'NO'}\n"
            f"Miembros actuales del canal (consulta directa a Telegram): {eligible_user_count()}\n"
            f"De ellos, miembros del canal verificados: {verified_channel_members}\n"
            "Mínimo para mantener las listas habilitables: 100\n\n"
            + ("✅ El bot ve el canal y tiene permisos de administrador." if bot_admin else
               "⚠️ Añade el bot como administrador del canal y vuelve a ejecutar /diagnostico_canal.")
        )
    except Exception as exc:
        log.exception("Diagnóstico de canal fallido para CHANNEL_CHAT_ID=%s", CHANNEL_CHAT_ID)
        await update.effective_message.reply_text(
            f"❌ No puedo acceder al canal configurado (ID {CHANNEL_CHAT_ID}).\n"
            f"Error de Telegram: {type(exc).__name__}: {exc}\n\n"
            "Comprueba que CHANNEL_CHAT_ID sea el ID numérico correcto del canal (normalmente empieza por -100) "
            "y que el bot esté añadido como administrador. El enlace t.me/+... no es el ID."
        )


async def require_channel(update, context):
    """Mantiene el canal obligatorio y añade el grupo comunitario como segundo requisito."""
    user = update.effective_user
    if user:
        channel_ok, channel_reason = await channel_access_status(context.bot, user.id)
        if channel_ok:
            group_ok, group_reason = await community_access_status(context.bot, user.id)
            if group_ok:
                return True
            if group_reason == "config_missing":
                message = "⚠️ El grupo comunitario aún no está configurado por el administrador."
            elif str(group_reason).startswith("api_error:"):
                message = "⚠️ No pude verificar tu pertenencia al grupo. Avisa al administrador."
            else:
                message = "🔒 También debes unirte al grupo comunitario para utilizar el bot."
        elif channel_reason == "config_missing":
            message = "⚠️ El canal oficial aún no está configurado por el administrador."
        elif str(channel_reason).startswith("api_error:"):
            message = "⚠️ No pude verificar tu pertenencia al canal. Avisa al administrador."
        else:
            message = "🔒 Primero debes unirte al canal oficial y al grupo comunitario."
    else:
        message = "🔒 Debes unirte al canal oficial y al grupo comunitario."
    if update.effective_message:
        await update.effective_message.reply_text(
            message + " Después pulsa «Ya me uní · Verificar».",
            reply_markup=channel_join_keyboard()
        )
    return False


def user_keyboard():
    """Panel fijo de opciones con contador integrado en el propio teclado."""
    count = eligible_user_count()
    return ReplyKeyboardMarkup(
        [
            # El contador permanece solo en la primera fila.
            [KeyboardButton(f"👥 Usuarios Registrados ({count})")],
            # Los demás botones se organizan en parejas, en forma de cuadrícula.
            [KeyboardButton("🎟️ Ver listas activas"), KeyboardButton("🎟️ Mis jugadas")],
            [KeyboardButton("🏆 Mis premios"), KeyboardButton("📚 Resultados y ganadores")],
            [KeyboardButton("🆘 Ayuda / soporte"), KeyboardButton("📲 Descargar aplicación")],
        ],
        resize_keyboard=True, is_persistent=True,
        input_field_placeholder="Selecciona una opción"
    )


async def refresh_user_progress_panels(context, raffle_id):
    """Envía la barra actualizada a usuarios registrados para renovar su teclado persistente."""
    raffle = get_raffle(raffle_id)
    if not raffle:
        return
    st = stats(raffle_id)
    in_use = st['occupied'] + st['pending']
    text = (f"📊 AVANCE DE LA LISTA «{raffle['name']}»\n"
            f"{progress_bar(in_use, st['total'])}\n"
            f"{in_use} de {st['total']} números ocupados o en proceso ({int(round(in_use*100/max(st['total'],1)))}%).\n"
            f"Quedan {st['available']} disponibles.")
    with db() as con:
        ids = [int(r[0]) for r in con.execute("SELECT user_id FROM bot_users").fetchall()]
    for user_id in ids:
        try:
            await context.bot.send_message(user_id, text, reply_markup=user_keyboard())
        except Exception:
            log.debug("No se pudo actualizar el panel de progreso del usuario %s", user_id, exc_info=True)
        await asyncio.sleep(0.035)




def build_public_results():
    """Devuelve todos los ganadores guardados; los resultados externos son opcionales."""
    with db() as con:
        winners = con.execute(
            """SELECT w.*, COALESCE(r.name,'Lista eliminada') AS raffle_name,
                      COALESCE(r.prize,'Transferencia PIX') AS prize,
                      COALESCE(r.prize_value,'') AS prize_value, COALESCE(r.price,0) AS price,
                      COALESCE(r.total_numbers,100) AS total_numbers
               FROM winners w LEFT JOIN raffles r ON r.id=w.raffle_id
               ORDER BY w.announced_at DESC,w.id DESC"""
        ).fetchall()
        columns = {r[1] for r in con.execute("PRAGMA table_info(lottery_results)")}
        if columns:
            fireball_expr = "fireball" if "fireball" in columns else "'' AS fireball"
            draws = con.execute(
                f"SELECT draw_date,draw_type,result,{fireball_expr} FROM lottery_results ORDER BY draw_date DESC LIMIT 30"
            ).fetchall()
        else:
            draws=[]
    blocks=[]
    for row in winners:
        status = "Premio recibido" if row["prize_received"] else "Entrega pendiente"
        blocks.append("🏆 <b>GANADOR</b>\n"
            f"🎟️ <b>Lista:</b> {html.escape(str(row['raffle_name']))}\n"
            f"🎯 <b>Número ganador:</b> {int(row['number']):02d}\n"
            f"👤 <b>Ganador:</b> <a href=\"tg://user?id={int(row['user_id'])}\">{html.escape(str(row['name'] or 'Participante'))}</a>\n"
            f"💰 <b>Premio:</b> {html.escape(str(row['prize']))} · {html.escape(format_brl(raffle_prize_amount(row)))}\n"
            f"📌 <b>Estado:</b> {status}\n"
            f"📅 <b>Fecha:</b> {html.escape(str(row['announced_at'] or 'No registrada')[:19].replace('T',' '))}")
    for row in draws:
        blocks.append("🎯 <b>FLORIDA PICK 3</b>\n"
            f"📅 <b>Fecha:</b> {html.escape(str(row['draw_date']))}\n"
            f"🕒 <b>Sorteo:</b> {'Mediodía' if row['draw_type']=='M' else 'Noche'}\n"
            f"🔢 <b>Resultado:</b> {html.escape(str(row['result']))}"
            + (f" · Fireball: {html.escape(str(row['fireball']))}" if row['fireball'] else ""))
    return "📚 RESULTADOS Y GANADORES", "\n\n".join(blocks) if blocks else "Todavía no hay resultados ni ganadores registrados."



async def send_public_results(message):
    title, body = build_public_results()
    # Telegram limita cada mensaje; dividir por registros sin truncar el historial.
    blocks = body.split("\n\n")
    chunks, current = [], ""
    for block in blocks:
        candidate = block if not current else current + "\n\n" + block
        if len(candidate) > 3500 and current:
            chunks.append(current)
            current = block
        else:
            current = candidate
    if current:
        chunks.append(current)
    await message.reply_text(title, parse_mode="HTML", reply_markup=user_keyboard())
    for chunk in chunks:
        await message.reply_text(chunk, parse_mode="HTML", reply_markup=user_keyboard())
        await asyncio.sleep(0.04)

def _safe_numbers_json(raw):
    try:
        values = json.loads(raw or "[]")
        return [int(n) for n in values if 0 <= int(n) <= 99]
    except (TypeError, ValueError, json.JSONDecodeError):
        return []


def build_user_stats(uid, action):
    """Construye las consultas de usuario con HTML seguro y sin depender de joins internos."""
    with db() as con:
        if action == "plays":
            rows = con.execute(
                """SELECT p.*, COALESCE(r.name, 'Lista eliminada') AS raffle_name
                   FROM purchases p LEFT JOIN raffles r ON r.id=p.raffle_id
                   WHERE p.user_id=? ORDER BY p.id ASC""", (uid,)
            ).fetchall()
            winner_rows = con.execute(
                "SELECT raffle_id,number FROM winners WHERE user_id=? ORDER BY id ASC", (uid,)
            ).fetchall()
            winning_numbers = {}
            for wr in winner_rows:
                winning_numbers.setdefault(int(wr["raffle_id"]), set()).add(int(wr["number"]))
            pending = con.execute(
                """SELECT rq.*, COALESCE(r.name, 'Lista eliminada') AS raffle_name
                   FROM requests rq LEFT JOIN raffles r ON r.id=rq.raffle_id
                   WHERE rq.user_id=? AND rq.status IN
                   ('awaiting_button','key_requested','awaiting_user_click','awaiting_payment_amount',
                    'payment_reported','awaiting_payment_receipt','claim_pending','expired')
                   ORDER BY rq.created_at ASC, rq.id ASC""", (uid,)
            ).fetchall()
            blocks=[]
            for r in rows:
                nums=_safe_numbers_json(r["numbers_json"])
                won=sorted(set(nums) & winning_numbers.get(int(r["raffle_id"]), set()))
                block=("🎟️ <b>JUGADA REGISTRADA</b>\n"
                       f"📋 <b>Lista:</b> {html.escape(str(r['raffle_name']))}\n"
                       f"🔢 <b>Números:</b> {', '.join(f'{n:02d}' for n in nums) or 'No disponibles'}\n"
                       f"💰 <b>Importe:</b> {html.escape(format_brl(r['amount']))}\n"
                       f"📌 <b>Estado:</b> {html.escape(str(r['status']).upper())}")
                if won:
                    block += "\n🏆 <b>¡FUISTE GANADOR EN ESTA JUGADA!</b>\n🎯 <b>Número ganador:</b> " + ", ".join(f"{n:02d}" for n in won)
                blocks.append(block)
            for r in pending:
                nums=_safe_numbers_json(r["numbers_json"])
                blocks.append("⏳ <b>SOLICITUD EN PROCESO</b>\n"
                              f"📋 <b>Lista:</b> {html.escape(str(r['raffle_name']))}\n"
                              f"🔢 <b>Números:</b> {', '.join(f'{n:02d}' for n in nums) or 'No disponibles'}\n"
                              f"💰 <b>Importe:</b> {html.escape(format_brl(r['total_amount'] or 0))}\n"
                              f"📌 <b>Estado:</b> {html.escape(str(r['status']).upper())}")
            title, empty = "🎟️ MIS JUGADAS", "Todavía no tienes jugadas registradas."
        elif action == "prizes":
            rows = con.execute(
                """SELECT w.*, COALESCE(r.name,'Lista eliminada') AS raffle_name,
                          COALESCE(r.prize,'Premio entregado mediante transferencia PIX') AS prize,
                          COALESCE(r.prize_value,'') AS prize_value, COALESCE(r.price,0) AS price,
                          COALESCE(r.total_numbers,100) AS total_numbers
                   FROM winners w LEFT JOIN raffles r ON r.id=w.raffle_id
                   WHERE w.user_id=? ORDER BY w.id ASC""", (uid,)
            ).fetchall()
            blocks=[]
            for r in rows:
                blocks.append("🏆 <b>PREMIO GANADO</b>\n"
                    f"🎟️ <b>Lista:</b> {html.escape(str(r['raffle_name']))}\n"
                    f"🎯 <b>Número ganador:</b> {int(r['number']):02d}\n"
                    f"🎁 <b>Premio:</b> {html.escape(str(r['prize']))}\n"
                    f"💰 <b>Monto:</b> {html.escape(format_brl(raffle_prize_amount(r)))}\n"
                    f"📌 <b>Estado:</b> {'RECIBIDO' if r['prize_received'] else 'PENDIENTE DE CONFIRMACIÓN'}\n"
                    f"📅 <b>Fecha:</b> {html.escape(str(r['announced_at'] or 'No registrada')[:19].replace('T',' '))}")
            title, empty = "🏆 MIS PREMIOS", "Todavía no tienes premios registrados. Cuando ganes una lista, aparecerá aquí."
        else:
            raise ValueError(f"Acción de estadísticas desconocida: {action}")
    return title, "\n\n".join(blocks) if blocks else empty


def admin_keyboard():
    """Teclado persistente del administrador con el contador integrado."""
    count = eligible_user_count()
    return ReplyKeyboardMarkup(
        [
            [KeyboardButton(f"👥 Usuarios Registrados ({count})")],
            [KeyboardButton("➕ Crear lista"), KeyboardButton("📋 Listas activas")],
            [KeyboardButton("📊 Estadísticas"), KeyboardButton("🏆 Indicar Número Ganador")],
            [KeyboardButton("👥 Historial"), KeyboardButton("🔑 Gestionar llaves PIX")],
            [KeyboardButton("🔒 Bloquear jugadas"), KeyboardButton("🔓 Desbloquear jugadas")],
            [KeyboardButton("💾 Crear respaldo"), KeyboardButton("♻️ Restaurar respaldo")],
            [KeyboardButton("🛠️ Poner mantenimiento"), KeyboardButton("🟢 Restablecer servicio")],
            [KeyboardButton("🔄 Reiniciar Render")],
            [KeyboardButton("🔄 Resetear lista"), KeyboardButton("🗑️ Borrar lista")],
        ],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="Selecciona una opción de administración"
    )


def get_pix_keys():
    with db() as con:
        return [dict(r) for r in con.execute(
            "SELECT id,label,key_text FROM pix_keys WHERE active=1 ORDER BY id"
        ).fetchall()]


def next_random_pix_key():
    """Entrega todas las llaves en orden aleatorio antes de iniciar otra ronda."""
    with db() as con:
        keys = [dict(r) for r in con.execute(
            "SELECT id,label,key_text FROM pix_keys WHERE active=1 ORDER BY id"
        ).fetchall()]
        if not keys:
            return None
        ids = [int(r["id"]) for r in keys]
        remaining_raw = con.execute(
            "SELECT setting_value FROM bot_settings WHERE setting_key='pix_rotation_remaining'"
        ).fetchone()
        last_raw = con.execute(
            "SELECT setting_value FROM bot_settings WHERE setting_key='pix_rotation_last'"
        ).fetchone()
        try:
            remaining = [int(x) for x in json.loads(remaining_raw[0])] if remaining_raw else []
        except (ValueError, TypeError, json.JSONDecodeError):
            remaining = []
        remaining = [x for x in remaining if x in ids]
        if not remaining:
            remaining = ids[:]
            random.shuffle(remaining)
            last_id = int(last_raw[0]) if last_raw else None
            if len(remaining) > 1 and remaining[0] == last_id:
                remaining[0], remaining[1] = remaining[1], remaining[0]
        selected_id = remaining.pop(0)
        con.execute(
            "INSERT INTO bot_settings(setting_key,setting_value) VALUES('pix_rotation_remaining',?) "
            "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
            (json.dumps(remaining),)
        )
        con.execute(
            "INSERT INTO bot_settings(setting_key,setting_value) VALUES('pix_rotation_last',?) "
            "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value",
            (str(selected_id),)
        )
        return next((r for r in keys if int(r["id"]) == selected_id), None)


def pix_keys_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("➕ Agregar llave PIX", callback_data="pixkeys:add")],
        [InlineKeyboardButton("🗑️ Eliminar llave PIX", callback_data="pixkeys:delete_menu")],
        [InlineKeyboardButton("⬅️ Volver al panel", callback_data="admin:back")]
    ])


def pix_keys_delete_keyboard(keys):
    rows = [
        [InlineKeyboardButton(f"🗑️ {r['label']} · {r['key_text'][:22]}", callback_data=f"pixkeys:delete:{r['id']}")]
        for r in keys
    ]
    rows.append([InlineKeyboardButton("⬅️ Volver a llaves PIX", callback_data="pixkeys:menu")])
    return InlineKeyboardMarkup(rows)


def admin_back_keyboard():
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver al panel", callback_data="admin:back")]])

def admin_list_grid_keyboard(raffles, prefix, icon="🎟️", include_back=True, extra_rows=None):
    """Muestra listas administrativas en cuadrícula de dos columnas."""
    raffles = sorted(raffles, key=lambda r: int(r['id']))
    buttons = [
        InlineKeyboardButton(f"{icon} {r['name']}", callback_data=f"{prefix}:{r['id']}")
        for r in raffles
    ]
    rows = [buttons[i:i+2] for i in range(0, len(buttons), 2)]
    if extra_rows:
        rows.extend(extra_rows)
    if include_back:
        rows.append([InlineKeyboardButton("⬅️ Volver al panel", callback_data="admin:back")])
    return InlineKeyboardMarkup(rows)


def admin_active_list_info(raffle_id):
    raffle = get_raffle(raffle_id)
    if not raffle or raffle['status'] not in ('active', 'blocked'):
        return None
    st = stats(raffle_id)
    return (
        f"🎟️ *{raffle['name']}*\n\n"
        f"🔢 *Número total:* {st['total']}\n"
        f"💵 *Valor por número:* {st['price']:.2f} {CURRENCY}\n"
        f"🏆 *Premio:* {raffle['prize'] or 'Por anunciar'}\n"
        f"💎 *Valor del premio:* {raffle.get('prize_value') or 'Por definir'}\n"
        f"🔴 *Números ocupados:* {st['occupied']}\n"
        f"🟡 *Números pendientes:* {st['pending']}\n"
        f"🟢 *Números libres:* {st['available']}\n"
        f"💰 *Total recaudado:* {st['revenue']:.2f} {CURRENCY}\n"
        f"📊 *Progreso:* {progress_bar(st['occupied'] + st['pending'], st['total'])}\n"
        f"📌 *Estado:* {raffle['status'].upper()}\n"
        f"👥 *Grupo:* {raffle['group_id']}"
    )



def raffle_price_keyboard():
    values = [10, 15, 20, 25, 30, 35]
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"R$ {v}", callback_data=f"createprice:{v}") for v in values[i:i+3]]
        for i in range(0, len(values), 3)
    ])


def raffle_name_keyboard():
    """Opciones de nombres predefinidos para crear una lista con un toque."""
    values = list(range(1, 7))
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"Lista {n}", callback_data=f"createlistname:{n}") for n in values[i:i+3]]
        for i in range(0, len(values), 3)
    ])


def raffle_percent_keyboard():
    values = (65, 70, 75, 80, 85)
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(f"{v}%", callback_data=f"createpercent:{v}") for v in values[i:i+3]]
        for i in range(0, len(values), 3)
    ])


def edit_raffle_keyboard(raffle_id):
    return InlineKeyboardMarkup([[InlineKeyboardButton("✏️ Modificar lista", callback_data=f"editraffle:{raffle_id}")]])


def edit_raffle_field_keyboard(raffle_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("💵 Modificar valor", callback_data=f"editfield:{raffle_id}:price")],
        [InlineKeyboardButton("🏆 Modificar porcentaje", callback_data=f"editfield:{raffle_id}:percent")],
        [InlineKeyboardButton("⬅️ Volver", callback_data="admin:active")]
    ])


def edit_raffle_price_keyboard(raffle_id):
    values = [10, 15, 20, 25, 30, 35]
    rows = [[InlineKeyboardButton(f"R$ {v}", callback_data=f"editprice:{raffle_id}:{v}") for v in values[i:i+3]] for i in range(0, len(values), 3)]
    rows.append([InlineKeyboardButton("⬅️ Volver", callback_data=f"editraffle:{raffle_id}")])
    return InlineKeyboardMarkup(rows)


def edit_raffle_percent_keyboard(raffle_id):
    values = [65, 70, 75, 80, 85]
    rows = [[InlineKeyboardButton(f"{v}%", callback_data=f"editpercent:{raffle_id}:{v}") for v in values[i:i+3]] for i in range(0, len(values), 3)]
    rows.append([InlineKeyboardButton("⬅️ Volver", callback_data=f"editraffle:{raffle_id}")])
    return InlineKeyboardMarkup(rows)


def admin_flow_prompt(step):
    prompts = {
        "name": "Escribe el *nombre único* de la nueva lista. No se permiten nombres repetidos:",
        "price": "Selecciona el *valor de cada número* (R$).",
        "percent": "Selecciona el *porcentaje de la recaudación* que se entregará como premio."
    }
    return prompts[step]


def raffle_locked_until_prize_received(con, raffle_id):
    """Una lista completada queda protegida hasta publicar ganador y confirmar el premio."""
    raffle = con.execute("SELECT status,closed_at FROM raffles WHERE id=?", (raffle_id,)).fetchone()
    if not raffle:
        return False
    if raffle["status"] not in ("sold_out", "finished"):
        return False
    if raffle["status"] == "sold_out":
        # Ignora comprobantes de rondas anteriores después de un reinicio.
        winner = con.execute(
            "SELECT prize_received,channel_message_id FROM winners WHERE raffle_id=? AND announced_at>=? ORDER BY id DESC LIMIT 1",
            (raffle_id, raffle["closed_at"] or "9999")
        ).fetchone()
    else:
        winner = con.execute(
            "SELECT prize_received,channel_message_id FROM winners WHERE raffle_id=? ORDER BY id DESC LIMIT 1",
            (raffle_id,)
        ).fetchone()
    # Exige tanto la publicación del resultado en el canal como el comprobante
    # público de que el ganador recibió el premio.
    return not (winner and winner["prize_received"] == 1 and winner["channel_message_id"])


def active_raffles(group_id):
    """Devuelve listas activas para consulta, sin confundirlas con el permiso de jugar.

    La visibilidad de una lista depende de raffles.status. El interruptor global
    playing_enabled controla las reservas/operaciones y se comprueba por separado
    en los handlers de reserva y selección. Así, un valor global desincronizado
    no hace que el panel anuncie falsamente que no existen listas.

    Si GROUP_CHAT_ID cambió en Render y las listas antiguas conservan otro
    group_id, se usa como compatibilidad el conjunto activo existente, pero solo
    cuando no hay ninguna lista registrada para el group_id configurado.
    """
    with db() as con:
        rows = con.execute(
            "SELECT * FROM raffles WHERE group_id=? AND status IN ('active','blocked') ORDER BY id",
            (group_id,)
        ).fetchall()
        if not rows:
            configured_count = con.execute(
                "SELECT COUNT(*) FROM raffles WHERE group_id=?", (group_id,)
            ).fetchone()[0]
            if int(configured_count or 0) == 0:
                rows = con.execute(
                    "SELECT * FROM raffles WHERE status IN ('active','blocked') ORDER BY id"
                ).fetchall()
                if rows:
                    groups = con.execute(
                        "SELECT group_id,COUNT(*) AS total FROM raffles WHERE status='active' GROUP BY group_id ORDER BY group_id"
                    ).fetchall()
                    log.warning(
                        "No hay listas asociadas al GROUP_CHAT_ID configurado (%s). Se muestran listas activas de grupos guardados en DB: %s",
                        group_id, [(r['group_id'], r['total']) for r in groups]
                    )
    return [dict(r) for r in rows]


def raffle_selector_keyboard(raffles):
    """Cuadrícula compacta: solo muestra los nombres de las listas disponibles."""
    buttons = [
        InlineKeyboardButton(str(r['name']), callback_data=f"userraffleinfo:{r['id']}")
        for r in raffles
    ]
    rows = [buttons[i:i+2] for i in range(0, len(buttons), 2)]
    return InlineKeyboardMarkup(rows)


def user_raffle_info_text(raffle_id):
    raffle = get_raffle(raffle_id)
    if not raffle or raffle["status"] not in ("active", "blocked"):
        return None
    st = stats(raffle_id)
    return (
        f"🎟️ *{raffle['name']}*\n\n"
        f"🔢 *Número total:* {st['total']}\n"
        f"💵 *Valor por número:* {float(raffle['price']):.2f} {CURRENCY}\n"
        f"🏆 *Premio:* {raffle['prize'] or 'Por anunciar'}\n"
        f"💎 *Valor del premio:* {raffle.get('prize_value') or 'Por definir'}\n"
        f"🔴 *Números ocupados:* {st['occupied']}\n"
        f"🟡 *Números pendientes:* {st['pending']}\n"
        f"🟢 *Números libres:* {st['available']}\n"
        f"📊 *Progreso:* {progress_bar(st['occupied'] + st['pending'], st['total'])}\n"
        f"📌 *Estado:* {raffle.get('status', 'active').upper()}"
    )


def user_raffle_info_keyboard(raffle_id):
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🎟️ Jugar", callback_data=f"selectraffle:{raffle_id}")],
        [InlineKeyboardButton("⬅️ Volver a listas", callback_data="userlists:menu")]
    ])


async def lists_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Para ver y jugar las listas, abre el chat privado del bot y pulsa /start.")
        return
    if not is_admin(update.effective_user.id) and not await require_channel(update, context):
        return
    raffles = active_raffles(DEFAULT_GROUP_ID)
    if not raffles:
        await update.effective_message.reply_text("No hay listas activas en este momento.", reply_markup=user_keyboard())
        return
    await update.effective_message.reply_text(
        "🎟️ *LISTAS DISPONIBLES*\nSelecciona una lista para consultar su información:",
        parse_mode="Markdown", reply_markup=raffle_selector_keyboard(raffles)
    )


def build_welcome_message(current_count: int, user_name: str, user_id: int) -> str:
    """Construye el mensaje completo de bienvenida al nuevo miembro del canal."""
    safe_user_name = html.escape(user_name or "Participante")
    clickable_user_name = f'<a href="tg://user?id={int(user_id)}"><b>{safe_user_name}</b></a>'
    return f"""👋 ¡BIENVENIDO/A {clickable_user_name} A BRASCUBA SORTEO! 🇧🇷🇨🇺

🎉 ¡Nos alegra tenerte aquí!

Antes de comenzar, te invitamos a leer esta información. Aquí conocerás cómo funciona nuestro sistema, cómo seleccionar tus números, cuáles son las condiciones de cada lista y cómo se determinan los resultados y se entregan los premios.

━━━━━━━━━━━━━━━━━━

<b>ℹ️ 1. INFORMACIÓN DEL CANAL OFICIAL</b>

Para utilizar BRASCUBA SORTEO, es obligatorio unirse primero a nuestro CANAL OFICIAL DE INFORMACIÓN.

Este canal es el espacio donde podrás seguir toda la actividad de las listas y consultar las publicaciones relacionadas con los sorteos.

📢 Allí se publicará automáticamente:

✅ Cada jugada realizada y aprobada por el administrador.

🔢 Los números confirmados de cada lista.

🏆 Los resultados y números ganadores.

💸 La confirmación de entrega de los premios, junto con el comprobante enviado por el ganador.

🔎 Nuestro objetivo es ofrecer un espacio donde todos puedan mantenerse informados y consultar públicamente el desarrollo de las listas y sus resultados.

📌 Para seleccionar números y gestionar tus participaciones, utiliza los botones del chat privado del bot.

━━━━━━━━━━━━━━━━━━

<b>🎟️ 2. ¿CÓMO FUNCIONAN LAS LISTAS?</b>

Cada lista está compuesta por 100 números, del 00 al 99.

🔢 Puedes seleccionar uno o varios números, escribiéndolos separados por comas.

Ejemplo: "02, 04, 66, 78"

<b>💰 VALOR DE PARTICIPACIÓN</b>

El precio de cada número puede variar dependiendo de la lista que elijas.

Antes de participar, podrás consultar claramente:

- El valor de cada número.

- El porcentaje destinado al premio.

- El importe exacto del premio.

- Los números disponibles.

✅ Cada número solamente puede ser confirmado a nombre de un participante.

💳 Sigue las instrucciones de pago indicadas por el bot y espera la aprobación del administrador para que tu participación quede confirmada.

━━━━━━━━━━━━━━━━━━

<b>⏳ 3. ¿CUÁNDO SE REALIZA EL SORTEO?</b>

El sorteo de cada lista solamente se realiza cuando se cumplen estas dos condiciones:

✔️ Los 100 números están ocupados.

✔️ Todos los pagos correspondientes están confirmados y aprobados.

Mientras estas condiciones no se cumplan, no habrá resultado ganador para esa lista.

<b>🎯 MÉTODO DE SORTEO</b>

El resultado se determina utilizando el resultado nocturno de FLORIDA PICK 3.

🕥 Si la lista se completa antes de las 10:30 pm hora de Brasil, se utiliza el resultado nocturno de ese mismo día.

🌙 Si se completa después de las 10:30 pm hora Brasil, se utiliza el resultado nocturno de la siguiente noche.

━━━━━━━━━━━━━━━━━━

<b>🏆 4. PREMIOS</b>

Cada lista tiene un porcentaje de premio establecido, que puede corresponder entre el 65 % y el 85 % de la recaudación total, según la modalidad.

📊 EJEMPLO:

Si una lista tiene 100 números con un valor de R$ 10 cada uno:

💰 Recaudación total: R$ 1.000.

🏆 El premio dependerá del porcentaje establecido para esa lista.

📌 IMPORTANTE: No necesitas hacer cálculos. Cada lista muestra previamente el porcentaje correspondiente y el importe exacto del premio que ofrece.

💸 El premio se entrega mediante transferencia vía PIX.

━━━━━━━━━━━━━━━━━━

<b>🔎 5. VERIFICACIÓN DE RESULTADOS</b>

La transparencia es fundamental.

En el menú fijo del bot encontrarás un botón para descargar la aplicación y consultar directamente los resultados de FLORIDA PICK 3.

Así podrás comprobar el resultado utilizado para determinar el número ganador.

Además, los resultados de las listas se publicarán en el canal oficial para conocimiento de todos los participantes.

━━━━━━━━━━━━━━━━━━

<b>👑 6. ENTREGA Y CONFIRMACIÓN DEL PREMIO</b>

Cuando se determina el ganador, este recibe una notificación privada del bot.

Una vez realizada la transferencia del premio, el ganador tendrá la opción de pulsar el botón:

✅ ¡YA RECIBÍ EL PREMIO!

A continuación, podrá enviar la captura de la transferencia recibida.

📢 Esta confirmación y su comprobante se publicarán también en el canal oficial, para que los demás participantes puedan consultar la entrega del premio.

🔐 Los comprobantes deberán proteger los datos bancarios y personales que no sea necesario mostrar públicamente.

━━━━━━━━━━━━━━━━━━

<b>👥 7. USUARIOS REGISTRADOS</b>

En esta sección podrás consultar la cantidad total de usuarios registrados en BRASCUBA SORTEO.

📌 El mínimo de referencia es de 100 usuarios registrados para desbloquear las listas y permitir que puedan realizarse las jugadas.

La habilitación o el bloqueo de las jugadas se realiza manualmente por el administrador.

━━━━━━━━━━━━━━━━━━

<b>🤖 8. MENÚ PRINCIPAL DEL BOT</b>

El menú principal está diseñado para facilitar tu experiencia.

Cada botón te lleva directamente a la consulta o función correspondiente, sin necesidad de navegar por submenús.

📲 Explora las opciones disponibles y sigue las instrucciones para gestionar tus participaciones.

━━━━━━━━━━━━━━━━━━

¡GRACIAS POR FORMAR PARTE DE BRASCUBA SORTEO!

Te invitamos a leer las condiciones de cada lista antes de participar y a consultar siempre la información publicada en nuestro canal oficial.

🍀 ¡Mucha suerte a todos!

<b>BRASCUBA SORTEO</b>

Brasil y Cuba, unidos por una misma comunidad. 🇧🇷🤝🇨🇺"""


async def send_welcome_message(bot, chat_id: int, message: str):
    """Envía la bienvenida en partes para respetar el límite de Telegram."""
    paragraphs = message.split("\n\n")
    chunks = []
    current = ""
    for paragraph in paragraphs:
        candidate = paragraph if not current else current + "\n\n" + paragraph
        if len(candidate) > 3800 and current:
            chunks.append(current)
            current = paragraph
        else:
            current = candidate
    if current:
        chunks.append(current)

    for chunk in chunks:
        await bot.send_message(chat_id=chat_id, text=chunk, parse_mode="HTML")


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Para jugar y consultar tus jugadas, abre el chat privado del bot y pulsa /start.")
        return
    user = update.effective_user
    if is_admin(user.id):
        await update_admin_counter(context)
        await update.effective_message.reply_text(
            "⚙️ PANEL DE ADMINISTRACIÓN\nSelecciona una opción. Los botones permanecerán visibles aquí:",
            reply_markup=admin_keyboard()
        )
        return
    if not await require_channel(update, context):
        return

    before_count = eligible_user_count()
    with db() as con:
        existing = con.execute(
            "SELECT user_id,channel_member FROM bot_users WHERE user_id=?", (user.id,)
        ).fetchone()
        was_member = bool(existing and existing["channel_member"])
        con.execute(
            "INSERT INTO bot_users(user_id,first_name,username,joined_at,channel_member) VALUES(?,?,?,?,1) "
            "ON CONFLICT(user_id) DO UPDATE SET first_name=excluded.first_name,username=excluded.username,channel_member=1",
            (user.id, user.full_name or user.first_name or "Participante", user.username or "", iso_now())
        )
    current_count = eligible_user_count()
    await update_user_counters(context, current_count)

    if not existing or not was_member:
        await notify_member_count(context, current_count)

    if not existing:
        welcome = build_welcome_message(
            current_count, user.username or user.full_name or user.first_name or "Participante", user.id
        )
    else:
        welcome = (
            f"¡Hola de nuevo! Actualmente hay {current_count} usuarios registrados en el bot. "
            "Puedes revisar las listas y consultar tus datos. El mínimo de referencia es 100, pero el administrador puede habilitar manualmente las jugadas para pruebas. "
            "Recuerda que no hay resultado ganador hasta que los 100 números de una lista estén ocupados y los pagos confirmados."
        )
    await send_welcome_message(context.bot, update.effective_chat.id, welcome)
    await update.effective_message.reply_text(
        "👇 *PANEL PRINCIPAL*\nCada botón muestra directamente su información:",
        parse_mode="Markdown", reply_markup=user_keyboard()
    )

async def diagnostic_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Diagnóstico visible solo para el administrador del bot."""
    user = update.effective_user
    message = update.effective_message
    if not user or not is_admin(user.id):
        await message.reply_text("⛔ No autorizado.")
        return
    try:
        me = await context.bot.get_me()
        with db() as con:
            by_group = con.execute(
                "SELECT group_id, status, COUNT(*) AS total FROM raffles GROUP BY group_id,status ORDER BY group_id,status"
            ).fetchall()
            configured_total = int(con.execute(
                "SELECT COUNT(*) FROM raffles WHERE group_id=?", (DEFAULT_GROUP_ID,)
            ).fetchone()[0])
            configured_active = int(con.execute(
                "SELECT COUNT(*) FROM raffles WHERE group_id=? AND status='active'", (DEFAULT_GROUP_ID,)
            ).fetchone()[0])
            all_total = int(con.execute("SELECT COUNT(*) FROM raffles").fetchone()[0])
            playing_row = con.execute(
                "SELECT setting_value FROM bot_settings WHERE setting_key='playing_enabled'"
            ).fetchone()
            maintenance_row = con.execute(
                "SELECT setting_value FROM bot_settings WHERE setting_key='maintenance_mode'"
            ).fetchone()
        webhook = await context.bot.get_webhook_info()
        group_lines = "\n".join(
            f"  • Grupo {r['group_id']} · {r['status']}: {r['total']}"
            for r in by_group
        ) or "  • No hay listas registradas"
        await message.reply_text(
            "🔎 DIAGNÓSTICO DEL BOT · V63\n"
            f"Bot: @{me.username or 'sin_usuario'} (ID {me.id})\n"
            f"DB activa: {Path(DB_PATH).expanduser().resolve()}\n"
            f"GROUP_CHAT_ID configurado: {DEFAULT_GROUP_ID}\n"
            f"Listas en grupo configurado: {configured_total} (activas: {configured_active})\n"
            f"Listas totales en la DB: {all_total}\n"
            f"Jugadas habilitadas (playing_enabled): {playing_row[0] if playing_row else 'NO CONFIGURADO'}\n"
            f"Mantenimiento: {maintenance_row[0] if maintenance_row else 'NO CONFIGURADO'}\n"
            f"Distribución de listas por grupo/estado:\n{group_lines}\n"
            f"Webhook configurado: {'sí' if webhook.url else 'no'}"
        )
    except Exception:
        log.exception("Falló /diagnostico")
        await message.reply_text("No se pudo completar el diagnóstico. Revisa los logs del servicio.")


async def telegram_error_handler(update: object, context: ContextTypes.DEFAULT_TYPE):
    """Registra errores de handlers para que no queden fallos silenciosos."""
    log.error("Excepción procesando actualización de Telegram", exc_info=context.error)


async def admin_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ No autorizado.")
        return
    if update.effective_chat.type != "private":
        await update.effective_message.reply_text("Por seguridad, abre el chat privado del bot y escribe /admin.")
        return
    await update_admin_counter(context)
    await update.effective_message.reply_text(
        f"🎟️ Estado general: {'JUGADAS HABILITADAS' if is_playing_enabled() else 'JUGADAS BLOQUEADAS'}"
    )
    await update.effective_message.reply_text(
        "⚙️ PANEL DE ADMINISTRACIÓN\nSelecciona una operación. Los botones permanecerán visibles aquí:",
        reply_markup=admin_keyboard()
    )


async def new_raffle_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Creación rápida: /nueva Nombre|precio_por_numero|porcentaje"""
    if not is_admin(update.effective_user.id):
        return
    raw = " ".join(context.args)
    parts = [x.strip() for x in raw.split("|")]
    if len(parts) != 3:
        await update.effective_message.reply_text(
            "Uso: /nueva Nombre de lista|15|70\n"
            "Precios permitidos: 10, 15, 20, 25, 30 o 35. "
            "Porcentajes permitidos: 65, 70, 75, 80 u 85."
        )
        return
    try:
        name, price_text, percent_text = parts
        price = Decimal(price_text.replace(",", "."))
        percent = Decimal(percent_text.replace("%", "").replace(",", "."))
        if not name or len(name) > 100 or price not in {Decimal(x) for x in (10,15,20,25,30,35)} or percent not in {Decimal(65),Decimal(70),Decimal(75),Decimal(80),Decimal(85)}:
            raise ValueError()
        amount = (price * Decimal("100") * percent / Decimal("100")).quantize(Decimal("0.01"))
        amount_fmt = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
        prize_value = f"R$ {amount_fmt} ({percent}% del total)"
        initial_status = "active" if eligible_user_count() >= 100 else "blocked"
        group = DEFAULT_GROUP_ID
        if group == 0:
            await update.effective_message.reply_text("El ID del grupo configurado (GROUP_CHAT_ID) es 0. Configúralo en el entorno del bot.")
            return
        with db() as con:
            if con.execute("SELECT 1 FROM raffles WHERE lower(trim(name))=lower(trim(?))", (name,)).fetchone():
                await update.effective_message.reply_text("⛔ Ya existe una lista con ese nombre. Escribe un nombre diferente.")
                return
            cur = con.execute(
                """INSERT INTO raffles(name,group_id,total_numbers,price,prize,prize_value,status,created_at)
                   VALUES(?,?,100,?,'Premio entregado mediante transferencia PIX',?,?,?)""",
                (name, group, float(price), prize_value, initial_status, iso_now())
            )
            rid = cur.lastrowid
            con.executemany(
                "INSERT INTO numbers(raffle_id,number,status,updated_at) VALUES(?,?,?,?)",
                [(rid, n, "available", iso_now()) for n in range(0, 100)]
            )
    except (ValueError, InvalidOperation, sqlite3.IntegrityError):
        await update.effective_message.reply_text("Datos inválidos o nombre repetido. Comprueba las opciones y vuelve a intentarlo.")
        return
    audit("new_raffle", f"Rifa #{rid}: {name}", update.effective_user.id)
    await update.effective_message.reply_text(
        f"✅ Lista creada: {name} (100 números).\n"
        f"Precio por número: R$ {float(price):.2f}\nPorcentaje del premio: {percent}%\nPremio calculado: {prize_value}"
    )


def raffle_prize_amount(raffle):
    """Calcula el premio en R$ según precio, cantidad de números y porcentaje de esta lista."""
    if not raffle:
        return Decimal("0.00")
    raw_value = str(raffle.get("prize_value") or "") if hasattr(raffle, "get") else str(raffle["prize_value"] or "")
    match = re.search(r"(\d+(?:[.,]\d+)?)\s*%", raw_value)
    if match:
        percent = Decimal(match.group(1).replace(",", "."))
        price = Decimal(str(raffle["price"] or 0))
        total_numbers = Decimal(str(raffle["total_numbers"] or 100))
        return (price * total_numbers * percent / Decimal("100")).quantize(Decimal("0.01"))
    # Compatibilidad con listas antiguas cuyo campo solo contiene el monto.
    amount_match = re.search(r"(?:R\$\s*)?(\d[\d.]*,\d{2})", raw_value)
    if amount_match:
        return Decimal(amount_match.group(1).replace(".", "").replace(",", ".")).quantize(Decimal("0.01"))
    return Decimal("0.00")


def format_brl(value):
    amount = Decimal(str(value)).quantize(Decimal("0.01"))
    return f"R$ {amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


def verify_winner_ownership(con, winner):
    """Revalida que el ganador conserva el número y que existe una compra aprobada."""
    number_row = con.execute(
        "SELECT user_id,status FROM numbers WHERE raffle_id=? AND number=?",
        (winner["raffle_id"], winner["number"])
    ).fetchone()
    if not number_row or number_row["status"] != "occupied" or number_row["user_id"] != winner["user_id"]:
        return False
    purchases = con.execute(
        "SELECT numbers_json FROM purchases WHERE raffle_id=? AND user_id=? AND status='approved'",
        (winner["raffle_id"], winner["user_id"])
    ).fetchall()
    for purchase in purchases:
        try:
            if int(winner["number"]) in [int(n) for n in json.loads(purchase["numbers_json"])]:
                return True
        except (TypeError, ValueError, json.JSONDecodeError):
            continue
    return False


async def publish_winner(update, context, raffle_id, number):
    raffle = get_raffle(raffle_id)
    if not raffle or not 0 <= number < raffle["total_numbers"]:
        await update.effective_message.reply_text("Lista o número inválido.")
        return
    prize_amount = raffle_prize_amount(raffle)
    prize_amount_text = format_brl(prize_amount)
    with db() as con:
        row = con.execute(
            "SELECT * FROM numbers WHERE raffle_id=? AND number=? AND status='occupied'",
            (raffle_id, number)
        ).fetchone()
        if not row:
            await update.effective_message.reply_text("Ese número no está ocupado con un pago aprobado.")
            return
        if raffle["status"] not in ("active", "sold_out"):
            await update.effective_message.reply_text("Esta lista no está disponible para declarar ganador.")
            return
        cur = con.execute(
            "INSERT INTO winners(raffle_id,number,user_id,name,announced_at) VALUES(?,?,?,?,?)",
            (raffle_id, number, row["user_id"], row["name"], iso_now())
        )
        winner_id = cur.lastrowid
        con.execute("UPDATE raffles SET status='finished',closed_at=? WHERE id=?", (iso_now(), raffle_id))
        # Destinatarios: usuarios registrados en el bot y cualquier participante
        # asociado a esta lista (jugadas, compras o solicitudes), sin duplicados.
        # Esto evita dejar fuera a usuarios que participaron pero cuyo registro
        # no aparece actualmente en bot_users.
        recipient_rows = con.execute(
            """SELECT user_id FROM bot_users
               UNION SELECT user_id FROM numbers WHERE raffle_id=? AND user_id IS NOT NULL
               UNION SELECT user_id FROM purchases WHERE raffle_id=?
               UNION SELECT user_id FROM requests WHERE raffle_id=?
               ORDER BY user_id""",
            (raffle_id, raffle_id, raffle_id)
        ).fetchall()
        recipient_ids = [int(r[0]) for r in recipient_rows if r[0] is not None]

    # El nombre del ganador enlaza a su perfil de Telegram en todos los mensajes.
    winner_mention = (
        f'<a href="tg://user?id={int(row["user_id"])}">'
        f'<b>{html.escape(str(row["name"] or "Participante"))}</b></a>'
    )

    # Mensaje exclusivo para el ganador: felicitación y botón para reclamar el premio.
    winner_msg = (
        f"🎉 ¡FELICIDADES, {winner_mention}! 🎉\n\n"
        f"🏆 Has sido el ganador del sorteo de la <b>{html.escape(str(raffle['name']))}</b>.\n"
        f"🎯 Número ganador: <b>{number:02d}</b>.\n"
        f"💰 <b>Monto del premio: {html.escape(prize_amount_text)}</b>\n\n"
        "Para recibir tu premio, solicita la entrega al administrador pulsando el botón de abajo."
    )
    keyboard = InlineKeyboardMarkup([[InlineKeyboardButton(
        "🎁 Solicitar Premio al Administrador", callback_data=f"prizerequest:{winner_id}"
    )]])
    winner_private_sent = False
    try:
        sent = await context.bot.send_message(
            chat_id=row["user_id"], text=winner_msg,
            parse_mode="HTML", reply_markup=keyboard
        )
        with db() as con:
            con.execute(
                "UPDATE winners SET group_message_id=?,prize_status='announced' WHERE id=?",
                (sent.message_id, winner_id)
            )
        winner_private_sent = True
    except Exception:
        log.exception("No se pudo enviar la felicitación privada al ganador")

    # Aviso informativo exclusivo para quienes NO ganaron.
    # El ganador ya recibió su felicitación privada y no debe recibir este aviso.
    public_result_msg = (
        f"🏆 <b>RESULTADO DE LA RIFA</b>\n\n"
        f"🎟️ Lista: <b>{html.escape(str(raffle['name']))}</b>\n"
        f"🎯 Número ganador: <b>{number:02d}</b>\n"
        f"👤 Usuario ganador: {winner_mention}\n"
        f"💰 <b>Total del premio: {html.escape(prize_amount_text)}</b>\n\n"
        "<b>«¡EL PRÓXIMO GANADOR PUEDE SER USTED!»</b>"
    )
    broadcast_sent = 0
    broadcast_failed = 0
    winner_user_id = int(row["user_id"])
    broadcast_targets = [user_id for user_id in recipient_ids if user_id != winner_user_id]
    for user_id in broadcast_targets:
        delivered = False
        # Telegram puede imponer límites temporales (RetryAfter). Reintenta
        # el mismo destinatario en vez de saltarlo y continuar con el siguiente.
        for attempt in range(3):
            try:
                await context.bot.send_message(
                    chat_id=user_id, text=public_result_msg, parse_mode="HTML"
                )
                broadcast_sent += 1
                delivered = True
                break
            except Exception as exc:
                retry_after = getattr(exc, "retry_after", None)
                if retry_after is not None and attempt < 2:
                    try:
                        wait_seconds = float(retry_after.total_seconds())
                    except AttributeError:
                        wait_seconds = float(retry_after)
                    await asyncio.sleep(max(1.0, wait_seconds) + 0.5)
                    continue
                log.warning(
                    "No se pudo enviar el resultado de la lista %s al usuario %s (intento %s): %s",
                    raffle_id, user_id, attempt + 1, exc, exc_info=True
                )
                break
        if not delivered:
            broadcast_failed += 1
        # Ritmo conservador para evitar que Telegram limite el envío masivo.
        await asyncio.sleep(0.1)
    log.info(
        "Resultado de la lista %s: %s enviados, %s fallidos, %s destinatarios (ganador excluido)",
        raffle_id, broadcast_sent, broadcast_failed, len(broadcast_targets)
    )

    if CHANNEL_CHAT_ID:
        try:
            channel_msg = await context.bot.send_message(
                chat_id=CHANNEL_CHAT_ID, text=(
                    f"🏆 <b>RESULTADO DE LA RIFA</b>\n\n"
                    f"🎟️ Lista: <b>{html.escape(raffle['name'])}</b>\n"
                    f"🎯 Número ganador: <b>{number:02d}</b>\n"
                    f"👤 Usuario ganador: <a href=\"tg://user?id={row['user_id']}\">{html.escape(row['name'])}</a>\n"
                    f"💰 <b>Monto del premio: {prize_amount_text}</b>\n\n"
                    "El ganador recibirá las instrucciones para solicitar su premio por mensaje privado."
                ), parse_mode="HTML"
            )
            with db() as con:
                con.execute("UPDATE winners SET channel_message_id=? WHERE id=?", (channel_msg.message_id, winner_id))
        except Exception:
            log.exception("No se pudo publicar ganador en el canal configurado")

    audit("winner", f"Rifa #{raffle_id}, número {number}, usuario {row['user_id']}", update.effective_user.id)
    total_others = max(0, len(recipient_ids) - (1 if int(row["user_id"]) in recipient_ids else 0))
    winner_status = "Se envió la felicitación al ganador" if winner_private_sent else "No se pudo enviar el privado al ganador"
    await update.effective_message.reply_text(
        f"✅ Resultado publicado en el canal.\n{winner_status}.\n"
        f"📨 Avisos privados enviados a {broadcast_sent} de {total_others} usuarios; "
        f"fallidos: {broadcast_failed}."
    )


async def winner_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ No autorizado.")
        return
    if len(context.args) != 2:
        await update.effective_message.reply_text("Uso: /ganador ID_RIFA NUMERO")
        return
    try:
        raffle_id, number = int(context.args[0]), int(context.args[1])
    except ValueError:
        await update.effective_message.reply_text("El ID y el número deben ser enteros.")
        return
    await publish_winner(update, context, raffle_id, number)


async def process_admin_flow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Procesa respuestas de los formularios conversacionales del panel privado."""
    msg = update.effective_message
    flow = context.user_data.get("admin_flow")
    if not flow or update.effective_chat.type != "private" or not is_admin(update.effective_user.id):
        return False
    value = (msg.text or "").strip()
    step = flow.get("step")
    try:
        if step == "name":
            if not value or len(value) > 100:
                await msg.reply_text("Escribe un nombre válido (máximo 100 caracteres).")
                return True
            with db() as con:
                duplicate = con.execute("SELECT 1 FROM raffles WHERE lower(trim(name))=lower(trim(?))", (value,)).fetchone()
            if duplicate:
                await msg.reply_text("⛔ Ese nombre ya está utilizado. Escribe otro nombre para la lista:")
                return True
            flow["name"] = value
            flow["total"] = 100
            flow["group"] = DEFAULT_GROUP_ID
            flow["step"] = "price"
            await msg.reply_text(admin_flow_prompt("price"), parse_mode="Markdown", reply_markup=raffle_price_keyboard())
            return True
        elif step in {"price", "percent"}:
            await msg.reply_text("Por favor, selecciona una de las opciones que aparecen en los botones.",
                                 reply_markup=raffle_price_keyboard() if step == "price" else raffle_percent_keyboard())
            return True
        elif step == "winner_raffle":
            raffle_id = int(value)
            raffle = get_raffle(raffle_id)
            if not raffle:
                await msg.reply_text("No existe esa lista. Envía un ID válido.")
                return True
            flow["raffle_id"] = raffle_id
            flow["step"] = "winner_number"
            await msg.reply_text(f"Lista seleccionada: {raffle['name']}.\nAhora escribe el *número ganador*:", parse_mode="Markdown")
            return True
        elif step == "winner_number":
            number = int(value)
            raffle_id = flow["raffle_id"]
            context.user_data.pop("admin_flow", None)
            await publish_winner(update, context, raffle_id, number)
            return True
        else:
            context.user_data.pop("admin_flow", None)
            await msg.reply_text("Formulario cancelado. Abre /admin para comenzar de nuevo.")
            return True
    except (ValueError, InvalidOperation):
        await msg.reply_text("Ese dato no es válido. Inténtalo de nuevo.")
        return True
    await msg.reply_text(admin_flow_prompt(flow["step"]), parse_mode="Markdown", reply_markup=admin_keyboard())
    return True


async def admin_menu_action(update: Update, context: ContextTypes.DEFAULT_TYPE, action: str):
    """Ejecuta las opciones del teclado fijo sin exigir comandos ni botones inline."""
    msg = update.effective_message
    if not is_admin(update.effective_user.id) or update.effective_chat.type != "private":
        await msg.reply_text("⛔ No autorizado.")
        return

    if action != "create":
        context.user_data.pop("admin_flow", None)
    if action in {"block", "unblock"}:
        target_status = "active" if action == "block" else "blocked"
        verb = "bloquear" if action == "block" else "desbloquear"
        # Las listas bloqueadas siguen siendo listas activas y deben aparecer
        # tanto en el panel de consulta como en los selectores de bloqueo.
        with db() as con:
            rows = [dict(r) for r in con.execute(
                "SELECT id,name,status FROM raffles WHERE status IN ('active','blocked') ORDER BY id"
            ).fetchall()]
        if not rows:
            await msg.reply_text(
                "No hay listas disponibles para " + verb + ".",
                reply_markup=admin_keyboard()
            )
            return
        prefix = "raffleblock" if action == "block" else "raffleunblock"
        icon = "🔒" if action == "block" else "🔓"
        keyboard = admin_list_grid_keyboard(
            rows, prefix, icon,
            extra_rows=[[InlineKeyboardButton(f"{icon} Todas las listas", callback_data=f"{prefix}:all")]]
        )
        await msg.reply_text(
            f"Selecciona la lista que deseas {verb}. También puedes elegir «Todas las listas».",
            reply_markup=keyboard
        )
        return
    if action in {"block_user", "unblock_user"}:
        context.user_data["awaiting_user_play_control"] = "block" if action == "block_user" else "unblock"
        verb = "bloquear" if action == "block_user" else "desbloquear"
        await msg.reply_text(
            f"Escribe el ID numérico o @usuario registrado al que deseas {verb}.\n"
            "Puedes obtener el ID desde el aviso de registro o desde el historial de usuarios.",
            reply_markup=admin_keyboard()
        )
        return
    if action == "pixkeys":
        context.user_data.pop("awaiting_pix_key_input", None)
        keys = get_pix_keys()
        summary = "\n".join(
            f"{i}. {r['label']}: {r['key_text']}" for i, r in enumerate(keys, 1)
        ) or "Todavía no has registrado llaves PIX."
        await msg.reply_text(
            "🔑 GESTIÓN DE LLAVES PIX\n\n"
            f"Llaves activas: {len(keys)}\n{summary}\n\n"
            "Usa «Agregar llave PIX» para registrar una llave o «Eliminar llave PIX» "
            "para retirar una que ya no quieras utilizar. El bot distribuirá las llaves "
            "aleatoriamente sin repetir ninguna hasta completar la ronda.",
            reply_markup=pix_keys_keyboard()
        )
        return
    if action == "users":
        await msg.reply_text("📊 BARRA INFORMATIVA\n" + participant_progress_label() + "\n\n👥 ESTADO DE PARTICIPANTES\n" + play_status_text(), reply_markup=admin_keyboard())
        return
    if action == "create":
        context.user_data["admin_flow"] = {"kind": "create", "step": "name"}
        await msg.reply_text(admin_flow_prompt("name"), parse_mode="Markdown", reply_markup=raffle_name_keyboard())
    elif action == "active":
        rows = active_raffles(DEFAULT_GROUP_ID)
        if not rows:
            await msg.reply_text("No hay listas activas registradas.", reply_markup=admin_keyboard())
        else:
            await msg.reply_text(
                f"📋 *LISTAS ACTIVAS · {len(rows)} LISTA(S)*\nSelecciona una lista para consultar sus datos:",
                parse_mode="Markdown",
                reply_markup=admin_list_grid_keyboard(rows, "adminactive", "📋")
            )
    elif action == "stats":
        with db() as con:
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM raffles ORDER BY id ASC"
            ).fetchall()]
        if not rows:
            await msg.reply_text("No hay listas registradas.", reply_markup=admin_keyboard())
        else:
            keyboard = admin_list_grid_keyboard(rows, "adminstats", "📊", include_back=False, extra_rows=[[InlineKeyboardButton("⬅️ Volver atrás", callback_data="admin:stats"), InlineKeyboardButton("🏠 Volver al panel", callback_data="admin:back")]])
            await msg.reply_text("Selecciona cualquier lista para consultar sus estadísticas, estén abiertas o cerradas:", reply_markup=keyboard)
    elif action == "winner":
        with db() as con:
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM raffles WHERE status IN ('active','sold_out') ORDER BY id"
            ).fetchall()]
        if not rows:
            await msg.reply_text("No hay listas disponibles para declarar ganador.", reply_markup=admin_keyboard())
        else:
            keyboard = admin_list_grid_keyboard(rows, "winnerchoose", "🏆")
            await msg.reply_text("¿En cuál lista vas a indicar el ganador?", reply_markup=keyboard)
    elif action == "reset":
        with db() as con:
            rows = con.execute("SELECT id,name,status FROM raffles ORDER BY id ASC LIMIT 50").fetchall()
        if not rows:
            await msg.reply_text("No hay listas registradas.", reply_markup=admin_keyboard())
        else:
            keyboard = admin_list_grid_keyboard(rows, "resetchoose", "🔄")
            await msg.reply_text(
                "Selecciona la lista que deseas reiniciar. El historial de compras se conserva.",
                reply_markup=keyboard
            )
    elif action == "delete":
        with db() as con:
            rows = con.execute("SELECT id,name,status FROM raffles ORDER BY id ASC LIMIT 50").fetchall()
        if not rows:
            await msg.reply_text("No hay listas registradas.", reply_markup=admin_keyboard())
        else:
            keyboard = admin_list_grid_keyboard(rows, "deletechoose", "🗑️")
            await msg.reply_text("Selecciona la lista que deseas borrar. Las listas completadas están protegidas hasta confirmar la entrega del premio.", reply_markup=keyboard)
    elif action == "backup":
        await send_backup(update, context)
    elif action == "restore":
        context.user_data["awaiting_restore"] = True
        await msg.reply_text(
            "Envía el archivo de respaldo SQLite (.sqlite3 o .db). Se validará y se preparará para aplicarlo cuando reinicies Render desde el propio bot.",
            reply_markup=admin_keyboard()
        )
    elif action == "activity":
        await msg.reply_text("👀 El seguimiento de actividad funciona automáticamente. No necesitas abrir ninguna opción.", reply_markup=admin_keyboard())
    elif action == "maintenance":
        report = build_activity_report()
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⚠️ Confirmar mantenimiento y respaldo", callback_data="maintenance:confirm"), InlineKeyboardButton("Cancelar", callback_data="maintenance:cancel")]])
        await msg.reply_text("<b>ANTES DE ENTRAR EN MANTENIMIENTO</b>\n\n" + report + "\n\nAl confirmar se bloquearán las escrituras, se avisará a los participantes, canal y grupo, y se generará el respaldo SQLite completo.", parse_mode="HTML", reply_markup=keyboard)
    elif action == "service":
        context.user_data["awaiting_restore"] = True
        await msg.reply_text("🟢 Para restablecer el servicio, envía el archivo SQLite (.sqlite3 o .db). Lo validaré, crearé una copia de protección y pediré confirmación antes de prepararlo para el reinicio de Render.", reply_markup=admin_keyboard())
    elif action == "restart_render":
        await msg.reply_text(
            "⚠️ <b>REINICIAR SERVICIO DE RENDER</b>\n\n"
            "El bot dejará de responder brevemente mientras Render reinicia el servicio. "
            "Si hay una restauración preparada, se aplicará automáticamente durante el arranque.\n\n"
            "¿Quieres continuar?",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🔄 Sí, reiniciar Render", callback_data="render:restart:confirm"),
                InlineKeyboardButton("Cancelar", callback_data="render:restart:cancel")
            ]])
        )
    elif action == "history":
        with db() as con:
            rows = con.execute("SELECT id,name,status FROM raffles ORDER BY id ASC").fetchall()
        if not rows:
            await msg.reply_text("Todavía no hay listas registradas.", reply_markup=admin_keyboard())
        else:
            keyboard = admin_list_grid_keyboard(rows, "adminhistory", "📚", include_back=False, extra_rows=[[InlineKeyboardButton("⬅️ Volver atrás", callback_data="admin:history"), InlineKeyboardButton("🏠 Volver al panel", callback_data="admin:back")]])
            await msg.reply_text("Selecciona la lista cuyo historial de jugadas deseas revisar:", reply_markup=keyboard)



async def _admin_typing_loop(bot, user_id, max_seconds=300):
    """Muestra el indicador nativo de Telegram mientras el admin redacta soporte."""
    task = asyncio.current_task()
    deadline = asyncio.get_running_loop().time() + max_seconds
    try:
        while asyncio.get_running_loop().time() < deadline:
            await bot.send_chat_action(chat_id=int(user_id), action="typing")
            await asyncio.sleep(4)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("No se pudo mostrar typing al participante %s: %s", user_id, exc)
    finally:
        if ADMIN_TYPING_TASKS.get(int(user_id)) is task:
            ADMIN_TYPING_TASKS.pop(int(user_id), None)


def start_admin_typing(bot, user_id):
    """Inicia/reinicia el indicador de escritura para un participante."""
    user_id = int(user_id)
    old_task = ADMIN_TYPING_TASKS.get(user_id)
    if old_task and not old_task.done():
        old_task.cancel()
    ADMIN_TYPING_TASKS[user_id] = asyncio.create_task(_admin_typing_loop(bot, user_id))


def stop_admin_typing(user_id):
    """Detiene el indicador de escritura al enviar o abandonar la respuesta."""
    task = ADMIN_TYPING_TASKS.pop(int(user_id), None)
    if task and not task.done():
        task.cancel()


async def track_user_activity_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Registra TODA interacción privada del participante antes de ejecutar handlers.

    Se ejecuta en un grupo de handlers independiente, así la actividad no depende
    de qué pantalla o botón esté usando el administrador. Cada evento del usuario
    renueva la sesión activa durante cinco minutos.
    """
    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    if not user or is_admin(user.id) or not chat or chat.type != "private":
        return

    msg = getattr(update, "effective_message", None)
    query = getattr(update, "callback_query", None)
    if query:
        label, duration = _activity_duration_for_callback(query.data or "", context.user_data)
        action = f"botón {str(query.data or '')[:80]}"
    else:
        incoming_text = (getattr(msg, "text", "") or "").strip().casefold() if msg else ""
        if incoming_text in {"🆘 ayuda / soporte", "ayuda / soporte"}:
            label = "🆘 Está entrando a soporte"
            duration = ACTIVITY_SUPPORT_SECONDS
        elif context.user_data.get("awaiting_support"):
            label = "🆘 Está enviando un mensaje por soporte"
            duration = ACTIVITY_SUPPORT_SECONDS
        else:
            label, duration = _activity_for_message(update)
        if msg and getattr(msg, "photo", None):
            action = "envió una imagen"
        elif msg and getattr(msg, "document", None):
            action = "envió un documento"
        else:
            action = "mensaje o comando recibido"

    # Cada interacción renueva el tiempo de actividad. Al no existir una señal
    # de "salida del chat" en Telegram, la inactividad se detecta por expiración.
    # Navegación normal: 45 s; selección/operaciones: 90 s; soporte: 120 s.
    await record_user_activity(update, action, label, duration)
    await refresh_admin_activity_message(context.bot)


async def message_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    if not msg or not msg.text or msg.text.startswith("/"):
        return
    text = msg.text.strip()
    normalized_menu_text = text.casefold().strip()
    direct_actions = {
        "🎟️ mis jugadas": "plays", "mis jugadas": "plays",
        "🏆 mis premios": "prizes", "mis premios": "prizes",
        "📚 resultados y ganadores": "history", "resultados y ganadores": "history",
    }
    menu_action = direct_actions.get(normalized_menu_text)
    if not menu_action:
        if normalized_menu_text.endswith("mis jugadas"):
            menu_action = "plays"
        elif normalized_menu_text.endswith("mis premios"):
            menu_action = "prizes"
        elif normalized_menu_text.endswith("resultados y ganadores"):
            menu_action = "history"

    if MAINTENANCE_ACTIVE and not is_admin(update.effective_user.id) and not menu_action:
        await msg.reply_text("🛠️ BRASCUBA SORTEO está temporalmente en mantenimiento. Puedes consultar tus jugadas, premios y resultados; las nuevas operaciones estarán disponibles cuando se restablezca el servicio.")
        return

    # Si el administrador abandona el registro PIX y pulsa otra opción del panel,
    # cancelar primero el modo de captura para que el texto no se interprete como llave.
    if is_admin(update.effective_user.id) and context.user_data.get("awaiting_pix_key_input"):
        if text in ADMIN_MENU_ACTIONS or text.startswith("👥 Usuarios Registrados ("):
            context.user_data.pop("awaiting_pix_key_input", None)

    # Registro de llaves PIX desde el panel de administración.
    if is_admin(update.effective_user.id) and context.user_data.get("awaiting_pix_key_input"):
        separator = "/" if "/" in text else ("|" if "|" in text else None)
        if not separator:
            await msg.reply_text("Formato incorrecto. Envía: Nombre de la llave/Valor de la llave PIX")
            return
        label, key_text = [part.strip() for part in text.split(separator, 1)]
        if not label or not key_text or len(label) > 50 or len(key_text) > 200:
            await msg.reply_text("Nombre o llave inválidos. Máximo 50 caracteres para el nombre y 200 para la llave.")
            return
        try:
            with db() as con:
                con.execute(
                    "INSERT INTO pix_keys(label,key_text,active,created_at) VALUES(?,?,1,?)",
                    (label, key_text, iso_now())
                )
            context.user_data.pop("awaiting_pix_key_input", None)
            audit("pix_key_added", f"Llave PIX agregada: {label}", update.effective_user.id)
            await msg.reply_text(f"✅ Llave PIX «{label}» registrada correctamente.", reply_markup=pix_keys_keyboard())
        except sqlite3.IntegrityError:
            await msg.reply_text("⚠️ Esa llave PIX ya está registrada. Envía otra diferente o vuelve al panel.", reply_markup=pix_keys_keyboard())
        return

    # Llave PIX del ganador: solo se acepta del usuario propietario de la solicitud vigente.
    if update.effective_chat.type == "private" and not is_admin(update.effective_user.id):
        with db() as con:
            winner = con.execute(
                "SELECT * FROM winners WHERE user_id=? AND prize_status='pix_input_pending' AND prize_received=0 ORDER BY id DESC LIMIT 1",
                (update.effective_user.id,)
            ).fetchone()
        pix_winner_id = winner["id"] if winner else None
    else:
        winner = None
        pix_winner_id = None
    if pix_winner_id and not menu_action:
        pix_key = text.strip()
        if len(pix_key) < 3 or len(pix_key) > 200:
            await msg.reply_text("La llave PIX no parece válida. Envíala nuevamente (máximo 200 caracteres).")
            return
        raffle = get_raffle(winner["raffle_id"])
        prize_amount_text = format_brl(raffle_prize_amount(raffle))
        try:
            with db() as con:
                con.execute("UPDATE winners SET pix_key=?,prize_status='pix_received' WHERE id=? AND user_id=? AND prize_status='pix_input_pending'",
                            (pix_key, winner["id"], update.effective_user.id))
            copy_row = []
            try:
                from telegram import CopyTextButton
                copy_row.append([InlineKeyboardButton(text="📋 Copiar llave PIX", copy_text=CopyTextButton(text=pix_key))])
            except (ImportError, TypeError):
                pass
            copy_row.append([InlineKeyboardButton("💸 Enviar premio y adjuntar captura", callback_data=f"prizepaid:{winner['id']}")])
            await context.bot.send_message(
                chat_id=ADMIN_ID,
                text=("🔑 <b>LLAVE PIX RECIBIDA · PREMIO</b>\n\n"
                      f"Lista: <b>{html.escape(raffle['name'] if raffle else str(winner['raffle_id']))}</b>\n"
                      f"Ganador: <b>{html.escape(winner['name'])}</b>\n"
                      f"ID Telegram: <code>{winner['user_id']}</code>\n"
                      f"Número ganador: <b>{int(winner['number']):02d}</b>\n"
                      f"Monto del premio: <b>{prize_amount_text}</b>\n\n"
                      f"Llave PIX: <code>{html.escape(pix_key)}</code>\n\n"
                      "Usa el botón para copiar la llave. Cuando completes la transferencia, pulsa «Enviar premio y adjuntar captura»."),
                parse_mode="HTML", reply_markup=InlineKeyboardMarkup(copy_row)
            )
            await msg.reply_text("✅ Tu llave PIX fue enviada al administrador. Te avisaremos cuando se realice la transferencia.")
            audit("winner_pix_received", f"Ganador #{winner['id']} recibió llave PIX", update.effective_user.id)
        except Exception:
            log.exception("No se pudo procesar o enviar la llave PIX del ganador")
            await msg.reply_text("No pude enviar la llave PIX al administrador. Inténtalo nuevamente.")
        return

    # Las participaciones se gestionan exclusivamente en el chat privado del bot.
    if update.effective_chat.type != "private":
        if not is_admin(update.effective_user.id):
            await msg.reply_text("🔒 Para jugar, abre el chat privado del bot y pulsa /start. Las jugadas no se realizan en el grupo.")
        return

    # Bloqueo/desbloqueo individual de participantes registrados, exclusivo del administrador.
    play_control = context.user_data.get("awaiting_user_play_control")
    if is_admin(update.effective_user.id) and play_control:
        target_text = text.strip()
        with db() as con:
            if target_text.startswith("@"):
                target = con.execute("SELECT user_id,first_name,username FROM bot_users WHERE lower(username)=lower(?)", (target_text[1:],)).fetchone()
            else:
                try:
                    target_id = int(target_text)
                except ValueError:
                    target_id = 0
                target = con.execute("SELECT user_id,first_name,username FROM bot_users WHERE user_id=?", (target_id,)).fetchone()
            if not target:
                await msg.reply_text("❌ No encontré ese usuario registrado. Comprueba el ID o @usuario e inténtalo de nuevo.", reply_markup=admin_keyboard())
                return
            blocked = 1 if play_control == "block" else 0
            con.execute("UPDATE bot_users SET playing_blocked=? WHERE user_id=?", (blocked, target["user_id"]))
        context.user_data.pop("awaiting_user_play_control", None)
        action_name = "playing_user_blocked" if blocked else "playing_user_unblocked"
        audit(action_name, f"Usuario {target['user_id']} (@{target['username'] or 'sin_username'})", update.effective_user.id)
        status_text = "🔒 Tus jugadas han sido bloqueadas por el administrador. Puedes seguir consultando las listas y tu historial." if blocked else "🔓 El administrador ha desbloqueado tus jugadas. Ya puedes participar si las jugadas generales están habilitadas."
        try:
            await context.bot.send_message(int(target["user_id"]), status_text, reply_markup=user_keyboard())
        except Exception:
            log.info("No se pudo notificar al usuario %s", target["user_id"], exc_info=True)
        await msg.reply_text(
            f"{'🔒 Bloqueado' if blocked else '🔓 Desbloqueado'}: {target['first_name']} · ID {target['user_id']}.",
            reply_markup=admin_keyboard()
        )
        return

    # Captura del importe declarado antes de recibir la foto obligatoria.
    if update.effective_user and not is_admin(update.effective_user.id) and text:
        with db() as con:
            amount_req = con.execute("SELECT * FROM requests WHERE user_id=? AND status='awaiting_payment_amount' ORDER BY created_at DESC LIMIT 1", (update.effective_user.id,)).fetchone()
        if amount_req and not menu_action:
            normalized = text.strip().upper().replace("R$", "").replace("BRL", "").replace("$", "").replace(" ", "")
            if "," in normalized:
                normalized = normalized.replace(".", "").replace(",", ".")
            try:
                declared_decimal = Decimal(normalized).quantize(Decimal("0.01"))
                if declared_decimal <= 0:
                    raise InvalidOperation
            except (InvalidOperation, ValueError):
                await msg.reply_text("❌ Monto inválido. Escribe el monto exacto, por ejemplo: 40,00.")
                return
            expected = Decimal(str(amount_req["total_amount"] or 0)).quantize(Decimal("0.01"))
            if declared_decimal != expected:
                expected_fmt = f"{expected:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
                await msg.reply_text(
                    f"❌ Monto incorrecto. Según los números que seleccionaste, debes transferir *{CURRENCY} {expected_fmt}*. "
                    f"Ingresaste *{CURRENCY} {declared_decimal:.2f}*.\n\nVuelve a escribir el monto correcto para continuar.",
                    parse_mode="Markdown"
                )
                return
            declared = float(declared_decimal)
            with db() as con:
                con.execute("UPDATE requests SET reported_amount=?,status='awaiting_payment_receipt' WHERE id=? AND status='awaiting_payment_amount'", (declared, amount_req["id"]))
            await msg.reply_text(f"✅ Monto correcto registrado: {declared:.2f} {CURRENCY}.\n\n📸 Ahora adjunta obligatoriamente la captura de la transferencia en este chat privado.")
            return

    # Respuesta directa a una consulta de soporte; el botón identifica al remitente exacto.
    support_target = context.user_data.get("awaiting_support_reply")
    if is_admin(update.effective_user.id) and support_target:
        target_id = int(support_target)
        stop_admin_typing(target_id)
        try:
            await context.bot.send_message(
                chat_id=target_id,
                text="💬 RESPUESTA DE SOPORTE\n\n" + text,
            )
            context.user_data.pop("awaiting_support_reply", None)
            await msg.reply_text(f"✅ Respuesta enviada al participante {target_id}.", reply_markup=admin_keyboard())
        except Exception:
            log.exception("No se pudo enviar la respuesta de soporte al usuario %s", target_id)
            await msg.reply_text("❌ No pude enviar la respuesta. Comprueba que el usuario haya iniciado el bot.")
        return

    if not is_admin(update.effective_user.id):
        with db() as con:
            waiting_receipt = con.execute(
                "SELECT id FROM requests WHERE user_id=? AND status IN ('awaiting_payment_amount','awaiting_payment_receipt') ORDER BY created_at DESC LIMIT 1",
                (update.effective_user.id,)
            ).fetchone()
        if waiting_receipt and not menu_action:
            await msg.reply_text("📸 Para continuar es obligatorio adjuntar una foto del comprobante de transferencia. Envía la captura como imagen, no como texto.")
            return

    if not is_admin(update.effective_user.id) and not await require_channel(update, context):
        return

    if not is_admin(update.effective_user.id):
        if text in {"🎟️ Ver listas activas", "listas", "lista", "hola", "buenas", "rifa", "inicio"}:
            selected_id = context.user_data.get("selected_raffle_id")
            selected = get_raffle(selected_id) if selected_id else None
            if text.lower() == "lista" and selected and selected["group_id"] == DEFAULT_GROUP_ID and selected["status"] == "active":
                picker_message = await msg.reply_text(
                    number_picker_text(selected_id, update.effective_user.id),
                    parse_mode="HTML", reply_markup=number_picker_keyboard(selected_id, update.effective_user.id)
                )
                await msg.reply_text(
                    "👇 Cuando termines de marcar tus números, elige una acción:",
                    reply_markup=number_picker_actions_keyboard(selected_id)
                )
                with db() as con:
                    con.execute("INSERT INTO number_picker_messages(raffle_id,user_id,chat_id,message_id,page) VALUES(?,?,?,?,0) "
                                "ON CONFLICT(raffle_id,user_id) DO UPDATE SET chat_id=excluded.chat_id,message_id=excluded.message_id,page=0",
                                (selected_id, update.effective_user.id, msg.chat_id, picker_message.message_id))
            else:
                await lists_cmd(update, context)
            return
        if text == "📲 Descargar aplicación":
            if DOWNLOAD_APP_URL:
                await msg.reply_text("📲 Pulsa el enlace para descargar la aplicación:", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Descargar aplicación", url=DOWNLOAD_APP_URL)]]))
            else:
                await msg.reply_text("El administrador todavía debe proporcionar el enlace de descarga de la aplicación.")
            return
        if menu_action:
            try:
                if menu_action == "history":
                    await send_public_results(msg)
                else:
                    title, body = build_user_stats(update.effective_user.id, menu_action)
                    await msg.reply_text(title + "\n\n" + body, parse_mode="HTML", reply_markup=user_keyboard())
            except Exception:
                log.exception("No se pudo mostrar la opción del panel de usuario: %s", menu_action)
                await msg.reply_text(
                    "⚠️ No pude cargar esta información en este momento. Inténtalo nuevamente o avisa al administrador.",
                    reply_markup=user_keyboard()
                )
            return
        if text == "🆘 Ayuda / soporte":
            context.user_data["awaiting_support"] = True
            await msg.reply_text("🆘 Escribe tu consulta en un solo mensaje. La enviaré al administrador para que pueda ayudarte.")
            return
        if context.user_data.get("awaiting_support"):
            context.user_data.pop("awaiting_support", None)
            try:
                support_keyboard = InlineKeyboardMarkup([[
                    InlineKeyboardButton("↩️ Responder a este participante", callback_data=f"supportreply:{update.effective_user.id}")
                ]])
                await context.bot.send_message(ADMIN_ID,
                    "🆘 SOLICITUD DE SOPORTE\n"
                    f"Participante: {update.effective_user.full_name}\n"
                    f"ID: {update.effective_user.id}\n"
                    f"Usuario: @{update.effective_user.username or 'sin username'}\n\n{text}",
                    reply_markup=support_keyboard)
                await msg.reply_text("✅ Tu consulta fue enviada al administrador. Te responderá por este chat.", reply_markup=user_keyboard())
            except Exception:
                log.exception("No se pudo enviar la consulta de soporte")
                await msg.reply_text("No pude enviar tu consulta ahora. Inténtalo de nuevo más tarde.", reply_markup=user_keyboard())
            return

    # Panel fijo: solo responde en el chat privado y al administrador autorizado.
    if update.effective_chat.type == "private" and is_admin(update.effective_user.id):
        if text.startswith("👥 Usuarios Registrados ("):
            await msg.reply_text(
                f"👥 Usuarios Registrados: {eligible_user_count()}",
                reply_markup=admin_keyboard()
            )
            return
        action = ADMIN_MENU_ACTIONS.get(text)
        if action:
            await admin_menu_action(update, context, action)
            return

    if text.startswith("👥 Usuarios Registrados ("):
        await msg.reply_text(
            f"👥 Usuarios Registrados: {eligible_user_count()}",
            reply_markup=user_keyboard()
        )
        return

    if await process_admin_flow(update, context):
        return
    if text.lower() == "lista":
        selected_id = context.user_data.get("selected_raffle_id")
        selected = get_raffle(selected_id) if selected_id else None
        if selected and selected["group_id"] == DEFAULT_GROUP_ID and selected["status"] == "active":
            picker_message = await msg.reply_text(
                number_picker_text(selected_id, update.effective_user.id),
                parse_mode="HTML", reply_markup=number_picker_keyboard(selected_id, update.effective_user.id)
            )
            await msg.reply_text(
                "👇 Cuando termines de marcar tus números, elige una acción:",
                reply_markup=number_picker_actions_keyboard(selected_id)
            )
            with db() as con:
                con.execute("INSERT INTO number_picker_messages(raffle_id,user_id,chat_id,message_id,page) VALUES(?,?,?,?,0) "
                            "ON CONFLICT(raffle_id,user_id) DO UPDATE SET chat_id=excluded.chat_id,message_id=excluded.message_id,page=0",
                            (selected_id, update.effective_user.id, msg.chat_id, picker_message.message_id))
        else:
            await lists_cmd(update, context)
        return
    if text.lower() in {"listas", "hola", "buenas", "rifa", "inicio"}:
        await lists_cmd(update, context)
        return
    if not re.fullmatch(r"\d+(?:\s*,\s*\d+)*", text):
        return
    await msg.reply_text(
        "🎟️ Para elegir tus números, abre la lista y toca cada casilla del 00 al 99. "
        "Cuando termines, pulsa «📨 ENVIAR SELECCIÓN».",
        reply_markup=user_keyboard()
    )
    return

    if not is_admin(update.effective_user.id):
        with db() as con:
            user_block = con.execute("SELECT playing_blocked FROM bot_users WHERE user_id=?", (update.effective_user.id,)).fetchone()
        if user_block and int(user_block["playing_blocked"] or 0):
            await msg.reply_text(
                "🔒 *TUS JUGADAS ESTÁN BLOQUEADAS*\n\nEl administrador ha bloqueado temporalmente tu posibilidad de reservar números. Puedes seguir consultando las listas y tu historial.",
                parse_mode="Markdown", reply_markup=user_keyboard()
            )
            return
        eligible = eligible_user_count()
        if not is_playing_enabled():
            await msg.reply_text(
                "🔒 *LAS JUGADAS ESTÁN BLOQUEADAS POR EL ADMINISTRADOR*\n\n"
                f"Actualmente hay {eligible} usuario(s) registrados en el bot. "
                "Puedes consultar las listas, pero no reservar números hasta que el administrador desbloquee las jugadas.",
                parse_mode="Markdown", reply_markup=user_keyboard()
            )
            return

    group_id = DEFAULT_GROUP_ID
    selected_id = context.user_data.get("selected_raffle_id")
    raffle = get_raffle(selected_id) if selected_id else None
    if raffle and (raffle["group_id"] != group_id or raffle["status"] not in ("active", "blocked")):
        raffle = None
        context.user_data.pop("selected_raffle_id", None)
    if not raffle:
        raffles = active_raffles(group_id)
        if len(raffles) == 1:
            raffle = raffles[0]
            context.user_data["selected_raffle_id"] = raffle["id"]
        elif len(raffles) > 1:
            await msg.reply_text(
                "Antes de escoger números, selecciona la lista correspondiente con /listas."
            )
            return
        else:
            await msg.reply_text("🔒 No hay listas activas en este grupo.")
            return

    if raffle["status"] == "blocked" and not is_admin(update.effective_user.id):
        await msg.reply_text(
            "🔒 El administrador bloqueó temporalmente las jugadas de esta lista. "
            "Puedes seguir consultándola y marcando números, pero no enviar la selección.",
            reply_markup=user_keyboard()
        )
        return
    numbers = list(dict.fromkeys(int(x.strip()) for x in text.split(",")))
    if any(n < 0 or n >= raffle["total_numbers"] for n in numbers):
        await msg.reply_text("Los números deben estar entre 00 y 99.")
        return
    uid = update.effective_user.id
    uname = update.effective_user.username or ""
    name = update.effective_user.full_name or update.effective_user.first_name or "Participante"
    req_id = uuid.uuid4().hex[:12]
    created = now_utc()
    first_deadline = created + timedelta(minutes=RESERVATION_MINUTES)

    async with db_lock:
        with db() as con:
            con.execute("BEGIN IMMEDIATE")
            placeholders = ",".join("?" for _ in numbers)
            rows = con.execute(
                f"SELECT number,status,user_id,name,username FROM numbers "
                f"WHERE raffle_id=? AND number IN ({placeholders})",
                [raffle["id"], *numbers]
            ).fetchall()
            by_num = {r["number"]: dict(r) for r in rows}
            conflicts = [n for n in numbers if by_num.get(n, {}).get("status") != "available"]
            if conflicts:
                details = []
                for n in conflicts:
                    owner = by_num.get(n, {})
                    owner_id = owner.get("user_id")
                    owner_name = owner.get("name") or "otro participante"
                    owner_username = (owner.get("username") or "").strip().lstrip("@")
                    if owner_id:
                        display = f"@{owner_username}" if owner_username else owner_name
                        owner_ref = f'<a href="tg://user?id={owner_id}">{html.escape(display)}</a>'
                        details.append(f"• Número <b>{n:02d}</b> — ocupado por {owner_ref}")
                    else:
                        details.append(f"• Número <b>{n:02d}</b> — no disponible")
                await msg.reply_text(
                    "⚠️ <b>Uno o más números ya están ocupados:</b>\n\n" + "\n".join(details) +
                    "\n\nElige otros números disponibles.",
                    parse_mode="HTML", reply_markup=user_keyboard()
                )
                return
            con.executemany(
                "UPDATE numbers SET status='pending',user_id=?,name=?,username=?,updated_at=? "
                "WHERE raffle_id=? AND number=? AND status='available'",
                [(uid, name, uname, iso_now(), raffle["id"], n) for n in numbers]
            )
            con.execute(
                """INSERT INTO requests(id,raffle_id,user_id,name,username,numbers_json,
                   origin_chat,status,created_at,expires_at,price_per_number,total_amount)
                   VALUES(?,?,?,?,?,?,?,'awaiting_button',?,?,?,?)""",
                (req_id, raffle["id"], uid, name, uname, json.dumps(numbers),
                 update.effective_chat.id, created.isoformat(), first_deadline.isoformat(),
                 float(raffle["price"]), len(numbers) * float(raffle["price"]))
            )

    amount = len(numbers) * float(raffle["price"])
    number_text = ", ".join(f"{n:02d}" for n in numbers)
    request_text = (
        f"⏳ *SOLICITUD EN PROCESO*\n\n"
        f"🎟️ Lista: *{raffle['name']}*\n"
        f"👤 Participante: [{name}](tg://user?id={uid})\n"
        f"🔢 Números: *{number_text}*\n"
        f"💵 Precio por número: *{float(raffle['price']):.2f} {CURRENCY}*\n"
        f"💰 Total a pagar: *{amount:.2f} {CURRENCY}*\n"
        f"🏆 Premio: *{raffle['prize'] or 'Por anunciar'}*\n"
        f"💎 Valor del premio: *{raffle.get('prize_value') or 'Por definir'}*\n\n"
        f"Realiza el pago dentro de los próximos {RESERVATION_MINUTES} minutos. "
        "Pulsa «Solicitar Llave PIX» para recibir la llave de pago por este chat privado."
    )
    try:
        key_keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("🔑 Solicitar Llave PIX", callback_data=f"keyrequest:{req_id}")
        ]])
        sent = await context.bot.send_message(
            chat_id=update.effective_chat.id, text=request_text, parse_mode="Markdown",
            reply_markup=key_keyboard
        )
        with db() as con:
            con.execute("UPDATE requests SET group_message_id=? WHERE id=?", (sent.message_id, req_id))
        await refresh_raffle_progress_messages(context, raffle["id"])
        await refresh_user_progress_panels(context, raffle["id"])
    except Exception:
        log.exception("No se pudo enviar la solicitud al chat privado")
        # Si no se pudo publicar, liberar la reserva para no bloquear números sin aviso.
        with db() as con:
            for n in numbers:
                con.execute(
                    "UPDATE numbers SET status='available',user_id=NULL,name='',username='',updated_at=? "
                    "WHERE raffle_id=? AND number=? AND status='pending' AND user_id=?",
                    (iso_now(), raffle["id"], n, uid)
                )
            con.execute("UPDATE requests SET status='cancelled',processed_at=? WHERE id=?", (iso_now(), req_id))
        await msg.reply_text("No se pudo publicar la solicitud. Los números fueron liberados; inténtalo de nuevo.")


def clean_expired_number_reservations(con):
    """Libera selecciones temporales vencidas sin tocar solicitudes ya enviadas."""
    con.execute("DELETE FROM number_reservations WHERE expires_at<=?", (iso_now(),))


def number_picker_text(raffle_id, user_id, page=0):
    with db() as con:
        clean_expired_number_reservations(con)
        raffle = con.execute("SELECT * FROM raffles WHERE id=?", (raffle_id,)).fetchone()
        selected = [int(r[0]) for r in con.execute(
            "SELECT number FROM number_reservations WHERE raffle_id=? AND user_id=? ORDER BY number",
            (raffle_id, user_id)
        ).fetchall()]
        reservations_count = con.execute(
            "SELECT COUNT(*) FROM number_reservations WHERE raffle_id=?", (raffle_id,)
        ).fetchone()[0]
    if not raffle:
        return "<b>Esta lista ya no existe.</b>"
    chosen = ", ".join(f"{n:02d}" for n in selected) if selected else "Ninguno todavía"
    return (
        f"<b>🎟️ {html.escape(raffle['name'])}</b>\n"
        f"💵 Valor por número: <b>{float(raffle['price']):.2f} {CURRENCY}</b>\n"
        f"🏆 Premio: <b>{html.escape(str(raffle['prize'] or 'Por anunciar'))}</b>\n"
        f"💎 Valor del premio: <b>{html.escape(str(raffle['prize_value'] or 'Por definir'))}</b>\n\n"
        "👇 <b>Toca los números disponibles para seleccionarlos.</b>\n"
        "🟢 Libre · 🟡 Selección temporal · 🔴 Ocupado\n\n"
        f"<b>Tus números:</b> {chosen}\n"
        f"<b>Seleccionados:</b> {len(selected)} · <b>En reserva temporal:</b> {reservations_count}\n"
        "<b>Cuadrícula:</b> 00–99 (desliza para ver todos los números)\n\n"
        "Al pulsar ENVIAR, se registrará tu solicitud y recibirás las instrucciones de pago."
    )


def number_picker_keyboard(raffle_id, user_id, page=0):
    """Muestra los 100 números en una sola cuadrícula vertical desplazable."""
    with db() as con:
        clean_expired_number_reservations(con)
        number_rows = con.execute(
            "SELECT number,status,user_id,name FROM numbers "
            "WHERE raffle_id=? AND number>=0 AND number<100 ORDER BY number",
            (raffle_id,)
        ).fetchall()
        temporary = {int(r['number']): dict(r) for r in con.execute(
            "SELECT number,user_id,name FROM number_reservations WHERE raffle_id=?",
            (raffle_id,)
        ).fetchall()}
    by_number = {int(r['number']): dict(r) for r in number_rows}
    rows = []
    # Cinco columnas por veinte filas; Telegram permite deslizar el mensaje para recorrerlas.
    for start in range(0, 100, 5):
        line = []
        for number in range(start, start + 5):
            current = by_number.get(number, {})
            status = current.get('status', 'available')
            hold = temporary.get(number)
            label = f"{number:02d}"
            if status == 'available' and hold and int(hold['user_id']) == int(user_id):
                line.append(InlineKeyboardButton(f"☑️{label}", callback_data=f"picknum:{raffle_id}:{number}"))
            elif status == 'available' and hold:
                line.append(InlineKeyboardButton(f"⏳{label}", callback_data=f"pickbusy:{raffle_id}:{number}"))
            elif status == 'available':
                line.append(InlineKeyboardButton(label, callback_data=f"picknum:{raffle_id}:{number}"))
            else:
                owner_id = current.get('user_id')
                if owner_id:
                    icon = "🟡" if status == 'pending' else "🔴"
                    if int(owner_id) == int(user_id):
                        line.append(InlineKeyboardButton(f"{icon}{label}", callback_data=f"pickbusy:{raffle_id}:{number}"))
                    else:
                        line.append(InlineKeyboardButton(f"{icon}{label}", url=f"tg://user?id={int(owner_id)}"))
                else:
                    line.append(InlineKeyboardButton(f"🔒{label}", callback_data=f"pickbusy:{raffle_id}:{number}"))
        rows.append(line)
    return InlineKeyboardMarkup(rows)


def number_picker_actions_keyboard(raffle_id):
    """Acciones en un segundo mensaje: la cuadrícula ya contiene 100 botones."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📨 ENVIAR SELECCIÓN", callback_data=f"picksubmit:{raffle_id}")],
        [InlineKeyboardButton("⬅️ VOLVER ATRÁS · INFORMACIÓN DE ESTA LISTA", callback_data=f"pickback:{raffle_id}")],
    ])


async def refresh_number_picker_messages(context, raffle_id):
    """Actualiza la cuadrícula abierta de los participantes para reflejar reservas al instante."""
    with db() as con:
        targets = con.execute(
            "SELECT user_id,chat_id,message_id,page FROM number_picker_messages WHERE raffle_id=?",
            (raffle_id,)
        ).fetchall()
    for target in targets:
        user_id = int(target['user_id'])
        page = int(target['page'] or 0)
        try:
            await context.bot.edit_message_text(
                chat_id=target['chat_id'], message_id=target['message_id'],
                text=number_picker_text(raffle_id, user_id, page), parse_mode='HTML',
                reply_markup=number_picker_keyboard(raffle_id, user_id, page)
            )
        except Exception:
            log.debug("No se pudo refrescar la cuadrícula del usuario %s", user_id, exc_info=True)


async def send_number_request_from_picker(q, context, raffle_id, numbers):
    uid = q.from_user.id
    if not q.message or q.message.chat.type != "private":
        await q.answer("La selección solo se puede enviar desde el chat privado del bot.", show_alert=True)
        return
    if not is_admin(uid):
        with db() as con:
            user_block = con.execute("SELECT playing_blocked FROM bot_users WHERE user_id=?", (uid,)).fetchone()
        if user_block and int(user_block['playing_blocked'] or 0):
            await q.answer("Tus jugadas están bloqueadas por el administrador.", show_alert=True)
            return
        if not is_playing_enabled():
            await q.answer(
                "Todavía no puedes enviar la selección: necesitamos 100 usuarios y que los contadores del bot, canal y grupo coincidan.",
                show_alert=True
            )
            await q.message.reply_text(
                "🔒 JUGADAS TEMPORALMENTE DESHABILITADAS\n\nPuedes consultar las listas y seleccionar números, pero todavía no puedes enviar tu selección ni iniciar una solicitud de pago. Para habilitar las jugadas, los tres contadores deben coincidir y alcanzar al menos 100 usuarios. ¡Gracias por tu interés!"
            )
            return
    raffle = get_raffle(raffle_id)
    if not raffle or raffle['status'] not in ('active', 'blocked'):
        await q.answer("Esta lista ya no está disponible.", show_alert=True)
        return
    if raffle['status'] == 'blocked' and not is_admin(uid):
        await q.answer("🔒 El administrador bloqueó temporalmente las jugadas de esta lista. Puedes seguir consultándola y marcando números.", show_alert=True)
        return
    uname = q.from_user.username or ''
    name = q.from_user.full_name or q.from_user.first_name or 'Participante'
    req_id = uuid.uuid4().hex[:12]
    created = now_utc()
    deadline = created + timedelta(minutes=RESERVATION_MINUTES)
    async with db_lock:
        with db() as con:
            con.execute("BEGIN IMMEDIATE")
            clean_expired_number_reservations(con)
            held = con.execute(
                "SELECT number FROM number_reservations WHERE raffle_id=? AND user_id=? ORDER BY number",
                (raffle_id, uid)
            ).fetchall()
            numbers = [int(x['number']) for x in held]
            if not numbers:
                await q.answer("Primero selecciona al menos un número.", show_alert=True)
                return
            placeholders = ','.join('?' for _ in numbers)
            actual = con.execute(
                f"SELECT number,status FROM numbers WHERE raffle_id=? AND number IN ({placeholders})",
                [raffle_id, *numbers]
            ).fetchall()
            if len(actual) != len(numbers) or any(x['status'] != 'available' for x in actual):
                await q.answer("Uno de tus números dejó de estar disponible. Actualiza la lista.", show_alert=True)
                return
            con.executemany(
                "UPDATE numbers SET status='pending',user_id=?,name=?,username=?,updated_at=? "
                "WHERE raffle_id=? AND number=? AND status='available'",
                [(uid, name, uname, iso_now(), raffle_id, n) for n in numbers]
            )
            con.execute(
                "INSERT INTO requests(id,raffle_id,user_id,name,username,numbers_json,origin_chat,status,created_at,expires_at,price_per_number,total_amount) "
                "VALUES(?,?,?,?,?,?,?,'awaiting_button',?,?,?,?)",
                (req_id, raffle_id, uid, name, uname, json.dumps(numbers), q.message.chat_id,
                 created.isoformat(), deadline.isoformat(), float(raffle['price']), len(numbers)*float(raffle['price']))
            )
            con.execute("DELETE FROM number_reservations WHERE raffle_id=? AND user_id=?", (raffle_id, uid))
            con.execute("DELETE FROM number_picker_messages WHERE raffle_id=? AND user_id=?", (raffle_id, uid))
    amount = len(numbers) * float(raffle['price'])
    number_text = ', '.join(f"{n:02d}" for n in numbers)
    request_text = (
        f"⏳ *SOLICITUD EN PROCESO*\n\n"
        f"🎟️ Lista: *{raffle['name']}*\n"
        f"👤 Participante: [{name}](tg://user?id={uid})\n"
        f"🔢 Números: *{number_text}*\n"
        f"💵 Precio por número: *{float(raffle['price']):.2f} {CURRENCY}*\n"
        f"💰 Total a pagar: *{amount:.2f} {CURRENCY}*\n"
        f"🏆 Premio: *{raffle['prize'] or 'Por anunciar'}*\n"
        f"💎 Valor del premio: *{raffle.get('prize_value') or 'Por definir'}*\n\n"
        f"Realiza el pago dentro de los próximos {RESERVATION_MINUTES} minutos. "
        "Pulsa «Solicitar Llave PIX» para recibir la llave de pago por este chat privado."
    )
    try:
        key_keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("🔑 Solicitar Llave PIX", callback_data=f"keyrequest:{req_id}")]])
        sent = await context.bot.send_message(chat_id=q.message.chat_id, text=request_text,
                                              parse_mode='Markdown', reply_markup=key_keyboard)
        with db() as con:
            con.execute("UPDATE requests SET group_message_id=? WHERE id=?", (sent.message_id, req_id))
        await q.answer("Selección enviada. Revisa tu solicitud.")
        with db() as con:
            picker_row = con.execute(
                "SELECT chat_id,message_id FROM number_picker_messages WHERE raffle_id=? AND user_id=?",
                (raffle_id, uid)
            ).fetchone()
            con.execute("DELETE FROM number_picker_messages WHERE raffle_id=? AND user_id=?", (raffle_id, uid))
        if picker_row:
            try:
                await context.bot.delete_message(chat_id=picker_row["chat_id"], message_id=picker_row["message_id"])
            except Exception:
                log.debug("No se pudo retirar la cuadrícula tras enviar la selección", exc_info=True)
        try:
            await q.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
        await refresh_number_picker_messages(context, raffle_id)
        await refresh_raffle_progress_messages(context, raffle_id)
        await refresh_user_progress_panels(context, raffle_id)
    except Exception:
        log.exception("No se pudo enviar la solicitud creada desde la cuadrícula")
        with db() as con:
            for n in numbers:
                con.execute("UPDATE numbers SET status='available',user_id=NULL,name='',username='',updated_at=? WHERE raffle_id=? AND number=? AND status='pending' AND user_id=?",
                            (iso_now(), raffle_id, n, uid))
            con.execute("UPDATE requests SET status='cancelled',processed_at=? WHERE id=?", (iso_now(), req_id))
        await q.answer("No se pudo enviar la solicitud. Los números fueron liberados.", show_alert=True)


async def callback_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    data = q.data or ""
    uid = q.from_user.id
    if data == "activity:refresh":
        if not is_admin(uid):
            await q.answer("No autorizado", show_alert=True); return
        await q.answer("El aviso de actividad se gestiona automáticamente.")
        return
    if data == "activity:close":
        if not is_admin(uid):
            await q.answer("No autorizado", show_alert=True); return
        with db() as con:
            con.execute("DELETE FROM bot_settings WHERE setting_key IN ('live_activity_chat_id','live_activity_message_id')")
        await q.answer("Seguimiento en vivo cerrado")
        await q.message.edit_text("Seguimiento de actividad cerrado. Puedes volver al panel administrativo con /admin.")
        return
    if MAINTENANCE_ACTIVE and not is_admin(uid):
        read_only_prefixes = ("userstats:", "userlists:", "userraffleinfo:", "publicresults")
        if not data.startswith(read_only_prefixes):
            await q.answer("🛠️ El bot está en mantenimiento. Las operaciones se habilitarán al restablecer el servicio.", show_alert=True)
            return

    if data.startswith("pickback:"):
        try:
            raffle_id = int(data.split(":", 1)[1])
        except ValueError:
            await q.answer("Lista inválida.", show_alert=True)
            return
        if q.message.chat.type != "private" or (not is_admin(uid) and not await has_required_community_access(context.bot, uid)):
            await q.answer("Abre el bot en privado y verifica tu acceso.", show_alert=True)
            return
        with db() as con:
            picker_row = con.execute(
                "SELECT chat_id,message_id FROM number_picker_messages WHERE raffle_id=? AND user_id=?",
                (raffle_id, uid)
            ).fetchone()
            con.execute("DELETE FROM number_reservations WHERE raffle_id=? AND user_id=?", (raffle_id, uid))
            con.execute("DELETE FROM number_picker_messages WHERE raffle_id=? AND user_id=?", (raffle_id, uid))
        if picker_row:
            try:
                await context.bot.delete_message(chat_id=picker_row["chat_id"], message_id=picker_row["message_id"])
            except Exception:
                log.debug("No se pudo retirar la cuadrícula al volver a la información", exc_info=True)
        context.user_data.pop("selected_raffle_id", None)
        info_text = user_raffle_info_text(raffle_id)
        if not info_text:
            await q.answer("Esta lista ya no está disponible.", show_alert=True)
            raffles = active_raffles(DEFAULT_GROUP_ID)
            if raffles:
                await q.message.edit_text(
                    "🎟️ *LISTAS DISPONIBLES*\nSelecciona una lista para consultar su información:",
                    parse_mode="Markdown", reply_markup=raffle_selector_keyboard(raffles)
                )
            else:
                await q.message.edit_text("No hay listas activas en este momento.")
        else:
            await q.answer("Volviendo a la información de la lista")
            await q.message.edit_text(
                info_text, parse_mode="Markdown", reply_markup=user_raffle_info_keyboard(raffle_id)
            )
        await refresh_number_picker_messages(context, raffle_id)
        return

    if data.startswith("pickpage:"):
        try:
            _, raffle_text, page_text = data.split(":", 2)
            raffle_id, page = int(raffle_text), int(page_text)
            if page not in (0, 1):
                raise ValueError()
        except ValueError:
            await q.answer("Página inválida.", show_alert=True)
            return
        await q.answer()
        try:
            await q.message.edit_text(number_picker_text(raffle_id, uid, page), parse_mode='HTML',
                                      reply_markup=number_picker_keyboard(raffle_id, uid, page))
            with db() as con:
                con.execute("INSERT INTO number_picker_messages(raffle_id,user_id,chat_id,message_id,page) VALUES(?,?,?,?,?) "
                            "ON CONFLICT(raffle_id,user_id) DO UPDATE SET chat_id=excluded.chat_id,message_id=excluded.message_id,page=excluded.page",
                            (raffle_id, uid, q.message.chat_id, q.message.message_id, page))
        except Exception:
            log.debug("No se pudo cambiar la página de la cuadrícula", exc_info=True)
        return

    if data.startswith("picknum:"):
        try:
            _, raffle_text, number_text = data.split(":", 2)
            raffle_id, number = int(raffle_text), int(number_text)
        except ValueError:
            await q.answer("Selección inválida.", show_alert=True)
            return
        if q.message.chat.type != "private" or (not is_admin(uid) and not await has_required_community_access(context.bot, uid)):
            await q.answer("Abre el bot en privado y verifica que estés unido al canal.", show_alert=True)
            return
        raffle = get_raffle(raffle_id)
        if not raffle or raffle['status'] not in ('active', 'blocked'):
            await q.answer("Esta lista ya no está disponible.", show_alert=True)
            return
        with db() as con:
            con.execute("BEGIN IMMEDIATE")
            clean_expired_number_reservations(con)
            # Cada toque renueva por cinco minutos todas las casillas de esta sesión,
            # para que seleccionar varios números no haga vencer los primeros.
            session_expiry = (now_utc() + timedelta(minutes=RESERVATION_MINUTES)).isoformat()
            con.execute("UPDATE number_reservations SET expires_at=? WHERE raffle_id=? AND user_id=?",
                        (session_expiry, raffle_id, uid))
            number_row = con.execute("SELECT status FROM numbers WHERE raffle_id=? AND number=?", (raffle_id, number)).fetchone()
            # Algunas bases antiguas pueden no tener la fila 00 aunque el teclado
            # la muestre como libre. Crear la fila faltante de forma atómica evita
            # que al tocar 00 se informe falsamente que pertenece a otro usuario.
            if number_row is None and 0 <= number < 100:
                con.execute(
                    "INSERT OR IGNORE INTO numbers(raffle_id,number,status,updated_at) VALUES(?,?,'available',?)",
                    (raffle_id, number, iso_now())
                )
                number_row = con.execute(
                    "SELECT status FROM numbers WHERE raffle_id=? AND number=?",
                    (raffle_id, number)
                ).fetchone()
            hold = con.execute("SELECT user_id FROM number_reservations WHERE raffle_id=? AND number=?", (raffle_id, number)).fetchone()
            if not number_row or number_row['status'] != 'available':
                conflict = True
            elif hold and int(hold['user_id']) != uid:
                conflict = True
            elif hold and int(hold['user_id']) == uid:
                con.execute("DELETE FROM number_reservations WHERE raffle_id=? AND number=? AND user_id=?", (raffle_id, number, uid))
                conflict = False
            else:
                expires = (now_utc() + timedelta(minutes=RESERVATION_MINUTES)).isoformat()
                con.execute("INSERT INTO number_reservations(raffle_id,number,user_id,name,username,expires_at) VALUES(?,?,?,?,?,?)",
                            (raffle_id, number, uid, q.from_user.full_name or q.from_user.first_name or 'Participante', q.from_user.username or '', expires))
                conflict = False
        if conflict:
            await q.answer("Ese número ya está seleccionado o está ocupado por otro participante.", show_alert=True)
        else:
            await q.answer("Número actualizado.")
        try:
            page = 0 if number < 50 else 1
            await q.message.edit_text(number_picker_text(raffle_id, uid, page), parse_mode='HTML',
                                      reply_markup=number_picker_keyboard(raffle_id, uid, page))
            with db() as con:
                con.execute("INSERT INTO number_picker_messages(raffle_id,user_id,chat_id,message_id,page) VALUES(?,?,?,?,?) "
                            "ON CONFLICT(raffle_id,user_id) DO UPDATE SET chat_id=excluded.chat_id,message_id=excluded.message_id,page=excluded.page",
                            (raffle_id, uid, q.message.chat_id, q.message.message_id, page))
        except Exception:
            pass
        await refresh_number_picker_messages(context, raffle_id)
        return

    if data.startswith("pickbusy:"):
        try:
            _, raffle_text, number_text = data.split(":", 2)
            raffle_id, number = int(raffle_text), int(number_text)
        except ValueError:
            await q.answer("Número inválido.", show_alert=True)
            return
        with db() as con:
            clean_expired_number_reservations(con)
            hold = con.execute("SELECT user_id,name FROM number_reservations WHERE raffle_id=? AND number=?", (raffle_id, number)).fetchone()
            owner = con.execute("SELECT user_id,name,status FROM numbers WHERE raffle_id=? AND number=?", (raffle_id, number)).fetchone()
        if hold and int(hold['user_id']) != uid:
            await q.answer("Este número está seleccionado temporalmente por otro participante.", show_alert=True)
        elif owner and owner['user_id'] and int(owner['user_id']) != uid:
            await q.answer("Este número ya está ocupado. Toca el número para abrir el perfil del participante.", show_alert=True)
        else:
            await q.answer("Este número ya no está disponible.", show_alert=True)
        try:
            await q.message.edit_reply_markup(reply_markup=number_picker_keyboard(raffle_id, uid))
        except Exception:
            pass
        await refresh_number_picker_messages(context, raffle_id)
        return

    if data.startswith("picksubmit:"):
        try:
            raffle_id = int(data.split(":", 1)[1])
        except ValueError:
            await q.answer("Lista inválida.", show_alert=True)
            return
        if not is_admin(uid) and not await has_required_community_access(context.bot, uid):
            await q.answer("Primero debes unirte al canal.", show_alert=True)
            return
        await send_number_request_from_picker(q, context, raffle_id, [])
        return

    if data.startswith("createlistname:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("Solo el administrador puede crear listas.", show_alert=True)
            return
        flow = context.user_data.get("admin_flow") or {}
        if flow.get("kind") != "create" or flow.get("step") != "name":
            await q.answer("El formulario expiró. Inicia de nuevo desde Crear lista.", show_alert=True)
            return
        try:
            index = int(data.split(":", 1)[1])
            if index not in range(1, 7):
                raise ValueError
        except ValueError:
            await q.answer("Nombre de lista inválido.", show_alert=True)
            return
        name = f"Lista {index}"
        with db() as con:
            duplicate = con.execute("SELECT 1 FROM raffles WHERE lower(trim(name))=lower(trim(?))", (name,)).fetchone()
        if duplicate:
            await q.answer(f"{name} ya existe. Selecciona otro nombre.", show_alert=True)
            await q.message.reply_text("Ese nombre ya está utilizado. Selecciona otro nombre:", reply_markup=raffle_name_keyboard())
            return
        flow["name"] = name
        flow["total"] = 100
        flow["group"] = DEFAULT_GROUP_ID
        flow["step"] = "price"
        await q.answer(f"{name} seleccionado")
        await q.message.reply_text(f"✅ Nombre seleccionado: *{name}*", parse_mode="Markdown")
        await q.message.reply_text(admin_flow_prompt("price"), parse_mode="Markdown", reply_markup=raffle_price_keyboard())
        return

    if data.startswith("editraffle:") or data.startswith("editfield:") or data.startswith("editprice:") or data.startswith("editpercent:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("Solo el administrador puede modificar listas.", show_alert=True)
            return
        parts = data.split(":")
        try:
            raffle_id = int(parts[1])
        except (IndexError, ValueError):
            await q.answer("Lista no válida.", show_alert=True)
            return
        with db() as con:
            raffle_row = con.execute("SELECT * FROM raffles WHERE id=?", (raffle_id,)).fetchone()
            raffle = dict(raffle_row) if raffle_row else None
        if not raffle or raffle["status"] != "active":
            await q.answer("Solo puedes modificar listas activas.", show_alert=True)
            return

        if data.startswith("editraffle:"):
            await q.answer()
            await q.message.reply_text(
                f"✏️ *MODIFICAR {raffle['name']}*\n\n"
                f"Valor actual por número: *R$ {float(raffle['price']):.2f}*\n"
                f"Porcentaje actual: *{raffle['prize_value'] or 'No definido'}*\n\n"
                "¿Qué deseas modificar?",
                parse_mode="Markdown", reply_markup=edit_raffle_field_keyboard(raffle_id)
            )
            return

        if data.startswith("editfield:"):
            field = parts[2] if len(parts) > 2 else ""
            await q.answer()
            if field == "price":
                await q.message.reply_text("Selecciona el nuevo *valor por número*:", parse_mode="Markdown", reply_markup=edit_raffle_price_keyboard(raffle_id))
            elif field == "percent":
                await q.message.reply_text("Selecciona el nuevo *porcentaje del premio*:", parse_mode="Markdown", reply_markup=edit_raffle_percent_keyboard(raffle_id))
            else:
                await q.answer("Opción no válida.", show_alert=True)
            return

        if data.startswith("editprice:"):
            try:
                price = Decimal(parts[2])
                if price not in {Decimal(v) for v in (10, 15, 20, 25, 30, 35)}:
                    raise ValueError()
            except (IndexError, ValueError, InvalidOperation):
                await q.answer("Valor no válido.", show_alert=True)
                return
            match = re.search(r"(65|70|75|80|85)%", str(raffle.get("prize_value") or ""))
            percent = int(match.group(1)) if match else 65
            amount = (price * Decimal(100) * Decimal(percent) / Decimal(100)).quantize(Decimal("0.01"))
            amount_fmt = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
            prize_value = f"R$ {amount_fmt} ({percent}% del total)"
            with db() as con:
                con.execute("UPDATE raffles SET price=?, prize_value=? WHERE id=? AND status='active'", (float(price), prize_value, raffle_id))
            audit("raffle_price_updated", f"Lista #{raffle_id}: nuevo valor R$ {price:.2f}", uid)
            await q.answer("Valor actualizado")
            await q.message.reply_text(
                f"✅ *LISTA MODIFICADA*\n\nLista: *{raffle['name']}*\nNuevo valor por número: *R$ {price:.2f}*\nPorcentaje conservado: *{percent}%*\nNuevo premio calculado: *{prize_value}*",
                parse_mode="Markdown", reply_markup=admin_keyboard()
            )
            return

        if data.startswith("editpercent:"):
            try:
                percent = int(parts[2])
                if percent not in (65, 70, 75, 80, 85):
                    raise ValueError()
            except (IndexError, ValueError):
                await q.answer("Porcentaje no válido.", show_alert=True)
                return
            price = Decimal(str(raffle["price"]))
            amount = (price * Decimal(100) * Decimal(percent) / Decimal(100)).quantize(Decimal("0.01"))
            amount_fmt = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
            prize_value = f"R$ {amount_fmt} ({percent}% del total)"
            with db() as con:
                con.execute("UPDATE raffles SET prize_value=? WHERE id=? AND status='active'", (prize_value, raffle_id))
            audit("raffle_percent_updated", f"Lista #{raffle_id}: nuevo porcentaje {percent}%", uid)
            await q.answer("Porcentaje actualizado")
            await q.message.reply_text(
                f"✅ *LISTA MODIFICADA*\n\nLista: *{raffle['name']}*\nValor por número conservado: *R$ {float(price):.2f}*\nNuevo porcentaje: *{percent}%*\nNuevo premio calculado: *{prize_value}*",
                parse_mode="Markdown", reply_markup=admin_keyboard()
            )
            return

    if data.startswith("createprice:") or data.startswith("createpercent:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("Solo el administrador puede crear listas.", show_alert=True)
            return
        flow = context.user_data.get("admin_flow") or {}
        if flow.get("kind") != "create":
            await q.answer("El formulario expiró. Inicia de nuevo desde Crear lista.", show_alert=True)
            return
        try:
            if data.startswith("createprice:"):
                price = Decimal(data.split(":", 1)[1])
                if price not in {Decimal(x) for x in (10,15,20,25,30,35)} or flow.get("step") != "price":
                    raise ValueError()
                flow["price"] = float(price)
                flow["step"] = "percent"
                await q.answer("Precio seleccionado")
                await q.message.reply_text(f"✅ Valor seleccionado para cada número: *R$ {price}*", parse_mode="Markdown")
                await q.message.reply_text(admin_flow_prompt("percent"), parse_mode="Markdown", reply_markup=raffle_percent_keyboard())
                return
            percent = Decimal(data.split(":", 1)[1])
            if percent not in {Decimal(65), Decimal(70), Decimal(75), Decimal(80), Decimal(85)} or flow.get("step") != "percent":
                raise ValueError()
            group = DEFAULT_GROUP_ID
            if group == 0:
                await q.answer("Falta configurar GROUP_CHAT_ID.", show_alert=True)
                return
            amount = (Decimal(str(flow["price"])) * Decimal("100") * percent / Decimal("100")).quantize(Decimal("0.01"))
            amount_fmt = f"{amount:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
            prize_value = f"R$ {amount_fmt} ({percent}% del total)"
            initial_status = "active" if eligible_user_count() >= 100 else "blocked"
            with db() as con:
                if con.execute("SELECT 1 FROM raffles WHERE lower(trim(name))=lower(trim(?))", (flow["name"],)).fetchone():
                    await q.answer("Ese nombre ya fue utilizado. Inicia otra lista con un nombre diferente.", show_alert=True)
                    context.user_data.pop("admin_flow", None)
                    return
                cur = con.execute(
                    """INSERT INTO raffles(name,group_id,total_numbers,price,prize,prize_value,status,created_at)
                       VALUES(?,?,100,?,'Premio entregado mediante transferencia PIX',?,?,?)""",
                    (flow["name"], group, flow["price"], prize_value, initial_status, iso_now())
                )
                rid = cur.lastrowid
                con.executemany(
                    "INSERT INTO numbers(raffle_id,number,status,updated_at) VALUES(?,?,?,?)",
                    [(rid, n, "available", iso_now()) for n in range(0, 100)]
                )
            audit("new_raffle", f"Rifa #{rid}: {flow['name']}", uid)
            context.user_data.pop("admin_flow", None)
            await q.answer("Porcentaje seleccionado")
            await q.message.reply_text(f"✅ Porcentaje seleccionado para el premio: *{percent}%*", parse_mode="Markdown")
            await q.message.reply_text(
                f"🎉 *Lista creada correctamente*\n\nNombre: *{flow['name']}*\n"
                f"Números: *100*\nValor por número: *R$ {flow['price']:.2f}*\n"
                f"Porcentaje del premio: *{percent}%*\nPremio calculado: *{prize_value}*\n"
                "Premio entregado mediante transferencia PIX.",
                parse_mode="Markdown", reply_markup=admin_keyboard()
            )
            return
        except (ValueError, InvalidOperation, sqlite3.IntegrityError):
            await q.answer("Opción no válida o nombre repetido. Vuelve a iniciar la creación.", show_alert=True)
            return

    if data == "channel:check":
        allowed, reason = await channel_access_status(context.bot, uid)
        group_allowed, group_reason = await community_access_status(context.bot, uid) if allowed else (False, "channel_required")
        if allowed and group_allowed:
            before_count = eligible_user_count()
            q_user = q.from_user
            with db() as con:
                known = con.execute("SELECT channel_member FROM bot_users WHERE user_id=?", (uid,)).fetchone()
                con.execute(
                    "INSERT INTO bot_users(user_id,first_name,username,joined_at,channel_member) VALUES(?,?,?,?,1) "
                    "ON CONFLICT(user_id) DO UPDATE SET first_name=excluded.first_name,username=excluded.username,channel_member=1",
                    (uid, q_user.full_name or q_user.first_name or "Participante", q_user.username or "", iso_now())
                )
            after_count = eligible_user_count()
            if not known or not bool(known["channel_member"]):
                await notify_member_count(context, after_count)
            else:
                await update_user_counters(context, after_count)
            await q.answer("¡Acceso confirmado!")
            await q.message.reply_text("✅ Ya tienes acceso. Usa el menú para ver las listas.", reply_markup=user_keyboard())
        elif reason == "config_missing":
            await q.answer("El canal no está configurado. Avisa al administrador.", show_alert=True)
        elif group_reason == "config_missing":
            await q.answer("El grupo comunitario aún no está configurado por el administrador.", show_alert=True)
        elif str(group_reason).startswith("api_error:"):
            await q.answer("No pude verificar el grupo. El administrador debe revisar el ID y los permisos del bot.", show_alert=True)
        else:
            await q.answer("Debes unirte al canal y al grupo comunitario antes de verificar.", show_alert=True)
        return

    if data.startswith("keyrequest:"):
        req_id = data.split(":", 1)[1]
        with db() as con:
            req = con.execute("SELECT * FROM requests WHERE id=?", (req_id,)).fetchone()
        if not req or uid != req["user_id"]:
            await q.answer("Esta solicitud no te pertenece.", show_alert=True)
            return
        if req["status"] not in {"awaiting_button", "key_requested"}:
            await q.answer("La solicitud ya no está disponible para solicitar la llave.", show_alert=True)
            return
        if req["status"] == "key_requested":
            await q.answer("Ya estás esperando una llave para esta solicitud.", show_alert=True)
            return
        with db() as con:
            claimed = con.execute(
                "UPDATE requests SET status='key_requested' WHERE id=? AND user_id=? AND status='awaiting_button'",
                (req_id, uid)
            ).rowcount
        if not claimed:
            await q.answer("Esta solicitud ya está siendo atendida.", show_alert=True)
            return
        pix = next_random_pix_key()
        if not pix:
            with db() as con:
                con.execute("UPDATE requests SET status='awaiting_button' WHERE id=? AND status='key_requested'", (req_id,))
            await q.answer("No hay llaves PIX registradas. Avisa al administrador.", show_alert=True)
            await context.bot.send_message(ADMIN_ID, "⚠️ Un participante solicitó una llave PIX, pero no hay ninguna registrada.")
            return
        raffle = get_raffle(req["raffle_id"])
        nums = ", ".join(f"{n:02d}" for n in json.loads(req["numbers_json"]))
        pix_key_raw = str(pix["key_text"]).strip()
        # Si la llave fue guardada como "2\n\ncorreo@...", mueve el número
        # al encabezado y deja la llave PIX limpia en su propia línea.
        pix_key_parts = pix_key_raw.split("\n\n", 1)
        pix_header_suffix = ""
        if len(pix_key_parts) == 2 and pix_key_parts[0].strip().isdigit():
            pix_header_suffix = f" {pix_key_parts[0].strip()}"
            pix_key = pix_key_parts[1].strip()
        else:
            pix_key = pix_key_raw
        pix_keyboard_rows = []
        try:
            from telegram import CopyTextButton
            pix_keyboard_rows.append([InlineKeyboardButton(
                text="📋 Copiar llave PIX", copy_text=CopyTextButton(text=pix_key)
            )])
        except (ImportError, TypeError):
            pass
        pix_keyboard_rows.append([InlineKeyboardButton("💵 Ya realicé el pago", callback_data=f"userpaid:{req_id}")])
        try:
            key_msg = await context.bot.send_message(
                chat_id=uid,
                text=(f"🔑 LLAVE PIX · {html.escape(str(pix['label']).upper())}{pix_header_suffix}\n"
                      f"<code>{html.escape(pix_key)}</code>\n\n"
                      "Copia la llave y realiza el pago en tu aplicación bancaria. "
                      "Cuando realices el pago, pulsa «Ya realicé el pago»."),
                parse_mode="HTML",
                reply_markup=InlineKeyboardMarkup(pix_keyboard_rows)
            )
            with db() as con:
                con.execute(
                    "UPDATE requests SET status='awaiting_user_click',pay_button_at=?,payment_deadline_at=NULL,key_message_id=? "
                    "WHERE id=? AND user_id=? AND status='key_requested'",
                    (iso_now(), key_msg.message_id, req_id, uid)
                )
            admin_text = (
                "🔑 <b>LLAVE PIX ENVIADA AUTOMÁTICAMENTE</b>\n\n"
                f"<b>Solicitud:</b> <code>{html.escape(str(req_id))}</code>\n"
                f"<b>Lista:</b> {html.escape(raffle['name'] if raffle else str(req['raffle_id']))}\n\n"
                "<b>Participante:</b>\n"
                f'<a href="tg://user?id={uid}"><b>{html.escape(str(req["name"] or "Participante"))}</b></a>\n'
                f"<b>ID del usuario:</b> <code>{uid}</code>\n\n"
                "<b>Números que jugó:</b>\n"
                f"<b>{html.escape(str(nums))}</b>\n\n"
                "<b>Llave asignada:</b>\n"
                f"{html.escape(str(pix['label']))}\n"
                f"<code>{html.escape(str(pix_key))}</code>"
            )
            await context.bot.send_message(ADMIN_ID, admin_text, parse_mode="HTML")
            await q.answer("¡Llave PIX enviada automáticamente!")
            audit("automatic_pix_key_sent", f"Solicitud {req_id}; llave {pix['label']} (ID {pix['id']})", uid)
        except Exception:
            log.exception("No se pudo enviar automáticamente la llave PIX")
            with db() as con:
                con.execute(
                    "UPDATE requests SET status='awaiting_button' WHERE id=? AND user_id=? AND status='key_requested'",
                    (req_id, uid)
                )
            await q.answer("No pude completar el envío de la llave PIX. Inténtalo nuevamente.", show_alert=True)
        return

    if data == "download_pending":
        await q.answer("El enlace de descarga definitivo está pendiente de que lo proporcione el administrador.", show_alert=True)
        return

    if data.startswith("pixkeys:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("Solo el administrador puede gestionar las llaves PIX.", show_alert=True)
            return
        parts = data.split(":")
        if parts[1] == "menu":
            context.user_data.pop("awaiting_pix_key_input", None)
            keys = get_pix_keys()
            summary = "\n".join(f"{i}. {r['label']}: {r['key_text']}" for i, r in enumerate(keys, 1)) or "Todavía no has registrado llaves PIX."
            await q.answer()
            await q.message.reply_text(
                f"🔑 GESTIÓN DE LLAVES PIX\n\nLlaves activas: {len(keys)}\n{summary}",
                reply_markup=pix_keys_keyboard()
            )
            return
        if parts[1] == "add":
            context.user_data.pop("admin_flow", None)
            context.user_data["awaiting_pix_key_input"] = True
            await q.answer("Envía los datos de la llave.")
            await q.message.reply_text(
                "➕ REGISTRAR LLAVE PIX\n\n"
                "Envía un solo mensaje con este formato:\n"
                "Nombre de la llave/Valor de la llave PIX\n\n"
                "Ejemplo: PIX correo 1/correo@ejemplo.com"
            )
            return
        if parts[1] == "delete_menu":
            keys = get_pix_keys()
            await q.answer()
            if not keys:
                await q.message.reply_text("No hay llaves PIX registradas para eliminar.", reply_markup=pix_keys_keyboard())
            else:
                await q.message.reply_text("Selecciona la llave PIX que deseas eliminar:", reply_markup=pix_keys_delete_keyboard(keys))
            return
        if parts[1] == "delete" and len(parts) == 3:
            try:
                key_id = int(parts[2])
            except ValueError:
                await q.answer("Llave inválida.", show_alert=True)
                return
            with db() as con:
                row = con.execute("SELECT label FROM pix_keys WHERE id=? AND active=1", (key_id,)).fetchone()
                if row:
                    con.execute("UPDATE pix_keys SET active=0 WHERE id=?", (key_id,))
                    # La siguiente ronda se reconstruye con las llaves que sigan activas.
                    con.execute("DELETE FROM bot_settings WHERE setting_key='pix_rotation_remaining'")
            if row:
                audit("pix_key_deleted", f"Llave PIX desactivada: {row['label']}", uid)
                await q.answer("Llave eliminada.")
            else:
                await q.answer("Esa llave ya no existe.", show_alert=True)
            keys = get_pix_keys()
            summary = "\n".join(f"{i}. {r['label']}: {r['key_text']}" for i, r in enumerate(keys, 1)) or "Todavía no hay llaves registradas."
            await q.message.reply_text(
                f"🔑 LLAVES PIX ACTIVAS: {len(keys)}\n\n{summary}",
                reply_markup=pix_keys_keyboard()
            )
            return
        await q.answer("Acción no reconocida.", show_alert=True)
        return

    if data.startswith("supportreply:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("Solo el administrador puede responder al soporte.", show_alert=True)
            return
        try:
            target_id = int(data.split(":", 1)[1])
        except (TypeError, ValueError):
            await q.answer("Identificador de participante inválido.", show_alert=True)
            return
        # Si el admin cambia de participante, detén el indicador anterior.
        previous_target = context.user_data.get("awaiting_support_reply")
        if previous_target and int(previous_target) != target_id:
            stop_admin_typing(int(previous_target))
        context.user_data["awaiting_support_reply"] = target_id
        start_admin_typing(context.bot, target_id)
        await q.answer("Puedes escribir la respuesta.")
        await q.message.reply_text(
            f"✍️ Escribe la respuesta para el participante {target_id}. Se enviará directamente a su chat privado."
        )
        return

    if data.startswith("keyreply:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("Solo el administrador puede responder a esta solicitud.", show_alert=True)
            return
        _, user_id, req_id = data.split(":", 2)
        user_id = int(user_id)
        with db() as con:
            req = con.execute("SELECT * FROM requests WHERE id=? AND user_id=?", (req_id, user_id)).fetchone()
        if not req or req["status"] not in {"key_requested", "awaiting_button"}:
            await q.answer("La solicitud ya no está disponible.", show_alert=True)
            return
        keys = get_pix_keys()
        if not keys:
            await q.answer("Aún no hay llaves PIX registradas.", show_alert=True)
            await q.message.reply_text("🔑 No hay llaves PIX registradas. Entra en «Gestionar llaves PIX» para agregarlas manualmente.")
            return
        buttons = [[InlineKeyboardButton(f"{key['label']} · {key['key_text']}", callback_data=f"pixkey:{key['id']}:{user_id}:{req_id}")] for key in keys]
        await q.answer("Selecciona la llave PIX.")
        await q.message.reply_text("🔑 Selecciona la llave PIX que deseas enviar:", reply_markup=InlineKeyboardMarkup(buttons))
        return

    if data.startswith("pixkey:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("Solo el administrador puede enviar llaves PIX.", show_alert=True)
            return
        try:
            _, key_id_text, user_text, req_id = data.split(":", 3)
            key_id = int(key_id_text)
            user_id = int(user_text)
        except (ValueError, IndexError):
            await q.answer("Opción de llave inválida.", show_alert=True)
            return
        with db() as con:
            key_row = con.execute("SELECT label,key_text FROM pix_keys WHERE id=? AND active=1", (key_id,)).fetchone()
            req = con.execute("SELECT * FROM requests WHERE id=? AND user_id=?", (req_id, user_id)).fetchone()
        if not key_row:
            await q.answer("La llave PIX ya no está activa.", show_alert=True)
            return
        label, key_text = key_row["label"], key_row["key_text"]
        if not req or req["status"] not in {"key_requested", "awaiting_button"}:
            await q.answer("La solicitud ya no está disponible.", show_alert=True)
            return
        pix_keyboard_rows = []
        try:
            from telegram import CopyTextButton
            pix_keyboard_rows.append([InlineKeyboardButton(
                text=str(key_text), copy_text=CopyTextButton(text=str(key_text))
            )])
            copy_hint = "Pulsa el botón con la llave para copiarla y pegarla en tu aplicación bancaria."
        except (ImportError, TypeError):
            copy_hint = "Mantén pulsada la llave para copiarla si tu Telegram no ofrece el botón de copiar."
        pix_keyboard_rows.append([InlineKeyboardButton("💵 Ya realicé el pago", callback_data=f"userpaid:{req_id}")])
        pix_keyboard = InlineKeyboardMarkup(pix_keyboard_rows)
        pix_kind = "teléfono" if "tel" in label.lower() else "correo"
        legacy_key = str(key_text).strip()
        key_msg = await context.bot.send_message(
            user_id,
            f"🔑 LLAVE PIX · PIX {pix_kind.upper()}\n<code>{html.escape(legacy_key)}</code>\n\n{copy_hint}\n\nCopia la llave y realiza el pago en tu aplicación bancaria. Cuando realices el pago, pulsa «Ya realicé el pago».",
            parse_mode="HTML", reply_markup=pix_keyboard
        )
        with db() as con:
            con.execute("UPDATE requests SET status='awaiting_user_click',pay_button_at=?,payment_deadline_at=NULL,key_message_id=? WHERE id=? AND user_id=? AND status IN ('key_requested','awaiting_button')", (iso_now(), key_msg.message_id, req_id, user_id))
        await q.answer(f"Llave {label} enviada.")
        try:
            await q.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass
        await q.message.reply_text(f"✅ Llave PIX enviada al participante {user_id}.")
        audit("manual_key_sent", f"Solicitud {req_id}; llave {label}", uid)
        return

    if data == "userlists:menu":
        if q.message.chat.type != "private" or (not is_admin(uid) and not await has_required_community_access(context.bot, uid)):
            await q.answer("Abre el bot en privado y verifica que estés unido al canal.", show_alert=True)
            return
        raffles = active_raffles(DEFAULT_GROUP_ID)
        await q.answer()
        if not raffles:
            await q.message.edit_text("No hay listas activas en este momento.")
            return
        await q.message.edit_text(
            "🎟️ *LISTAS DISPONIBLES*\nSelecciona una lista para consultar su información:",
            parse_mode="Markdown", reply_markup=raffle_selector_keyboard(raffles)
        )
        return

    if data.startswith("userraffleinfo:"):
        if q.message.chat.type != "private" or (not is_admin(uid) and not await has_required_community_access(context.bot, uid)):
            await q.answer("Abre el bot en privado y verifica que estés unido al canal.", show_alert=True)
            return
        try:
            raffle_id = int(data.split(":", 1)[1])
        except ValueError:
            await q.answer("Lista inválida.", show_alert=True)
            return
        raffle = get_raffle(raffle_id)
        if not raffle or raffle["status"] not in ("active", "blocked") or raffle not in active_raffles(DEFAULT_GROUP_ID):
            await q.answer("Esta lista ya no está disponible.", show_alert=True)
            return
        summary = user_raffle_info_text(raffle_id)
        await q.answer()
        await q.message.edit_text(summary, parse_mode="Markdown", reply_markup=user_raffle_info_keyboard(raffle_id))
        return

    if data.startswith("selectraffle:"):
        raffle_id = int(data.split(":", 1)[1])
        raffle = get_raffle(raffle_id)
        if not is_admin(uid) and not await has_required_community_access(context.bot, uid):
            await q.answer("Primero debes unirte al canal.", show_alert=True)
            await q.message.reply_text("🔒 Únete al canal y verifica tu acceso:", reply_markup=channel_join_keyboard())
            return
        if not raffle or q.message.chat.type != "private" or raffle["status"] not in ("active", "blocked"):
            await q.answer("Esta lista ya no está disponible.", show_alert=True)
            return
        context.user_data["selected_raffle_id"] = raffle_id
        await q.answer("Lista seleccionada")
        sent = await q.message.reply_text(
            number_picker_text(raffle_id, uid),
            parse_mode="HTML", reply_markup=number_picker_keyboard(raffle_id, uid)
        )
        await q.message.reply_text(
            "👇 Cuando termines de marcar tus números, elige una acción:",
            reply_markup=number_picker_actions_keyboard(raffle_id)
        )
        with db() as con:
            con.execute("INSERT INTO number_picker_messages(raffle_id,user_id,chat_id,message_id,page) VALUES(?,?,?,?,0) "
                        "ON CONFLICT(raffle_id,user_id) DO UPDATE SET chat_id=excluded.chat_id,message_id=excluded.message_id,page=0",
                        (raffle_id, uid, q.message.chat_id, sent.message_id))
        return

    if data.startswith(("available:", "progress:")):
        raffle_id = int(data.split(":", 1)[1])
        raffle = get_raffle(raffle_id)
        if not raffle or (not is_admin(uid) and not await has_required_community_access(context.bot, uid)):
            await q.answer("Lista no disponible o acceso no autorizado.", show_alert=True)
            return
        with db() as con:
            available = [int(x[0]) for x in con.execute(
                "SELECT number FROM numbers WHERE raffle_id=? AND number>=0 AND number<100 "
                "AND status='available' ORDER BY number",
                (raffle_id,)
            ).fetchall()]
        await q.answer()
        if data.startswith("progress:"):
            st = stats(raffle_id)
            body = (f"📊 *{raffle['name']}*\n{progress_bar(st['occupied'], st['total'])} "
                    f"*{st['occupied']}/{st['total']}* números vendidos\n"
                    f"🟢 Libres: {st['available']} · 🟡 En proceso: {st['pending']}")
        else:
            if available:
                chunks = [available[i:i+40] for i in range(0, len(available), 40)]
                body = (f"🔢 *NÚMEROS DISPONIBLES · {raffle['name']}*\n\n" +
                        "\n".join(", ".join(f"{n:02d}" for n in chunk) for chunk in chunks))
            else:
                body = f"🔒 No quedan números disponibles en «{raffle['name']}»."
        # En esta versión los detalles de la lista se muestran juntos, sin botones anidados.
        await q.message.reply_text(
            list_text(raffle_id), parse_mode="Markdown", reply_markup=user_keyboard()
        )
        return

    if data.startswith("userstats:"):
        if q.message.chat.type != "private" or is_admin(uid):
            await q.answer("Esta opción es para participantes en privado.", show_alert=True)
            return
        if not await has_required_community_access(context.bot, uid):
            await q.answer("Debes unirte al canal y al grupo comunitario.", show_alert=True)
            await q.message.reply_text("🔒 Únete a ambos espacios y verifica tu acceso:", reply_markup=channel_join_keyboard())
            return
        action = data.split(":", 1)[1]
        if action == "back":
            await q.answer()
            await q.message.reply_text("Menú principal", reply_markup=user_keyboard())
            return
        try:
            await q.answer()
            if action == "history":
                await send_public_results(q.message)
            elif action in {"plays", "prizes", "payments"}:
                title, body = build_user_stats(uid, action)
                await q.message.reply_text(title + "\n\n" + body, parse_mode="HTML", reply_markup=user_keyboard())
            else:
                await q.answer("Consulta desconocida.", show_alert=True)
        except Exception:
            log.exception("Falló la consulta userstats:%s para usuario %s", action, uid)
            await q.message.reply_text(
                "⚠️ No pude completar la consulta. El error quedó registrado para que el administrador pueda revisarlo.",
                reply_markup=user_keyboard()
            )
        return

    if data.startswith("userpaid:"):
        req_id = data.split(":", 1)[1]
        with db() as con:
            con.execute("BEGIN IMMEDIATE")
            req = con.execute("SELECT * FROM requests WHERE id=?", (req_id,)).fetchone()
            if not req:
                await q.answer("Solicitud no encontrada.", show_alert=True)
                return
            if uid != req["user_id"]:
                await q.answer("Solo quien hizo esta solicitud puede pulsar el botón.", show_alert=True)
                return
            if req["status"] != "awaiting_user_click":
                await q.answer("Este botón ya no está activo.", show_alert=True)
                return
            con.execute("UPDATE requests SET status='awaiting_payment_amount',reported_at=? WHERE id=? AND status='awaiting_user_click'", (iso_now(), req_id))
        await q.answer("Indica el monto transferido.", show_alert=True)
        await q.edit_message_reply_markup(reply_markup=None)
        await context.bot.send_message(chat_id=uid, text="💵 MONTO TRANSFERIDO OBLIGATORIO\n\nEscribe el monto exacto que enviaste (por ejemplo: 15,00). Después te pediré la captura.")
        return

    if data.startswith("claimpay:"):
        req_id = data.split(":", 1)[1]
        async with db_lock:
            with db() as con:
                con.execute("BEGIN IMMEDIATE")
                req = con.execute("SELECT * FROM requests WHERE id=?", (req_id,)).fetchone()
                if not req:
                    await q.answer("Solicitud no encontrada.", show_alert=True)
                    return
                if uid != req["user_id"]:
                    await q.answer("Solo quien hizo la solicitud puede reclamar el pago.", show_alert=True)
                    return
                if req["status"] != "expired":
                    await q.answer("Este reclamo ya fue enviado o la solicitud no venció.", show_alert=True)
                    return
                con.execute(
                    "UPDATE requests SET status='claim_pending',reported_at=? WHERE id=? AND status='expired'",
                    (iso_now(), req_id)
                )
        raffle = get_raffle(req["raffle_id"])
        nums = ", ".join(f"{n:02d}" for n in json.loads(req["numbers_json"]))
        await q.answer("Envía la captura de la transferencia aquí, en privado.")
        await q.edit_message_reply_markup(reply_markup=None)
        await context.bot.send_message(
            req["origin_chat"],
            "📸 Para reclamar un pago, envíame ahora una captura de la transferencia en este chat privado. "
            "No la publiques en el canal. Tapa contraseñas, códigos, saldo y datos bancarios sensibles. "
            "Cuando la reciba, se la enviaré al administrador para que revise el caso.",
            parse_mode="Markdown"
        )
        audit("payment_claimed_waiting_receipt", f"Solicitud {req_id}; usuario {uid}")
        return

    if data.startswith("prizerequest:"):
        try:
            winner_id = int(data.split(":", 1)[1])
        except ValueError:
            await q.answer("Solicitud inválida.", show_alert=True)
            return
        if q.message.chat.type != "private":
            await q.answer("Solicita el premio desde el chat privado del bot.", show_alert=True)
            return
        with db() as con:
            winner = con.execute("SELECT * FROM winners WHERE id=?", (winner_id,)).fetchone()
            if not winner or uid != winner["user_id"]:
                await q.answer("Esta solicitud no te pertenece.", show_alert=True)
                return
            if winner["prize_received"] or winner["prize_status"] != "announced":
                await q.answer("La solicitud de este premio ya está en proceso o fue completada.", show_alert=True)
                return
            if not verify_winner_ownership(con, winner):
                await q.answer("No se pudo confirmar que seas el propietario del número ganador.", show_alert=True)
                return
            con.execute("UPDATE winners SET prize_status='pix_input_pending' WHERE id=?", (winner_id,))
        raffle = get_raffle(winner["raffle_id"])
        prize_amount_text = format_brl(raffle_prize_amount(raffle))
        await q.answer("Identidad verificada. Envía tu llave PIX.")
        try:
            await q.edit_message_reply_markup(reply_markup=None)
            await context.bot.send_message(
                uid,
                ("🔑 <b>SOLICITUD DE TU PREMIO</b>\n\n"
                 f"Lista: <b>{html.escape(raffle['name'] if raffle else str(winner['raffle_id']))}</b>\n"
                 f"Número ganador: <b>{int(winner['number']):02d}</b>\n"
                 f"Monto del premio: <b>{prize_amount_text}</b>\n\n"
                 "Para enviar tu premio, escribe ahora tu llave PIX en un mensaje. "
                 "Revisa que esté correcta antes de enviarla. La recibirá directamente el administrador."),
                parse_mode="HTML"
            )
            audit("winner_prize_requested", f"Ganador #{winner_id} solicitó premio y debe enviar llave PIX", uid)
        except Exception:
            log.exception("No se pudo enviar el mensaje para solicitar el premio")
            await context.bot.send_message(uid, "No pude iniciar la solicitud de premio. Inténtalo nuevamente o contacta al administrador.")
        return

    if data.startswith("prizepaid:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("Solo el administrador puede confirmar la transferencia.", show_alert=True)
            return
        winner_id = int(data.split(":", 1)[1])
        with db() as con:
            winner = con.execute("SELECT * FROM winners WHERE id=?", (winner_id,)).fetchone()
            if not winner or winner["prize_status"] != "pix_received" or not winner["pix_key"] or winner["prize_received"]:
                await q.answer("La operación no está lista para registrar la transferencia.", show_alert=True)
                return
            con.execute("UPDATE winners SET prize_status='payout_receipt_pending' WHERE id=?", (winner_id,))
        await q.answer("Envía la captura de la transferencia.")
        raffle = get_raffle(winner["raffle_id"])
        raffle_label = raffle["name"] if raffle else f"ID {winner['raffle_id']}"
        await q.message.reply_text(
            f"📸 Adjunta ahora la captura de la transferencia realizada al ganador {winner['name']} "
            f"(lista: {raffle_label})."
        )
        return

    if data.startswith("prizereceived:"):
        winner_id = int(data.split(":", 1)[1])
        with db() as con:
            winner = con.execute("SELECT * FROM winners WHERE id=?", (winner_id,)).fetchone()
            if not winner or uid != winner["user_id"]:
                await q.answer("Solo el ganador registrado puede confirmar la recepción.", show_alert=True)
                return
            if winner["prize_status"] != "awaiting_user_confirmation" or winner["prize_received"]:
                await q.answer("No hay una transferencia pendiente de confirmar.", show_alert=True)
                return
            con.execute("UPDATE winners SET receipt_pending=1,prize_status='user_confirmed' WHERE id=?", (winner_id,))
        raffle = get_raffle(winner["raffle_id"])
        await context.bot.send_message(
            ADMIN_ID,
            f"✅ <b>EL GANADOR CONFIRMA QUE RECIBIÓ EL PREMIO</b>\n\nLista: <b>{html.escape(raffle['name'] if raffle else str(winner['raffle_id']))}</b>\nGanador: <b>{html.escape(winner['name'])}</b>\nNúmero: <b>{int(winner['number']):02d}</b>\nID: <code>{winner['user_id']}</code>\n\nEstá pendiente su captura de confirmación para publicarla en el canal.",
            parse_mode="HTML"
        )
        await q.answer("Gracias por confirmar. Envía la captura para publicarla en el canal.")
        await q.edit_message_reply_markup(reply_markup=None)
        await context.bot.send_message(
            uid,
            "📸 Para completar la confirmación, envía una captura donde se vea la recepción del premio. La publicaremos en el canal. Tapa contraseñas, códigos y datos bancarios sensibles."
        )
        audit("winner_confirmed_receipt", f"Ganador #{winner_id} confirmó recepción", uid)
        return

    if data.startswith("prize:"):
        await q.answer("Este botón pertenece al flujo anterior. Usa el botón de solicitud de premio del mensaje privado.", show_alert=True)
        return

    if not is_admin(uid):
        await q.answer("⛔ No autorizado.", show_alert=True)
        return

    if data.startswith("pay:"):
        await q.answer()
        _, action, req_id = data.split(":", 2)
        async with db_lock:
            with db() as con:
                con.execute("BEGIN IMMEDIATE")
                req = con.execute("SELECT * FROM requests WHERE id=?", (req_id,)).fetchone()
                if not req or req["status"] != "payment_reported":
                    stale_text = "El usuario todavía no ha enviado el comprobante, o la solicitud ya fue procesada/venció."
                    if q.message.photo:
                        await q.edit_message_caption(caption=stale_text)
                    else:
                        await q.edit_message_text(stale_text)
                    return
                nums = json.loads(req["numbers_json"])
                if action == "ok" and not req["payment_receipt_file_id"]:
                    await q.message.reply_text("⛔ No se puede aprobar: falta la captura obligatoria del pago.")
                    return
                status = "approved" if action == "ok" else "rejected"
                # Evita aprobar parcialmente números que ya no pertenecen a esta solicitud.
                current_numbers = con.execute(
                    "SELECT number,user_id,status FROM numbers WHERE raffle_id=? AND number IN (" +
                    ",".join("?" for _ in nums) + ")", [req["raffle_id"], *nums]
                ).fetchall()
                if action == "ok" and (len(current_numbers) != len(nums) or any(
                    x["status"] != "pending" or x["user_id"] != req["user_id"] for x in current_numbers
                )):
                    error_text = "⚠️ No se puede aprobar: uno o más números ya no están reservados por esta solicitud. Revisa el historial antes de continuar."
                    if q.message.photo:
                        await q.edit_message_caption(caption=error_text)
                    else:
                        await q.edit_message_text(error_text)
                    return
                for n in nums:
                    if action == "ok":
                        con.execute(
                            "UPDATE numbers SET status='occupied',updated_at=? WHERE raffle_id=? AND number=? AND status='pending' AND user_id=?",
                            (iso_now(), req["raffle_id"], n, req["user_id"])
                        )
                    else:
                        con.execute(
                            "UPDATE numbers SET status='available',user_id=NULL,name='',username='',updated_at=? "
                            "WHERE raffle_id=? AND number=? AND status='pending'",
                            (iso_now(), req["raffle_id"], n)
                        )
                amount = float(req["reported_amount"] or req["total_amount"] or 0) if action == "ok" else 0
                con.execute("UPDATE requests SET status=?,processed_at=? WHERE id=?",
                            (status, iso_now(), req_id))
                con.execute(
                    """INSERT INTO purchases(raffle_id,request_id,user_id,name,username,numbers_json,
                       amount,payment_receipt_file_id,status,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (req["raffle_id"], req_id, req["user_id"], req["name"], req["username"],
                     json.dumps(nums), amount, req["payment_receipt_file_id"] or '', status, iso_now())
                )
                if action == "ok":
                    raffle_row = con.execute("SELECT total_numbers,status FROM raffles WHERE id=?", (req["raffle_id"],)).fetchone()
                    occupied_count = con.execute(
                        "SELECT COUNT(*) FROM numbers WHERE raffle_id=? AND number>=0 "
                        "AND number<(SELECT total_numbers FROM raffles WHERE id=?) AND status='occupied'",
                        (req["raffle_id"], req["raffle_id"])
                    ).fetchone()[0]
                    if raffle_row and raffle_row["status"] == "active" and occupied_count >= raffle_row["total_numbers"]:
                        con.execute("UPDATE raffles SET status='sold_out',closed_at=? WHERE id=?",
                                    (iso_now(), req["raffle_id"]))
        raffle = get_raffle(req["raffle_id"])
        numbers_text = ", ".join(f"{n:02d}" for n in nums)
        if action == "ok":
            result_text = (f"✅ PAGO APROBADO · Solicitud {req_id}\n"
                           f"🔢 Números: {numbers_text}\n"
                           f"🎟️ Lista: {raffle['name']}\n"
                           f"💰 Total pagado: {amount:.2f} {CURRENCY}")
            if q.message.photo:
                await q.edit_message_caption(caption=result_text)
            else:
                await q.edit_message_text(result_text)
            for chat_id, message_id in ((req["origin_chat"], req["group_message_id"]), (req["user_id"], req["key_message_id"])):
                if message_id:
                    try:
                        await context.bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
                    except Exception:
                        log.info("No se pudo retirar un teclado antiguo de la solicitud %s", req_id)
            approved_amount_text = f"{amount:.2f} {CURRENCY}"
            await context.bot.send_message(
                req["origin_chat"],
                (
                    "🎉✨ <b>¡PAGO APROBADO!</b> ✨🎉\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    "✅ Tu pago fue verificado y tu participación está confirmada.\n\n"
                    f"🔢 <b>NÚMEROS JUGADOS</b>\n<code>{html.escape(numbers_text)}</code>\n\n"
                    f"🎟️ <b>LISTA</b>\n{html.escape(raffle['name'])}\n\n"
                    f"💰 <b>TOTAL PAGADO</b>\n<b>{html.escape(approved_amount_text)}</b>\n"
                    "━━━━━━━━━━━━━━━━━━\n"
                    "🍀 ¡Mucha suerte en el sorteo!"
                ),
                parse_mode="HTML"
            )
            if CHANNEL_CHAT_ID:
                try:
                    public_name = req["username"] and ("@" + req["username"].lstrip("@")) or req["name"]
                    await context.bot.send_message(
                        chat_id=CHANNEL_CHAT_ID,
                        text=(f"🎟️ <b>JUGADA CONFIRMADA</b>\n\n"
                              f"📋 Lista: <b>{html.escape(raffle['name'])}</b>\n"
                              f"👤 Participante: <a href=\"tg://user?id={req['user_id']}\">{html.escape(public_name)}</a>\n"
                              f"🔢 Números confirmados: <b>{numbers_text}</b>\n"
                              f"💵 Importe pagado: <b>{amount:.2f} {CURRENCY}</b>"),
                        parse_mode="HTML"
                    )
                except Exception:
                    log.exception("No se pudo publicar la jugada confirmada en el canal")
            await refresh_raffle_progress_messages(context, req["raffle_id"])
            await refresh_user_progress_panels(context, req["raffle_id"])
            st_after = stats(req["raffle_id"])
            if st_after and st_after["available"] <= max(5, int(st_after["total"] * 0.10)) and st_after["available"] > 0:
                milestone = f"near_completion_{req['raffle_id']}"
                with db() as con:
                    sent_before = con.execute("SELECT 1 FROM audit_log WHERE action=? LIMIT 1", (milestone,)).fetchone()
                if not sent_before:
                    notice = (f"🔥 ¡La lista «{raffle['name']}» está cerca de completarse!\n"
                              f"Quedan solo {st_after['available']} números disponibles.\n"
                              f"Progreso: {progress_bar(st_after['occupied'], st_after['total'])} {st_after['occupied']}/{st_after['total']}")
                    if CHANNEL_CHAT_ID:
                        try:
                            await context.bot.send_message(CHANNEL_CHAT_ID, notice)
                        except Exception:
                            log.exception("No se pudo publicar aviso de lista próxima a completarse")
                    audit(milestone, f"Quedan {st_after['available']} números")
        else:
            result_text = f"❌ Solicitud {req_id} rechazada."
            if q.message.photo:
                await q.edit_message_caption(caption=result_text)
            else:
                await q.edit_message_text(result_text)
            await context.bot.send_message(
                req["origin_chat"],
                f"❌ Tu solicitud para «{raffle['name']}» fue rechazada. Los números {numbers_text} vuelven a estar disponibles.",
                parse_mode="Markdown"
            )
            await refresh_raffle_progress_messages(context, req["raffle_id"])
            await refresh_user_progress_panels(context, req["raffle_id"])
        audit("payment_" + status, f"Solicitud {req_id}; números {numbers_text}", uid)
        return

    if data.startswith("raffleblock:") or data.startswith("raffleunblock:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("Solo el administrador puede realizar esta acción.", show_alert=True)
            return
        block_action = data.startswith("raffleblock:")
        selected = data.split(":", 1)[1]
        # El estado blocked conserva la lista visible para los usuarios y el
        # administrador, pero impide enviar jugadas en esa lista concreta.
        if block_action:
            with db() as con:
                if selected == "all":
                    con.execute("UPDATE raffles SET status='blocked' WHERE status='active'")
                    set_playing_enabled(False)
                    description = "Todas las listas"
                else:
                    try:
                        raffle_id = int(selected)
                    except ValueError:
                        await q.answer("Lista inválida.", show_alert=True)
                        return
                    cur = con.execute(
                        "UPDATE raffles SET status='blocked' WHERE id=? AND status='active'",
                        (raffle_id,)
                    )
                    if cur.rowcount == 0:
                        await q.answer("La lista ya está bloqueada o no está disponible.", show_alert=True)
                        return
                    raffle = con.execute("SELECT name FROM raffles WHERE id=?", (raffle_id,)).fetchone()
                    description = raffle['name'] if raffle else f"Lista {raffle_id}"
            await q.answer("Lista bloqueada" if selected != "all" else "Todas bloqueadas")
            await q.message.reply_text(
                f"🔒 {description}: envío de jugadas bloqueado. La lista continúa visible; los participantes pueden consultar la información y marcar números, pero no enviar jugadas.",
                reply_markup=admin_keyboard()
            )
            audit("raffles_blocked", f"Bloqueo manual: {description}", uid)
            return
        # El desbloqueo manual no puede saltarse el mínimo automático.
        try:
            counts = await get_three_counts(context.bot)
        except Exception:
            counts = None
        if not counts or not (counts[0] == counts[1] == counts[2] and counts[0] >= 100):
            set_playing_enabled(False)
            detail = "No se pudieron verificar los tres contadores." if not counts else (
                f"Bot: {counts[0]} · Canal: {counts[1]} · Grupo: {counts[2]}"
            )
            await q.answer("Todavía no se cumple el mínimo", show_alert=True)
            await q.message.reply_text(
                "🔒 No se pueden habilitar las jugadas todavía. Los tres contadores deben coincidir y alcanzar al menos 100 usuarios.\n\n" + detail,
                reply_markup=admin_keyboard()
            )
            return
        with db() as con:
            if selected == "all":
                con.execute("UPDATE raffles SET status='active' WHERE status='blocked'")
                description = "Todas las listas"
            else:
                try:
                    raffle_id = int(selected)
                except ValueError:
                    await q.answer("Lista inválida.", show_alert=True)
                    return
                cur = con.execute(
                    "UPDATE raffles SET status='active' WHERE id=? AND status='blocked'",
                    (raffle_id,)
                )
                if cur.rowcount == 0:
                    await q.answer("La lista no está bloqueada o no está disponible.", show_alert=True)
                    return
                raffle = con.execute("SELECT name FROM raffles WHERE id=?", (raffle_id,)).fetchone()
                description = raffle['name'] if raffle else f"Lista {raffle_id}"
        set_playing_enabled(True)
        await q.answer("Lista desbloqueada" if selected != "all" else "Todas desbloqueadas")
        await q.message.reply_text(
            f"🔓 {description}: envío de jugadas habilitado. Los tres contadores coinciden en {counts[0]} usuarios.",
            reply_markup=admin_keyboard()
        )
        audit("raffles_unblocked", f"Desbloqueo autorizado: {description}; contadores={counts}", uid)
        return

    if data.startswith("admin:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("Solo el administrador puede usar este panel en privado.", show_alert=True)
            return
        await q.answer()
        action = data.split(":", 1)[1]
        if action == "count":
            await q.answer(f"Usuarios registrados: {eligible_user_count()}")
            return
        if action == "create":
            context.user_data["admin_flow"] = {"kind": "create", "step": "name"}
            await q.message.reply_text(admin_flow_prompt("name"), parse_mode="Markdown", reply_markup=raffle_name_keyboard())
        elif action == "active":
            rows = active_raffles(DEFAULT_GROUP_ID)
            if not rows:
                await q.message.reply_text("No hay listas activas registradas.", reply_markup=admin_back_keyboard())
            else:
                await q.message.reply_text(
                    f"📋 *LISTAS ACTIVAS · {len(rows)} LISTA(S)*\nSelecciona una lista para consultar sus datos:",
                    parse_mode="Markdown",
                    reply_markup=admin_list_grid_keyboard(rows, "adminactive", "📋")
                )
        elif action == "stats":
            with db() as con:
                rows = [dict(r) for r in con.execute("SELECT * FROM raffles ORDER BY id ASC").fetchall()]
            if not rows:
                await q.message.reply_text("No hay listas registradas.", reply_markup=admin_back_keyboard())
            else:
                keyboard = admin_list_grid_keyboard(rows, "adminstats", "📊", include_back=False, extra_rows=[[InlineKeyboardButton("⬅️ Volver atrás", callback_data="admin:stats"), InlineKeyboardButton("🏠 Volver al panel", callback_data="admin:back")]])
                await q.message.reply_text("Selecciona cualquier lista, abierta o cerrada, para consultar todas sus estadísticas:", reply_markup=keyboard)
        elif action == "winner":
            with db() as con:
                rows = [dict(r) for r in con.execute("SELECT * FROM raffles WHERE status IN ('active','sold_out') ORDER BY id").fetchall()]
            if not rows:
                await q.message.reply_text("No hay listas disponibles para declarar ganador.", reply_markup=admin_back_keyboard())
            else:
                keyboard = admin_list_grid_keyboard(rows, "winnerchoose", "🏆")
                await q.message.reply_text("¿En cuál lista vas a indicar el ganador?", reply_markup=keyboard)
        elif action == "reset":
            with db() as con:
                rows = con.execute("SELECT id,name,status FROM raffles ORDER BY id ASC LIMIT 50").fetchall()
            if not rows:
                await q.message.reply_text("No hay listas registradas.", reply_markup=admin_back_keyboard())
            else:
                keyboard = admin_list_grid_keyboard(rows, "resetchoose", "🔄")
                await q.message.reply_text("Selecciona por ID la lista que deseas reiniciar. Esto libera sus números y conserva el historial.", reply_markup=keyboard)
        elif action == "delete":
            with db() as con:
                rows = con.execute("SELECT id,name,status FROM raffles ORDER BY id ASC LIMIT 50").fetchall()
            if not rows:
                await q.message.reply_text("No hay listas registradas.", reply_markup=admin_back_keyboard())
            else:
                keyboard = admin_list_grid_keyboard(rows, "deletechoose", "🗑️")
                await q.message.reply_text("Selecciona la lista que deseas borrar. Las listas completas están protegidas hasta confirmar la entrega del premio.", reply_markup=keyboard)
        elif action == "backup":
            await send_backup(update, context)
        elif action == "restore":
            context.user_data["awaiting_restore"] = True
            await q.message.reply_text("Envía el archivo de respaldo SQLite (.sqlite3 o .db). Se validará y se preparará para aplicarlo cuando reinicies Render desde el propio bot.", reply_markup=admin_back_keyboard())
        elif action == "activity":
            await q.message.reply_text("👀 El seguimiento de actividad funciona automáticamente.", reply_markup=admin_keyboard())
        elif action == "maintenance":
            report = build_activity_report()
            keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⚠️ Confirmar mantenimiento y respaldo", callback_data="maintenance:confirm"), InlineKeyboardButton("Cancelar", callback_data="maintenance:cancel")]])
            await q.message.reply_text("<b>ANTES DE ENTRAR EN MANTENIMIENTO</b>\n\n" + report + "\n\nAl confirmar se bloquearán las escrituras, se enviarán los avisos y se creará el respaldo SQLite completo.", parse_mode="HTML", reply_markup=keyboard)
        elif action == "service":
            context.user_data["awaiting_restore"] = True
            await q.message.reply_text("🟢 Para restablecer el servicio, envía el archivo SQLite (.sqlite3 o .db). Lo validaré, crearé una copia de protección y pediré confirmación antes de prepararlo para el reinicio de Render.", reply_markup=admin_back_keyboard())
        elif action == "history":
            with db() as con:
                rows = con.execute("SELECT id,name,status FROM raffles ORDER BY id ASC").fetchall()
            if not rows:
                await q.message.reply_text("Todavía no hay listas registradas.", reply_markup=admin_back_keyboard())
            else:
                keyboard = admin_list_grid_keyboard(rows, "adminhistory", "📚", include_back=False, extra_rows=[[InlineKeyboardButton("⬅️ Volver atrás", callback_data="admin:history"), InlineKeyboardButton("🏠 Volver al panel", callback_data="admin:back")]])
                await q.message.reply_text("Selecciona la lista cuyo historial de jugadas deseas revisar:", reply_markup=keyboard)
        elif action == "back":
            context.user_data.pop("admin_flow", None)
            context.user_data.pop("awaiting_pix_key_input", None)
            context.user_data.pop("awaiting_user_play_control", None)
            await q.message.reply_text("⚙️ *PANEL DE ADMINISTRACIÓN*\nSelecciona una operación:", parse_mode="Markdown", reply_markup=admin_keyboard())
        return

    if data.startswith("adminactive:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("No autorizado.", show_alert=True)
            return
        try:
            raffle_id = int(data.split(":", 1)[1])
        except ValueError:
            await q.answer("Lista inválida.", show_alert=True)
            return
        detail = admin_active_list_info(raffle_id)
        if not detail:
            await q.answer("Esta lista ya no está activa.", show_alert=True)
            return
        await q.answer()
        await q.message.edit_text(
            detail, parse_mode="Markdown",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✏️ Modificar lista", callback_data=f"editraffle:{raffle_id}")],
                [InlineKeyboardButton("⬅️ Volver a listas", callback_data="admin:active")]
            ])
        )
        return

    if data.startswith("adminhistory:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("No autorizado.", show_alert=True)
            return
        try:
            raffle_id = int(data.split(":", 1)[1])
        except ValueError:
            await q.answer("Lista inválida.", show_alert=True)
            return
        await q.answer()
        await send_history(update, context, raffle_id)
        return

    if data.startswith("historyreceipt:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("No autorizado.", show_alert=True)
            return
        try:
            purchase_id = int(data.split(":", 1)[1])
        except ValueError:
            await q.answer("Registro inválido.", show_alert=True)
            return
        with db() as con:
            purchase = con.execute(
                "SELECT payment_receipt_file_id FROM purchases WHERE id=?", (purchase_id,)
            ).fetchone()
        if not purchase or not purchase["payment_receipt_file_id"]:
            await q.answer("No hay comprobante guardado para este registro.", show_alert=True)
            return
        await q.answer()
        await context.bot.send_photo(
            chat_id=q.message.chat_id,
            photo=purchase["payment_receipt_file_id"],
            caption=f"🧾 Comprobante de pago · Registro #{purchase_id}"
        )
        return

    if data.startswith("historyforward:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("No autorizado.", show_alert=True)
            return
        try:
            purchase_id = int(data.split(":", 1)[1])
        except ValueError:
            await q.answer("Registro inválido.", show_alert=True)
            return
        with db() as con:
            purchase = con.execute("SELECT user_id FROM purchases WHERE id=?", (purchase_id,)).fetchone()
        if not purchase:
            await q.answer("El registro ya no existe.", show_alert=True)
            return
        try:
            await context.bot.copy_message(
                chat_id=int(purchase["user_id"]),
                from_chat_id=q.message.chat_id,
                message_id=q.message.message_id
            )
            await q.answer("Registro reenviado al usuario.")
            await q.message.reply_text(f"✅ Se reenvió el registro #{purchase_id} al participante.")
        except Exception:
            log.exception("No se pudo reenviar el registro %s", purchase_id)
            await q.answer("No se pudo reenviar. El usuario debe haber iniciado el bot.", show_alert=True)
        return

    if data.startswith("adminstats:"):
        if not is_admin(uid):
            await q.answer("No autorizado.", show_alert=True)
            return
        raffle_id = int(data.split(":", 1)[1])
        st = stats(raffle_id)
        raffle = get_raffle(raffle_id)
        if not st or not raffle:
            await q.answer("Lista no encontrada.", show_alert=True)
            return
        await q.answer()
        with db() as con:
            winner_info = con.execute(
                "SELECT user_id,name,number,announced_at FROM winners WHERE raffle_id=? ORDER BY id DESC LIMIT 1",
                (raffle_id,)
            ).fetchone()
        raw_status = str(st["status"] or "active").lower()
        if raw_status == "finished":
            status_label = "🏁 FINALIZADA"
        elif raw_status == "sold_out":
            status_label = "⏳ CERRADA · EN ESPERA DEL RESULTADO"
        else:
            status_label = "🟢 ACTIVA"
        closed_at = raffle.get("closed_at")
        closed_text = str(closed_at).replace("T", " ")[:19] if closed_at else "Todavía no se ha cerrado"
        if winner_info:
            winner_name = html.escape(str(winner_info["name"] or "Participante"))
            winner_link = f'<a href="tg://user?id={int(winner_info["user_id"])}"><b>{winner_name}</b></a>'
            winner_line = f"🏆 <b>Usuario ganador:</b> {winner_link} · Número <b>{int(winner_info['number']):02d}</b>\n"
        else:
            winner_line = "🏆 <b>Usuario ganador:</b> Aún no hay ganador\n"
        await q.message.reply_text(
            f"📊 <b>ESTADÍSTICAS · {html.escape(str(st['name']))}</b>\n\n"
            f"🔢 <b>Número total:</b> {st['total']}\n"
            f"💵 <b>Valor por número:</b> {st['price']:.2f} {CURRENCY}\n"
            f"🎁 <b>Premio:</b> {html.escape(str(raffle['prize'] or 'Por anunciar'))}\n"
            f"💎 <b>Valor del premio:</b> {html.escape(str(raffle.get('prize_value') or 'Por definir'))}\n"
            f"🔴 <b>Números ocupados:</b> {st['occupied']}\n"
            f"🟡 <b>Números pendientes:</b> {st['pending']}\n"
            f"🟢 <b>Números libres:</b> {st['available']}\n"
            f"💰 <b>Total recaudado (pagos aprobados):</b> {st['revenue']:.2f} {CURRENCY}\n"
            f"📊 <b>Progreso:</b> {progress_bar(st['occupied'] + st['pending'], st['total'])}\n"
            f"📌 <b>Estado:</b> {status_label}\n"
            f"🕒 <b>Fecha y hora de cierre:</b> {html.escape(closed_text)}\n"
            f"{winner_line}"
            f"👥 <b>Grupo:</b> <code>{st['group_id']}</code>",
            parse_mode="HTML", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver atrás", callback_data="admin:stats"), InlineKeyboardButton("🏠 Volver al panel", callback_data="admin:back")]])
        )
        return

    if data.startswith("winnerchoose:"):
        if not is_admin(uid):
            await q.answer("No autorizado.", show_alert=True)
            return
        raffle_id = int(data.split(":", 1)[1])
        raffle = get_raffle(raffle_id)
        if not raffle or raffle["status"] not in ("active", "sold_out"):
            await q.answer("La lista no está disponible para declarar ganador.", show_alert=True)
            return
        await q.answer()
        context.user_data["admin_flow"] = {"kind": "winner", "step": "winner_number", "raffle_id": raffle_id}
        await q.message.reply_text(f"Lista: *{raffle['name']}*.\nEscribe el número ganador:", parse_mode="Markdown")
        return

    if data.startswith("resetchoose:"):
        if not is_admin(uid):
            await q.answer("No autorizado.", show_alert=True)
            return
        raffle_id = int(data.split(":", 1)[1])
        raffle_to_reset = get_raffle(raffle_id)
        if not raffle_to_reset or not is_admin(uid):
            await q.edit_message_text("Lista no encontrada o sin autorización.")
            return
        with db() as con:
            locked = raffle_locked_until_prize_received(con, raffle_id)
        if locked:
            await q.answer("🔒 Lista completa: no se puede reiniciar hasta publicar el ganador y confirmar la entrega del premio.", show_alert=True)
            return
        await q.answer()
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("⚠️ Confirmar reinicio", callback_data=f"resetconfirm:{raffle_id}"),
            InlineKeyboardButton("Cancelar", callback_data="admin:back")
        ]])
        await q.edit_message_text(
            f"⚠️ Se liberarán todos los números de «{raffle_to_reset['name']}». "
            "El historial de compras se conservará. ¿Continuar?",
            reply_markup=keyboard
        )
        return

    if data.startswith("resetconfirm:"):
        if not is_admin(uid):
            await q.answer("No autorizado.", show_alert=True)
            return
        raffle_id = int(data.split(":")[1])
        with db() as con:
            if raffle_locked_until_prize_received(con, raffle_id):
                await q.answer("🔒 Lista protegida hasta publicar el ganador y confirmar la entrega del premio.", show_alert=True)
                return
            exists = con.execute("SELECT 1 FROM raffles WHERE id=?", (raffle_id,)).fetchone()
            if not exists:
                await q.answer("Lista no encontrada.", show_alert=True)
                return
            con.execute("UPDATE numbers SET status='available',user_id=NULL,name='',username='',updated_at=? WHERE raffle_id=?",
                        (iso_now(), raffle_id))
            con.execute("DELETE FROM number_reservations WHERE raffle_id=?", (raffle_id,))
            con.execute(
                "UPDATE requests SET status='cancelled',processed_at=? WHERE raffle_id=? "
                "AND status IN ('pending','awaiting_button','awaiting_user_click','payment_reported')",
                (iso_now(), raffle_id)
            )
            con.execute("UPDATE raffles SET status='active',closed_at=NULL WHERE id=?", (raffle_id,))
        await q.answer()
        audit("reset", f"Rifa #{raffle_id}", uid)
        await q.edit_message_text(f"✅ Rifa #{raffle_id} reiniciada. El historial se conserva.")
        return

    if data.startswith("deletechoose:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("No autorizado.", show_alert=True)
            return
        raffle_id = int(data.split(":", 1)[1])
        with db() as con:
            raffle = con.execute("SELECT * FROM raffles WHERE id=?", (raffle_id,)).fetchone()
            locked = raffle_locked_until_prize_received(con, raffle_id)
        if not raffle:
            await q.answer("Lista no encontrada.", show_alert=True)
            return
        if locked:
            await q.answer("🔒 Lista completa: no se puede borrar hasta publicar el ganador y confirmar la entrega del premio.", show_alert=True)
            return
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("⚠️ Sí, borrar definitivamente", callback_data=f"deleteconfirm:{raffle_id}"),
            InlineKeyboardButton("Cancelar", callback_data="admin:back")
        ]])
        await q.edit_message_text(
            f"⚠️ ¿Borrar definitivamente «{raffle['name']}»? Se eliminarán sus números y registros asociados. Esta acción no se puede deshacer.",
            reply_markup=keyboard
        )
        return

    if data.startswith("deleteconfirm:"):
        if not is_admin(uid) or q.message.chat.type != "private":
            await q.answer("No autorizado.", show_alert=True)
            return
        raffle_id = int(data.split(":", 1)[1])
        with db() as con:
            raffle = con.execute("SELECT name FROM raffles WHERE id=?", (raffle_id,)).fetchone()
            if not raffle:
                await q.answer("La lista ya no existe.", show_alert=True)
                return
            if raffle_locked_until_prize_received(con, raffle_id):
                await q.answer("🔒 Lista protegida hasta confirmar la entrega del premio.", show_alert=True)
                return
            con.execute("DELETE FROM numbers WHERE raffle_id=?", (raffle_id,))
            con.execute("DELETE FROM requests WHERE raffle_id=?", (raffle_id,))
            con.execute("DELETE FROM purchases WHERE raffle_id=?", (raffle_id,))
            con.execute("DELETE FROM winners WHERE raffle_id=?", (raffle_id,))
            con.execute("DELETE FROM raffles WHERE id=?", (raffle_id,))
        await q.answer()
        audit("delete_raffle", f"Lista #{raffle_id}: {raffle['name']}", uid)
        await q.edit_message_text(f"🗑️ Lista «{raffle['name']}» borrada definitivamente.")
        return


async def send_backup(update, context):
    """Envía el mismo respaldo maestro SQLite que usa el proceso automático."""
    global BACKUP_IN_PROGRESS
    if update.effective_chat.type != "private":
        target = update.callback_query.message if update.callback_query else update.effective_message
        await target.reply_text("Abre el panel en privado para crear la copia completa.")
        return
    BACKUP_IN_PROGRESS += 1
    try:
        backup_path = create_database_backup()
        with backup_path.open("rb") as fh:
            await context.bot.send_document(
                chat_id=update.effective_chat.id,
                document=InputFile(fh, filename=backup_path.name),
                caption=("💾 RESPALDO COMPLETO SQLITE\n\n"
                         f"Archivo maestro: {backup_path.name}\n"
                         "Contiene una copia íntegra de todas las tablas y registros de la base de datos en el momento de la captura.")
            )
    except Exception as exc:
        log.exception("No se pudo crear/enviar el respaldo manual")
        target = update.callback_query.message if update.callback_query else update.effective_message
        await target.reply_text(f"❌ No se pudo crear el respaldo: {type(exc).__name__}: {exc}")
    finally:
        BACKUP_IN_PROGRESS = max(0, BACKUP_IN_PROGRESS - 1)


def create_database_backup():
    """Snapshot SQLite completo y consistente mediante Connection.backup()."""
    try:
        tz = ZoneInfo(BACKUP_TIMEZONE)
    except Exception:
        tz = ZoneInfo("America/Sao_Paulo")
    now_local = datetime.now(tz)
    backup_dir = Path(BACKUP_DIR).expanduser()
    backup_dir.mkdir(parents=True, exist_ok=True)
    filename = f"rifas_backup_{now_local.strftime('%Y%m%d_%H%M%S_%z')}.sqlite3"
    backup_path = backup_dir / filename
    source = sqlite3.connect(str(Path(DB_PATH).expanduser()), timeout=60)
    destination = sqlite3.connect(str(backup_path), timeout=60)
    try:
        source.backup(destination, pages=256, sleep=0.05)
        destination.commit()
        check = destination.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise sqlite3.DatabaseError(f"integrity_check del respaldo: {check}")
    except Exception:
        destination.close()
        source.close()
        try:
            backup_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise
    else:
        destination.close()
        source.close()
    return backup_path


async def daily_database_backup(app: Application):
    """Ejecuta el respaldo todos los días a las 06:00 en BACKUP_TIMEZONE."""
    try:
        tz = ZoneInfo(BACKUP_TIMEZONE)
    except Exception:
        log.exception("Zona horaria BACKUP_TIMEZONE inválida; se usará America/Sao_Paulo")
        tz = ZoneInfo("America/Sao_Paulo")
    while True:
        now = datetime.now(tz)
        next_run = now.replace(hour=6, minute=0, second=0, microsecond=0)
        if next_run <= now:
            next_run += timedelta(days=1)
        await asyncio.sleep(max(1, (next_run - now).total_seconds()))
        global BACKUP_IN_PROGRESS
        BACKUP_IN_PROGRESS += 1
        try:
            backup_path = create_database_backup()
            with backup_path.open("rb") as backup_file:
                await app.bot.send_document(
                    chat_id=ADMIN_ID,
                    document=InputFile(backup_file, filename=backup_path.name),
                    caption=(
                        "💾 COPIA DE SEGURIDAD AUTOMÁTICA\n\n"
                        f"Fecha: {datetime.now(tz).strftime('%d-%m-%y')}\n"
                        "Es el mismo formato SQLite completo usado por los respaldos manuales y de mantenimiento; quedó guardado en el servidor."
                    )
                )
            log.info("Copia de seguridad diaria creada y enviada: %s", backup_path)
        except Exception:
            log.exception("No se pudo crear o enviar la copia de seguridad diaria")
        finally:
            BACKUP_IN_PROGRESS = max(0, BACKUP_IN_PROGRESS - 1)



async def send_excel(update, context):
    if update.effective_chat.type != "private":
        if update.callback_query:
            await update.callback_query.answer("Abre el panel en privado para descargar el archivo.", show_alert=True)
        else:
            await update.effective_message.reply_text("Abre el panel en privado para descargar el archivo.")
        return
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        wb = Workbook()
        ws = wb.active
        ws.title = "Rifas"
        ws.append(["ID", "Nombre", "Grupo", "Estado", "Total", "Precio", "Premio", "Valor del premio", "Creada"])
        with db() as con:
            raffles = con.execute("SELECT * FROM raffles ORDER BY id").fetchall()
            for r in raffles:
                ws.append([r["id"], r["name"], r["group_id"], r["status"], r["total_numbers"], r["price"], r["prize"], r["prize_value"], r["created_at"]])
            for title, query in [
                ("Numeros", "SELECT r.name raffle,n.* FROM numbers n JOIN raffles r ON r.id=n.raffle_id ORDER BY r.id,n.number"),
                ("Compras", "SELECT * FROM purchases ORDER BY id"),
                ("Ganadores", "SELECT * FROM winners ORDER BY id"),
                ("Solicitudes", "SELECT * FROM requests ORDER BY created_at"),
                ("Auditoria", "SELECT * FROM audit_log ORDER BY id")
            ]:
                sh = wb.create_sheet(title)
                rows = con.execute(query).fetchall()
                if rows:
                    sh.append(list(rows[0].keys()))
                    for row in rows:
                        sh.append([str(v) if isinstance(v, (dict, list)) else v for v in row])
                else:
                    sh.append(["Sin registros"])
        for sh in wb.worksheets:
            sh.freeze_panes = "A2"
            sh.auto_filter.ref = sh.dimensions
            for cell in sh[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="217346")
            for col in sh.columns:
                letter = col[0].column_letter
                sh.column_dimensions[letter].width = min(max(max(len(str(c.value or "")) for c in col) + 2, 12), 42)
        bio = io.BytesIO()
        wb.save(bio)
        bio.seek(0)
        await context.bot.send_document(
            chat_id=update.effective_chat.id,
            document=InputFile(bio, filename=f"respaldo_rifas_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx"),
            caption="📊 Exportación Excel de las rifas."
        )
    except Exception as e:
        log.exception("Error exportando Excel")
        target = update.callback_query.message if update.callback_query else update.effective_message
        await target.reply_text(f"No se pudo crear el Excel: {e}")


async def send_json(update, context):
    if update.effective_chat.type != "private":
        if update.callback_query:
            await update.callback_query.answer("Abre el panel en privado para descargar el archivo.", show_alert=True)
        else:
            await update.effective_message.reply_text("Abre el panel en privado para descargar el archivo.")
        return
    with db() as con:
        data = {}
        for table in ["bot_settings", "pix_keys", "bot_users", "raffles", "numbers", "requests", "purchases", "winners", "lottery_results", "audit_log"]:
            rows = con.execute(f"SELECT * FROM {table}").fetchall()
            data[table] = [dict(r) for r in rows]
    payload = {"format": "telegram_raffle_backup_v1", "created_at": iso_now(), "data": data}
    bio = io.BytesIO(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
    await context.bot.send_document(
        chat_id=update.effective_chat.id,
        document=InputFile(bio, filename=f"respaldo_rifas_{datetime.now().strftime('%Y%m%d_%H%M')}.json"),
        caption="💾 Copia completa para restauración: listas, números, jugadas, ganadores, usuarios, llaves PIX y ajustes."
    )


async def send_history(update, context, raffle_id):
    """Muestra cada operación de la lista por separado, con acceso al usuario y reenvío."""
    with db() as con:
        raffle = con.execute("SELECT * FROM raffles WHERE id=?", (raffle_id,)).fetchone()
        winners = con.execute(
            "SELECT * FROM winners WHERE raffle_id=? ORDER BY id DESC",
            (raffle_id,)
        ).fetchall()
        rows = con.execute(
            """SELECT p.*, COALESCE(NULLIF(p.username,''),bu.username,'') AS current_username,
                      r.name AS raffle_name, COALESCE(rq.created_at,p.created_at) AS play_created_at,
                      CASE WHEN p.status='rejected' THEN COALESCE(rq.total_amount,p.amount) ELSE p.amount END AS history_amount
               FROM purchases p
               JOIN raffles r ON r.id=p.raffle_id
               LEFT JOIN bot_users bu ON bu.user_id=p.user_id
               LEFT JOIN requests rq ON rq.id=p.request_id
               WHERE p.raffle_id=?
               ORDER BY p.id DESC""",
            (raffle_id,)
        ).fetchall()
    target = update.callback_query.message if update.callback_query else update.effective_message
    if not raffle:
        await target.reply_text("No se encontró esa lista.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver atrás", callback_data="admin:history"), InlineKeyboardButton("🏠 Volver al panel", callback_data="admin:back")]]))
        return
    await target.reply_text(
        f"📚 HISTORIAL COMPLETO · {html.escape(raffle['name'])}\n"
        f"Registros encontrados: {len(rows)}",
        parse_mode="HTML"
    )
    if not rows:
        await target.reply_text("Esta lista todavía no tiene jugadas aprobadas ni rechazadas.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver atrás", callback_data="admin:history"), InlineKeyboardButton("🏠 Volver al panel", callback_data="admin:back")]]))
        return
    winners_by_ticket = {}
    for winner_row in winners:
        key = (int(winner_row["user_id"]), int(winner_row["number"]))
        if key not in winners_by_ticket:
            winners_by_ticket[key] = winner_row
    prize_amount_text = format_brl(raffle_prize_amount(raffle))
    for row in rows:
        try:
            played_numbers = [int(n) for n in json.loads(row["numbers_json"])]
            numbers = ", ".join(f"{n:02d}" for n in played_numbers)
        except (TypeError, ValueError, json.JSONDecodeError):
            played_numbers = []
            numbers = str(row["numbers_json"])
        winning_record = next(
            (winners_by_ticket[(int(row["user_id"]), n)] for n in played_numbers
             if (int(row["user_id"]), n) in winners_by_ticket),
            None
        )
        username = (row["current_username"] or row["username"] or "").lstrip("@")
        display = f"@{username}" if username else (row["name"] or "Usuario")
        status = str(row["status"]).upper()
        timestamp = str(row["play_created_at"] or "Fecha no registrada").replace("T", " ")[:19]
        receipt = "Adjunto registrado" if row["payment_receipt_file_id"] else "Sin captura registrada"
        winner_badge = " 🏆 <b>¡USUARIO GANADOR DEL PREMIO!</b>" if winning_record else ""
        body = (
            "🧾 <b>REGISTRO DE JUGADA</b>\n\n"
            f"📅 <b>Fecha y hora:</b> {html.escape(timestamp)}\n"
            f"👤 <b>Nombre Usuario:</b> <a href=\"tg://user?id={int(row['user_id'])}\">{html.escape(display)}</a>{winner_badge}\n"
            f"🎟️ <b>Nombre de la lista:</b> {html.escape(row['raffle_name'])}\n"
            f"🔢 <b>Números jugados:</b> {html.escape(numbers)}\n"
            f"💰 <b>Importe de la jugada:</b> {format_brl(row['history_amount'])}\n"
            f"📌 <b>Status:</b> {'APROBADA' if row['status']=='approved' else 'RECHAZADA' if row['status']=='rejected' else html.escape(status)}\n"
            f"🧾 <b>Comprobante:</b> {receipt}\n"
            f"🆔 <b>Registro:</b> #{int(row['id'])} · Solicitud {html.escape(str(row['request_id']))}"
        )
        if winning_record:
            winner_date = str(winning_record["announced_at"] or "Fecha no registrada").replace("T", " ")[:19]
            prize_name = str(raffle["prize"] or "Premio de la rifa")
            prize_detail = str(raffle["prize_value"] or prize_amount_text)
            body += (
                "\n\n"
                f"📅 <b>Fecha del resultado:</b> {html.escape(winner_date)}\n"
                f"🎁 <b>Premio ganado:</b> {html.escape(prize_name)}\n"
                f"💰 <b>Valor del premio:</b> {html.escape(prize_amount_text)}\n"
                f"📋 <b>Detalle configurado:</b> {html.escape(prize_detail)}\n"
                f"🔢 <b>Número ganador:</b> {int(winning_record['number']):02d}"
            )
        buttons = [
            InlineKeyboardButton("↗️ Reenviar este registro al usuario", callback_data=f"historyforward:{int(row['id'])}")
        ]
        if row["payment_receipt_file_id"]:
            buttons.append(InlineKeyboardButton("🧾 Ver comprobante", callback_data=f"historyreceipt:{int(row['id'])}"))
        keyboard = InlineKeyboardMarkup([buttons])
        await target.reply_text(body, parse_mode="HTML", reply_markup=keyboard)
        await asyncio.sleep(0.03)
    await target.reply_text("Fin del historial de esta lista.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Volver atrás", callback_data="admin:history"), InlineKeyboardButton("🏠 Volver al panel", callback_data="admin:back")]]))


async def prize_receipt_photo_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Receives the winner's transfer screenshot privately and publishes proof to the transparency channel."""
    message = update.effective_message
    user = update.effective_user
    if not message or not user or not message.photo or message.chat.type != "private":
        return
    # Captura de la transferencia enviada por el administrador al ganador.
    if is_admin(user.id):
        with db() as con:
            payout_winner = con.execute(
                "SELECT * FROM winners WHERE prize_status='payout_receipt_pending' AND prize_received=0 ORDER BY id DESC LIMIT 1"
            ).fetchone()
        if payout_winner:
            photo_file_id = message.photo[-1].file_id
            raffle = get_raffle(payout_winner["raffle_id"])
            try:
                sent = await context.bot.send_photo(
                    chat_id=payout_winner["user_id"], photo=photo_file_id,
                    caption=(f"💸 <b>TRANSFERENCIA DEL PREMIO REALIZADA</b>\n\n"
                             f"Lista: <b>{html.escape(raffle['name'] if raffle else str(payout_winner['raffle_id']))}</b>\n"
                             f"Número ganador: <b>{int(payout_winner['number']):02d}</b>\n\n"
                             "El administrador ha enviado el comprobante de la transferencia. Cuando compruebes que recibiste el premio, pulsa el botón de abajo."),
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("✅ Ya Recibí el Premio", callback_data=f"prizereceived:{payout_winner['id']}")]])
                )
                with db() as con:
                    con.execute("UPDATE winners SET payout_receipt_file_id=?,prize_status='awaiting_user_confirmation' WHERE id=? AND prize_status='payout_receipt_pending'",
                                (photo_file_id, payout_winner["id"]))
                await message.reply_text(f"✅ Comprobante enviado al ganador {payout_winner['name']}. Esperando su confirmación.")
                audit("winner_payout_receipt_sent", f"Ganador #{payout_winner['id']}; mensaje {sent.message_id}", user.id)
            except Exception:
                log.exception("No se pudo enviar el comprobante de transferencia al ganador")
                await message.reply_text("No pude enviar la captura al ganador. La operación sigue pendiente; vuelve a enviar la foto.")
            return
    # Comprobante obligatorio después de pulsar «Ya realicé el pago».
    with db() as con:
        payment_req = con.execute(
            "SELECT * FROM requests WHERE user_id=? AND status='awaiting_payment_receipt' "
            "AND COALESCE(payment_receipt_file_id,'')='' ORDER BY created_at DESC LIMIT 1", (user.id,)
        ).fetchone()
    if payment_req:
        file_id = message.photo[-1].file_id
        raffle = get_raffle(payment_req['raffle_id'])
        numbers = ', '.join(f"{n:02d}" for n in json.loads(payment_req['numbers_json']))
        caption = (
            "💵 COMPROBANTE DE PAGO · REVISIÓN OBLIGATORIA\n"
            f"Solicitud: {payment_req['id']}\nLista: {raffle['name'] if raffle else payment_req['raffle_id']}\n"
            f"Participante: {payment_req['name']} (@{payment_req['username'] or 'sin username'})\n"
            f"ID Telegram: {payment_req['user_id']}\nNúmeros: {numbers}\n"
            f"Importe esperado: {float(payment_req['total_amount'] or 0):.2f} {CURRENCY}\n"
            f"Monto declarado por el usuario: {float(payment_req['reported_amount'] or 0):.2f} {CURRENCY}\n\n"
            "Comprueba en el extracto bancario que la transferencia se haya acreditado y que importe, fecha y referencia coincidan."
        )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("🟢 Aprobar pago", callback_data=f"pay:ok:{payment_req['id']}"),
            InlineKeyboardButton("🔴 Rechazar", callback_data=f"pay:no:{payment_req['id']}")
        ]])
        try:
            await context.bot.send_photo(chat_id=ADMIN_ID, photo=file_id, caption=caption, reply_markup=keyboard)
            with db() as con:
                con.execute("UPDATE requests SET payment_receipt_file_id=?,status='payment_reported' WHERE id=? AND status='awaiting_payment_receipt'", (file_id, payment_req['id']))
            await message.reply_text("✅ Captura recibida y enviada al administrador. Tus números quedarán pendientes hasta que verifique el abono en el extracto bancario.")
            audit("payment_receipt_uploaded", f"Solicitud {payment_req['id']}", user.id)
        except Exception:
            log.exception("No se pudo enviar la captura de pago al administrador")
            await message.reply_text("❌ No pude entregar la captura. Inténtalo de nuevo; tu solicitud sigue pendiente.")
        return

    with db() as con:
        claim_req = con.execute(
            "SELECT * FROM requests WHERE user_id=? AND status='claim_pending' "
            "AND COALESCE(claim_receipt_file_id,'')='' ORDER BY created_at DESC LIMIT 1",
            (user.id,)
        ).fetchone()
    if claim_req:
        photo_file_id = message.photo[-1].file_id
        raffle = get_raffle(claim_req["raffle_id"])
        nums = ", ".join(f"{n:02d}" for n in json.loads(claim_req["numbers_json"]))
        claim_caption = (
            "🚨 RECLAMACIÓN DE PAGO · COMPROBANTE RECIBIDO\n"
            f"Solicitud: {claim_req['id']}\nLista: {raffle['name'] if raffle else claim_req['raffle_id']}\n"
            f"Participante: {claim_req['name']} (@{claim_req['username'] or 'sin username'})\n"
            f"ID Telegram: {claim_req['user_id']}\nNúmeros: {nums}\n"
            f"Importe: {float(claim_req['total_amount'] or 0):.2f} {CURRENCY}\n"
            "Revisar comprobante y gestionar devolución si corresponde."
        )
        try:
            await context.bot.send_photo(chat_id=ADMIN_ID, photo=photo_file_id, caption=claim_caption)
            with db() as con:
                con.execute("UPDATE requests SET claim_receipt_file_id=? WHERE id=?", (photo_file_id, claim_req["id"]))
            await message.reply_text("✅ Captura recibida y enviada al administrador en privado. Revisará tu reclamación.")
            audit("payment_claim_receipt_uploaded", f"Solicitud {claim_req['id']}", user.id)
        except Exception:
            log.exception("No se pudo enviar comprobante de reclamación al administrador")
            await message.reply_text("No pude entregar la captura al administrador. Inténtalo nuevamente.")
        return

    with db() as con:
        winner = con.execute(
            "SELECT * FROM winners WHERE user_id=? AND receipt_pending=1 AND prize_received=0 ORDER BY id DESC LIMIT 1",
            (user.id,)
        ).fetchone()
    if not winner:
        await message.reply_text("No tienes una confirmación de premio pendiente. Pulsa el botón «Recibí el Premio» cuando lo hayas recibido.")
        return
    if not CHANNEL_CHAT_ID:
        await message.reply_text("El canal de transparencia aún no está configurado. No puedo publicar el comprobante todavía; avisa al administrador.")
        return
    photo_file_id = message.photo[-1].file_id
    raffle = get_raffle(winner["raffle_id"])
    prize_amount_text = format_brl(raffle_prize_amount(raffle))
    try:
        with db() as con:
            con.execute("UPDATE winners SET receipt_file_id=? WHERE id=?", (photo_file_id, winner["id"]))
        # Publicación independiente: el resultado original permanece separado e intacto.
        public_caption = (
            f"✅ <b>PREMIO RECIBIDO</b>\n\n"
            f"🎟️ Lista: <b>{html.escape(raffle['name'] if raffle else 'Rifa')}</b>\n"
            f"👤 Ganador: <a href=\"tg://user?id={winner['user_id']}\">{html.escape(winner['name'])}</a>\n"
            f"🎯 Número ganador: <b>{int(winner['number']):02d}</b>\n"
            f"💰 <b>Total del premio: {prize_amount_text}</b>\n\n"
            "📸 El ganador confirmó la recepción y envió el comprobante."
        )
        await context.bot.send_photo(chat_id=CHANNEL_CHAT_ID, photo=photo_file_id, caption=public_caption, parse_mode="HTML")
        with db() as con:
            con.execute("UPDATE winners SET prize_received=1,receipt_pending=0,prize_status='completed',received_at=? WHERE id=?", (iso_now(), winner["id"]))
        await message.reply_text("✅ Captura recibida y publicada en el canal. Tu premio quedó marcado como recibido.")
        try:
            raffle_label = raffle["name"] if raffle else f"ID {winner['raffle_id']}"
            await context.bot.send_message(
                ADMIN_ID,
                f"🏁 Premio de {winner['name']} (lista: {raffle_label}, número {int(winner['number']):02d}) completado. "
                "La captura de recepción fue publicada en el canal."
            )
        except Exception:
            log.exception("No se pudo enviar al administrador la confirmación final del premio")
        audit("prize_receipt_uploaded", f"Ganador #{winner['id']} comprobante enviado", user.id)
    except Exception:
        log.exception("No se pudo publicar el comprobante de premio")
        await message.reply_text("No pude publicar la captura. Inténtalo nuevamente o contacta al administrador; aún no marqué el premio como recibido.")


async def document_handler(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if update.effective_chat.type != "private" or not is_admin(update.effective_user.id) or not context.user_data.get("awaiting_restore"):
        return
    doc = update.effective_message.document
    filename = (doc.file_name or "").lower() if doc else ""
    if not doc or not (filename.endswith(".sqlite3") or filename.endswith(".sqlite") or filename.endswith(".db")):
        await update.effective_message.reply_text("Envía un respaldo SQLite válido (.sqlite3, .sqlite o .db). No se aceptan JSON como respaldo maestro.")
        return
    if doc.file_size and doc.file_size > 100 * 1024 * 1024:
        await update.effective_message.reply_text("El archivo supera el límite de 100 MB permitido para esta restauración.")
        return
    tmp_path = Path(str(PENDING_RESTORE_PATH) + ".upload")
    try:
        tg_file = await context.bot.get_file(doc.file_id)
        await tg_file.download_to_drive(custom_path=str(tmp_path))
        test = sqlite3.connect(f"file:{tmp_path}?mode=ro", uri=True, timeout=30)
        try:
            integrity = test.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise ValueError(f"SQLite integrity_check falló: {integrity}")
            tables = {r[0] for r in test.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            required = {"raffles", "numbers", "requests", "purchases", "winners", "bot_users", "bot_settings"}
            missing = required - tables
            if missing:
                raise ValueError("Faltan tablas esenciales: " + ", ".join(sorted(missing)))
            db_version = test.execute("PRAGMA user_version").fetchone()[0]
        finally:
            test.close()
        context.user_data["restore_candidate"] = str(tmp_path)
        context.user_data["restore_filename"] = doc.file_name
        context.user_data["restore_uploaded_at"] = iso_now()
        timestamp_match = re.search(r"(20\d{6})_(\d{6})", doc.file_name)
        backup_timestamp = (f"{timestamp_match.group(1)[6:8]}/{timestamp_match.group(1)[4:6]}/{timestamp_match.group(1)[:4]} "
                            f"{timestamp_match.group(2)[:2]}:{timestamp_match.group(2)[2:4]}:{timestamp_match.group(2)[4:6]}"
                            if timestamp_match else "No identificada en el nombre del archivo")
        keyboard = InlineKeyboardMarkup([[InlineKeyboardButton("⚠️ Confirmar restauración", callback_data="restore:confirm"), InlineKeyboardButton("Cancelar", callback_data="restore:cancel")]])
        await update.effective_message.reply_text(
            "<b>RESPALDO SQLITE VALIDADO</b>\n\n"
            f"Archivo: <code>{html.escape(doc.file_name)}</code>\n"
            f"Fecha/hora del respaldo (según nombre): <b>{html.escape(backup_timestamp)}</b>\n"
            f"PRAGMA integrity_check: <b>{html.escape(integrity)}</b>\n"
            f"Versión SQLite user_version: <b>{db_version}</b>\n\n"
            "Al confirmar se guardará una copia de protección y el archivo quedará preparado. Para evitar reemplazar la base mientras el bot la usa, la aplicación final se hará durante el próximo reinicio del servicio Render. Los movimientos posteriores a la fecha de este respaldo se perderán.",
            parse_mode="HTML", reply_markup=keyboard
        )
    except Exception as exc:
        log.exception("Archivo SQLite de restauración inválido")
        tmp_path.unlink(missing_ok=True)
        await update.effective_message.reply_text(f"❌ Archivo rechazado: {type(exc).__name__}: {exc}")


async def restore_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id) or q.message.chat.type != "private":
        await q.answer("No autorizado.", show_alert=True)
        return
    if q.data == "restore:cancel":
        candidate = context.user_data.pop("restore_candidate", None)
        if candidate:
            Path(candidate).unlink(missing_ok=True)
        context.user_data.pop("awaiting_restore", None)
        await q.edit_message_text("Restauración cancelada. La base activa no fue modificada.")
        return
    candidate = context.user_data.get("restore_candidate")
    if not candidate or not Path(candidate).is_file():
        await q.edit_message_text("No hay un archivo SQLite validado para restaurar.")
        return
    try:
        # Copia de protección de la base actual antes de preparar la sustitución.
        protection = create_database_backup()
        staged = Path(PENDING_RESTORE_PATH)
        staged.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(candidate, staged)
        marker = Path(str(PENDING_RESTORE_PATH) + ".ready")
        marker.write_text(json.dumps({"created_at": iso_now(), "source_filename": context.user_data.get("restore_filename", "backup.sqlite3"), "protection_backup": str(protection)}, ensure_ascii=False), encoding="utf-8")
        # El modo mantenimiento se activa en la base actual y bloquea cualquier escritura.
        global MAINTENANCE_ACTIVE
        token = _MAINTENANCE_WRITE_ALLOWED.set(True)
        try:
            with db() as con:
                con.execute("INSERT INTO bot_settings(setting_key,setting_value) VALUES('maintenance_mode','1') ON CONFLICT(setting_key) DO UPDATE SET setting_value='1'")
        finally:
            _MAINTENANCE_WRITE_ALLOWED.reset(token)
        MAINTENANCE_ACTIVE = True
        await q.edit_message_text(
            "✅ <b>RESTAURACIÓN PREPARADA</b>\n\n"
            f"Copia de protección creada: <code>{html.escape(protection.name)}</code>\n"
            "El respaldo nuevo quedó validado y guardado en el disco persistente de Render. El bot permanece en mantenimiento.\n\n"
            "Pulsa el botón siguiente para reiniciar Render desde Telegram. Al arrancar, el programa aplicará el SQLite preparado, verificará su integridad y solo entonces anunciará que el servicio está operativo.",
            parse_mode="HTML",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🔄 Reiniciar Render ahora", callback_data="render:restart:confirm")]])
        )
        context.user_data.pop("restore_candidate", None)
        context.user_data.pop("awaiting_restore", None)
        Path(candidate).unlink(missing_ok=True)
    except Exception as exc:
        log.exception("No se pudo preparar la restauración SQLite")
        await q.edit_message_text(f"❌ No se pudo preparar la restauración: {type(exc).__name__}: {exc}. El bot permanece en mantenimiento si ya se había activado.")


async def expire_reservations(app):
    while True:
        try:
            now = iso_now()
            # El botón «Ya realicé el pago» se entrega junto con la llave PIX
            # cuando el administrador la envía manualmente. El temporizador solo
            # controla el plazo posterior a esa entrega.

            # La llave y el botón de pago no caducan; no se liberan números por
            # demorar más de cinco minutos en informar el pago.
        except Exception:
            log.exception("Error en el temporizador de reservas")
        await asyncio.sleep(10)


async def fetch_pick3_pdf():
    """Obtiene la fuente oficial. Devuelve fecha, M/E, resultado y Fireball."""
    import pypdf
    async with aiohttp.ClientSession() as session:
        async with session.get(FLORIDA_PICK3_PDF, timeout=45) as resp:
            resp.raise_for_status()
            pdf_bytes = await resp.read()
    reader = pypdf.PdfReader(io.BytesIO(pdf_bytes))
    text = "\n".join(page.extract_text() or "" for page in reader.pages[:3])
    # Formato del PDF oficial: MM/DD/YY E|M d - d - d FB d
    matches = re.findall(
        r"(\d{2}/\d{2}/\d{2})\s+([EM])\s+(\d)\s*-\s*(\d)\s*-\s*(\d)\s+FB\s+(\d)",
        text
    )
    if not matches:
        raise RuntimeError("No se pudo interpretar el PDF oficial; no se anunciará ningún resultado.")
    target = [m for m in matches if m[1] == PICK3_DRAW]
    if not target:
        raise RuntimeError("No se encontró el tipo de sorteo configurado.")
    date, draw, a, b, c, fb = target[0]
    return date, draw, f"{a}{b}{c}", fb


async def pick3_monitor(app):
    if not PICK3_AUTO_ANNOUNCE:
        return
    while True:
        try:
            date, draw, result, fireball = await fetch_pick3_pdf()
            with db() as con:
                cur = con.execute(
                    """INSERT OR IGNORE INTO lottery_results
                       (draw_date,draw_type,result,fireball,source,fetched_at)
                       VALUES(?,?,?,?,?,?)""",
                    (date, draw, result, fireball, FLORIDA_PICK3_PDF, iso_now())
                )
                is_new = cur.rowcount == 1
            if is_new:
                # Solo informa el resultado oficial; no convierte automáticamente
                # 000-999 a la lista 1-N porque esa regla debe configurarse explícitamente.
                for r in db_raffles_for_draw():
                    await app.bot.send_message(
                        ADMIN_ID,
                        f"🎲 RESULTADO OFICIAL FLORIDA PICK 3\n"
                        f"Fecha: {date} · Sorteo: {'Mediodía' if draw == 'M' else 'Noche'}\n"
                        f"Número: {result} · Fireball: {fireball}\n\n"
                        "El administrador debe confirmar qué número de la rifa corresponde "
                        "según la regla de participación configurada."
                    )
        except Exception:
            log.exception("No se pudo consultar Florida Pick 3")
        await asyncio.sleep(600)


def db_raffles_for_draw():
    with db() as con:
        return [dict(r) for r in con.execute(
            "SELECT * FROM raffles WHERE status='active' AND draw_source='florida_pick3'"
        ).fetchall()]


async def post_init(app: Application):
    global MAINTENANCE_ACTIVE, RESTORE_APPLIED_ON_STARTUP
    if RESTORE_APPLIED_ON_STARTUP:
        token = _maintenance_write_scope()
        try:
            with db() as con:
                con.execute("INSERT INTO bot_settings(setting_key,setting_value) VALUES('maintenance_mode','0') ON CONFLICT(setting_key) DO UPDATE SET setting_value='0'")
        finally:
            _MAINTENANCE_WRITE_ALLOWED.reset(token)
        MAINTENANCE_ACTIVE = False
        try:
            await send_status_announcement(app, operational=True)
        except Exception:
            log.exception("La DB se restauró, pero falló el anuncio de servicio operativo")
        RESTORE_APPLIED_ON_STARTUP = False
    asyncio.create_task(expire_reservations(app))
    asyncio.create_task(pick3_monitor(app))
    asyncio.create_task(daily_database_backup(app))
    try:
        await app.bot.send_message(
            chat_id=ADMIN_ID,
            text="⚙️ PANEL DE ADMINISTRACIÓN\nEl panel está listo. El contador se actualiza automáticamente:",
            reply_markup=admin_keyboard()
        )
    except Exception:
        log.warning(
            "No se pudo enviar automáticamente el panel al administrador. "
            "Abre el chat privado del bot y pulsa Iniciar para habilitar los mensajes."
        )



async def pick3_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ No autorizado.")
        return
    if len(context.args) != 2 or context.args[1].lower() not in {"on", "off"}:
        await update.effective_message.reply_text("Uso: /pick3 ID_RIFA on|off")
        return
    try:
        raffle_id = int(context.args[0])
    except ValueError:
        await update.effective_message.reply_text("ID de rifa inválido.")
        return
    source = "florida_pick3" if context.args[1].lower() == "on" else "manual"
    with db() as con:
        if raffle_locked_until_prize_received(con, raffle_id):
            await update.effective_message.reply_text("🔒 Esta lista está cerrada y protegida. No puedes modificar su configuración hasta que el ganador confirme la recepción del premio.")
            return
        cur = con.execute("UPDATE raffles SET draw_source=? WHERE id=?", (source, raffle_id))
    if not cur.rowcount:
        await update.effective_message.reply_text("No existe esa rifa.")
        return
    audit("pick3_config", f"Rifa #{raffle_id}: {source}", update.effective_user.id)
    await update.effective_message.reply_text(
        f"✅ Monitor PICK 3 {'activado' if source == 'florida_pick3' else 'desactivado'} "
        f"para la rifa #{raffle_id}. Configura PICK3_AUTO_ANNOUNCE=true."
    )


async def welcome_channel_member(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Actualiza miembros conocidos y comunica al admin/usuarios el contador actual."""
    change = update.chat_member
    if not change or not change.chat or change.chat.id != CHANNEL_CHAT_ID:
        return
    member = change.new_chat_member.user
    if member.id == context.bot.id:
        return

    # El contador oficial viene del canal en Telegram, no de la tabla bot_users.
    # Se guarda el valor anterior para actualizar el panel inmediatamente si cambia.
    previous_count = eligible_user_count()
    refreshed_count = await refresh_channel_member_count(context.bot)

    old_status = change.old_chat_member.status
    new_status = change.new_chat_member.status
    is_now_member = (
        new_status in {"member", "administrator", "creator"}
        or (new_status == "restricted" and getattr(change.new_chat_member, "is_member", False))
    )
    was_member = (
        old_status in {"member", "administrator", "creator"}
        or (old_status == "restricted" and getattr(change.old_chat_member, "is_member", False))
    )

    # Respaldo de latencia: si Telegram ya entregó el evento pero su consulta
    # getChatMemberCount todavía devuelve el valor anterior, aplicar el cambio
    # del evento ahora. La siguiente consulta periódica reconciliará el total.
    global CHANNEL_MEMBER_COUNT
    if refreshed_count is not None and refreshed_count == previous_count and is_now_member != was_member:
        CHANNEL_MEMBER_COUNT = max(0, previous_count + (1 if is_now_member else -1))
        refreshed_count = CHANNEL_MEMBER_COUNT
        log.info(
            "Contador ajustado inmediatamente por evento chat_member (%s): %s",
            "entrada" if is_now_member else "salida", refreshed_count
        )

    before_count = previous_count
    with db() as con:
        known = con.execute(
            "SELECT channel_member FROM bot_users WHERE user_id=?", (member.id,)
        ).fetchone()
        if known:
            con.execute(
                "UPDATE bot_users SET channel_member=? WHERE user_id=?",
                (1 if is_now_member else 0, member.id)
            )
    after_count = eligible_user_count()

    # chat_member llega sin que el usuario tenga que pulsar ningún botón del bot.
    # Si el total oficial cambió, reflejarlo inmediatamente en el panel admin.
    if refreshed_count is not None and refreshed_count != previous_count:
        if known and is_now_member and not bool(known["channel_member"]):
            await notify_member_count(context, after_count)
        else:
            await update_admin_counter(context, after_count)

    if known and is_now_member and not bool(known["channel_member"]):
        # El contador ya se actualizó arriba; conservar aquí el aviso de umbral
        # sin duplicar el mensaje del contador.
        if refreshed_count is None or refreshed_count == previous_count:
            await notify_member_count(context, after_count)
        else:
            if after_count >= 100:
                with db() as con:
                    already_notified = con.execute(
                        "SELECT setting_value FROM bot_settings WHERE setting_key='minimum100_notified'"
                    ).fetchone()
                    if not already_notified or already_notified[0] != '1':
                        con.execute(
                            "INSERT INTO bot_settings(setting_key,setting_value) VALUES('minimum100_notified','1') "
                            "ON CONFLICT(setting_key) DO UPDATE SET setting_value='1'"
                        )
                        await context.bot.send_message(
                            ADMIN_ID,
                            "🎉 ¡SE ALCANZÓ EL MÍNIMO DE 100 USUARIOS!\n\n"
                            "Ya puedes desbloquear una lista o todas desde «🔓 Desbloquear jugadas». "
                            "Al desbloquearlas, los participantes recibirán automáticamente un aviso.",
                            reply_markup=admin_keyboard()
                        )
    elif not known and is_now_member and not was_member:
        try:
            admin_clickable_name = (
                f'<a href="tg://user?id={int(member.id)}"><b>{html.escape(member.username and "@" + member.username or member.full_name or member.first_name or "Usuario")}</b></a>'
            )
            await context.bot.send_message(
                ADMIN_ID,
                f"👤 Nuevo miembro del canal: {admin_clickable_name} (ID <code>{member.id}</code>).\n"
                f"Todavía no ha iniciado el bot; no se suma al contador hasta que pulse /start.\n"
                f"👥 Usuarios registrados en el bot: {after_count} · mínimo de referencia: 100.",
                parse_mode="HTML"
            )
        except Exception:
            log.exception("No se pudo avisar al administrador del nuevo miembro del canal")
    elif known and was_member and not is_now_member:
        log.info("Usuario %s salió del canal; elegibles actuales: %s", member.id, after_count)

    if is_now_member and not was_member:
        try:
            info_text = build_welcome_message(
                after_count, member.username or member.full_name or member.first_name or "Participante", member.id
            )
            await send_welcome_message(context.bot, CHANNEL_CHAT_ID, info_text)
        except Exception:
            log.exception("No se pudo publicar bienvenida al nuevo miembro del canal")

async def welcome_new_members(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """No anuncia jugadas en grupos; invita a los nuevos a usar el bot en privado."""
    if not update.effective_message or not update.effective_message.new_chat_members:
        return
    for member in update.effective_message.new_chat_members:
        if member.id != context.bot.id:
            await update.effective_message.reply_text(
                "👋 ¡Bienvenido/a! Para participar y consultar tus jugadas, abre el chat privado del bot y pulsa /start."
            )


async def refresh_raffle_progress_messages(context, raffle_id):
    """Actualiza los mensajes de disponibilidad que cada usuario abrió para esta lista."""
    with db() as con:
        targets = con.execute("SELECT user_id,chat_id,message_id FROM raffle_progress_messages WHERE raffle_id=?", (raffle_id,)).fetchall()
    body = list_text(raffle_id)
    for target in targets:
        try:
            await context.bot.edit_message_text(chat_id=target['chat_id'], message_id=target['message_id'],
                                                text=body, parse_mode='Markdown')
        except Exception:
            log.debug("No se pudo actualizar progreso para usuario %s", target['user_id'], exc_info=True)

def list_text(raffle_id):
    with db() as con:
        r = con.execute("SELECT * FROM raffles WHERE id=?", (raffle_id,)).fetchone()
        if not r:
            return "No existe esa rifa."
        rows = con.execute(
            "SELECT * FROM numbers WHERE raffle_id=? AND number>=0 AND number<? ORDER BY number",
            (raffle_id, int(r["total_numbers"]))
        ).fetchall()
    s = stats(raffle_id)
    lines = [
        f"🎟️ *{r['name']}*",
        f"💵 Valor por número: *{float(r['price']):.2f} {CURRENCY}*",
        f"🏆 Premio: *{r['prize'] or 'Premio entregado mediante transferencia PIX'}*",
        f"💎 Valor del premio: *{r['prize_value'] or 'Por definir'}*",
        f"🔢 Números disponibles: *00 al 99*",
        ""
    ]
    for row in rows:
        n = int(row["number"])
        tag = f"{n:02d}" if r["total_numbers"] <= 100 else str(n)
        if row["status"] == "available":
            lines.append(f"🟢 *{tag}*: Disponible")
        elif row["status"] == "pending":
            lines.append(f"🟡 *{tag}*: En verificación")
        else:
            name = row["name"] or "Participante"
            uid = row["user_id"]
            mention = f"[{name}](tg://user?id={uid})" if uid else name
            lines.append(f"🔴 *{tag}*: {mention}")
    lines += [
        "", f"📊 Progreso: `{progress_bar(s['occupied'] + s['pending'], s['total'])}` *{s['occupied'] + s['pending']}/{s['total']}* (ocupados + pendientes)",
        f"🟢 Disponibles: *{s['available']}* | 🟡 Pendientes: *{s['pending']}*",
        f"💰 Recaudado (pagos aprobados): *{s['revenue']:.2f} {CURRENCY}*",
        f"Estado: *{s['status']}*"
    ]
    return "\n".join(lines)

ADMIN_MENU_ACTIONS = {
    "➕ Crear lista": "create",
    "📋 Listas activas": "active",
    "📊 Estadísticas": "stats",
    "🏆 Indicar Número Ganador": "winner",
    "🔄 Resetear lista": "reset",
    "🗑️ Borrar lista": "delete",
    "💾 Crear respaldo": "backup",
    "♻️ Restaurar respaldo": "restore",
    "👥 Historial": "history",
    "🔑 Gestionar llaves PIX": "pixkeys",
    "👥 Usuarios Registrados": "users",
    "🔒 Bloquear jugadas": "block",
    "🔓 Desbloquear jugadas": "unblock",
    "🛠️ Poner mantenimiento": "maintenance",
    "🟢 Restablecer servicio": "service",
    "🔄 Reiniciar Render": "restart_render",
    "🚫 Bloquear usuario": "block_user",
    "✅ Desbloquear usuario": "unblock_user",
}

def _maintenance_write_scope():
    """Contexto interno para modificar el estado de mantenimiento pese al bloqueo."""
    return _MAINTENANCE_WRITE_ALLOWED.set(True)


def maintenance_is_active():
    global MAINTENANCE_ACTIVE
    try:
        with db() as con:
            row = con.execute("SELECT setting_value FROM bot_settings WHERE setting_key='maintenance_mode'").fetchone()
        MAINTENANCE_ACTIVE = bool(row and str(row[0]) == "1")
    except Exception:
        log.exception("No se pudo consultar el estado de mantenimiento")
    return MAINTENANCE_ACTIVE


# Telegram no informa cuándo una persona cierra el chat o cambia de conversación.
# Por eso usamos una ventana de inactividad breve y renovable con cada evento real.
# El aviso se retira automáticamente cuando vence el último participante activo.
ACTIVITY_IDLE_SECONDS = 45
ACTIVITY_SUPPORT_SECONDS = 120


def _activity_duration_for_callback(data, user_data=None):
    data = (data or "").lower()
    if data.startswith(("picknum:", "pickpage:", "pickbusy:", "picksubmit:", "pickback:")):
        return "👀 Está seleccionando números", 90
    if data.startswith(("selectraffle:", "userraffleinfo:", "userlists:", "userlist:", "raffleinfo:")):
        return "👀 Está consultando una lista y sus detalles", ACTIVITY_IDLE_SECONDS
    if data.startswith(("keyrequest:", "pixkey:", "userpaid:", "pay:")):
        return "👀 Está gestionando la llave o el pago", 90
    if data.startswith(("receipt:", "proof:", "attach:", "prizepaid:")):
        return "👀 Está adjuntando o gestionando un comprobante", 90
    if data.startswith(("userstats:", "publicresults", "history:", "userhistory:")):
        return "👀 Está consultando sus jugadas, premios o resultados", ACTIVITY_IDLE_SECONDS
    if data.startswith(("support", "help")):
        return "🆘 Está usando la opción de soporte", ACTIVITY_SUPPORT_SECONDS
    return "👀 Está navegando por las opciones del bot", ACTIVITY_IDLE_SECONDS


def _activity_for_message(update):
    msg = getattr(update, "effective_message", None)
    if msg and (getattr(msg, "photo", None) or getattr(msg, "document", None)):
        return "👀 Está enviando un comprobante o un archivo", 90
    text = (getattr(msg, "text", "") or "").casefold()
    if any(x in text for x in ("mis jugadas", "mis premios", "resultados y ganadores")):
        return "👀 Está consultando sus jugadas, premios o resultados", ACTIVITY_IDLE_SECONDS
    if any(x in text for x in ("seleccionar números", "selecciona los números")):
        return "👀 Está seleccionando números", 90
    if any(x in text for x in ("llave", "pago", "pix")):
        return "👀 Está gestionando la llave o el pago", 90
    return "👀 Está interactuando con el bot", ACTIVITY_IDLE_SECONDS


def build_activity_report():
    """Devuelve un resumen de una sola línea, sin nombres ni mensajes por usuario."""
    now = now_utc().isoformat()
    with db() as con:
        row = con.execute(
            "SELECT COUNT(*) AS total, "
            "SUM(CASE WHEN lower(COALESCE(pending_label,'')) LIKE '%soporte%' "
            "OR lower(COALESCE(pending_label,'')) LIKE '%ayuda%' THEN 1 ELSE 0 END) AS support "
            "FROM user_activity WHERE activity_until>?", (now,)
        ).fetchone()
    total = int(row["total"] or 0) if row else 0
    support = int(row["support"] or 0) if row else 0
    if total <= 0:
        return ""
    user_word = "usuario" if total == 1 else "usuarios"
    line = f"👀 {total} {user_word} interactuando con el bot"
    if support:
        line += f" · 🆘 {support} en soporte"
    return line

async def record_user_activity(update, action, label=None, duration=60):
    user = getattr(update, "effective_user", None)
    if not user:
        return
    try:
        now = now_utc()
        until = (now + timedelta(seconds=int(duration))).isoformat()
        with db() as con:
            con.execute(
                "INSERT INTO user_activity(user_id,first_name,username,last_action,last_seen,pending_label,activity_until) VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(user_id) DO UPDATE SET first_name=excluded.first_name,username=excluded.username,last_action=excluded.last_action,last_seen=excluded.last_seen,pending_label=excluded.pending_label,activity_until=excluded.activity_until",
                (int(user.id), user.first_name or "", user.username or "", str(action)[:120], now.isoformat(), label or "👀 Está navegando por las opciones del bot", until)
            )
    except sqlite3.OperationalError as exc:
        if "not authorized" not in str(exc).lower():
            log.debug("No se pudo registrar actividad del usuario %s: %s", user.id, exc)


async def refresh_admin_activity_message(bot, force_reposition=False):
    """Mantiene un único aviso; opcionalmente lo recoloca al final del chat admin."""
    try:
        with db() as con:
            rows = dict(con.execute(
                "SELECT setting_key,setting_value FROM bot_settings "
                "WHERE setting_key IN ('live_activity_chat_id','live_activity_message_id')"
            ).fetchall())
        chat_id = int(rows.get('live_activity_chat_id') or ADMIN_ID)
        message_id = rows.get('live_activity_message_id')
        report = build_activity_report()

        if not report:
            if message_id:
                try:
                    await bot.delete_message(chat_id=chat_id, message_id=int(message_id))
                except Exception as exc:
                    if "message to delete not found" not in str(exc).lower() and "message_id_invalid" not in str(exc).lower():
                        log.debug("No se pudo retirar el aviso de actividad: %s", exc)
                with db() as con:
                    con.execute("DELETE FROM bot_settings WHERE setting_key IN ('live_activity_chat_id','live_activity_message_id')")
            return

        # Telegram no permite fijar una burbuja flotante en el borde inferior del chat.
        # Si el administrador acaba de usar un botón, recolocamos el aviso: borramos
        # el anterior y publicamos el mismo resumen de una sola línea al final del chat.
        # Así nunca se acumulan avisos y siempre queda visible debajo de la acción admin.
        if message_id and force_reposition:
            try:
                await bot.delete_message(chat_id=chat_id, message_id=int(message_id))
            except Exception as exc:
                log.debug("No se pudo recolocar el aviso anterior de actividad: %s", exc)
            with db() as con:
                con.execute("DELETE FROM bot_settings WHERE setting_key='live_activity_message_id'")
            message_id = None

        if message_id:
            try:
                await bot.edit_message_text(
                    chat_id=chat_id, message_id=int(message_id), text=report,
                    parse_mode="HTML", reply_markup=None, disable_web_page_preview=True
                )
                return
            except Exception as exc:
                if "message is not modified" in str(exc).lower():
                    return
                log.debug("El aviso anterior ya no se puede editar; se creará otro: %s", exc)
                with db() as con:
                    con.execute("DELETE FROM bot_settings WHERE setting_key='live_activity_message_id'")

        sent = await bot.send_message(
            chat_id=ADMIN_ID, text=report, parse_mode="HTML", disable_web_page_preview=True
        )
        with db() as con:
            con.execute(
                "INSERT INTO bot_settings(setting_key,setting_value) VALUES('live_activity_chat_id',?) "
                "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value", (str(sent.chat_id),)
            )
            con.execute(
                "INSERT INTO bot_settings(setting_key,setting_value) VALUES('live_activity_message_id',?) "
                "ON CONFLICT(setting_key) DO UPDATE SET setting_value=excluded.setting_value", (str(sent.message_id),)
            )
    except Exception as exc:
        log.debug("No se pudo actualizar el aviso automático de actividad: %s", exc)

async def refresh_activity_after_admin_update(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Tras cualquier acción privada del admin, deja el aviso al final del chat."""
    user = getattr(update, "effective_user", None)
    chat = getattr(update, "effective_chat", None)
    if user and is_admin(user.id) and chat and chat.type == "private":
        await refresh_admin_activity_message(context.bot, force_reposition=True)


async def live_activity_refresh_loop(bot):
    """Mantiene el aviso único independientemente de la navegación del administrador."""
    while True:
        try:
            await refresh_admin_activity_message(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Falló el ciclo de actualización de actividad en vivo")
        await asyncio.sleep(3)


async def send_status_announcement(app, operational=False):
    image_path = Path(OPERATIONAL_IMAGE if operational else MAINTENANCE_IMAGE)
    if not image_path.is_file():
        raise FileNotFoundError(f"No se encontró la imagen de aviso: {image_path}")
    with db() as con:
        user_ids = [int(r[0]) for r in con.execute("SELECT user_id FROM bot_users ORDER BY user_id").fetchall()]
    sent = failed = 0
    for uid in user_ids:
        try:
            with image_path.open("rb") as fh:
                await app.bot.send_photo(chat_id=uid, photo=fh)
            sent += 1
        except Exception as exc:
            failed += 1
            log.info("Aviso no entregado al usuario %s: %s", uid, exc)
        await asyncio.sleep(0.04)
    for target in (CHANNEL_CHAT_ID, COMMUNITY_GROUP_ID):
        if not target:
            continue
        try:
            with image_path.open("rb") as fh:
                await app.bot.send_photo(chat_id=target, photo=fh)
        except Exception:
            log.exception("No se pudo enviar el aviso al destino público %s", target)
    return sent, failed


async def render_restart_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Reinicia únicamente el servicio configurado, usando la API oficial de Render."""
    q = update.callback_query
    if not q or not is_admin(q.from_user.id) or q.message.chat.type != "private":
        if q:
            await q.answer("No autorizado.", show_alert=True)
        return
    if q.data == "render:restart:cancel":
        await q.answer("Reinicio cancelado.")
        await q.edit_message_text("Reinicio de Render cancelado. El servicio no fue reiniciado.")
        return
    if not RENDER_API_KEY:
        await q.answer("Falta configurar RENDER_API_KEY en Render.", show_alert=True)
        await q.edit_message_text(
            "❌ No puedo reiniciar Render todavía.\n\n"
            "Configura la variable privada RENDER_API_KEY en Environment del servicio. "
            "Créala desde Render → Account Settings → API Keys y dale permiso Services: Write."
        )
        return
    if not RENDER_TARGET_SERVICE_ID:
        await q.answer("No se encontró el ID del servicio.", show_alert=True)
        await q.edit_message_text(
            "❌ Falta el ID del servicio. Configura RENDER_TARGET_SERVICE_ID en Render "
            "con el identificador que aparece en la URL del servicio (srv-...)."
        )
        return
    await q.answer("Enviando solicitud de reinicio a Render…")
    await q.edit_message_text("🔄 Solicitud de reinicio enviada. Render está reiniciando el servicio.\n\nSi hay una restauración preparada, se aplicará automáticamente durante el arranque.")
    url = f"https://api.render.com/v1/services/{RENDER_TARGET_SERVICE_ID}/restart"
    headers = {"Authorization": f"Bearer {RENDER_API_KEY}", "Accept": "application/json"}
    try:
        timeout = aiohttp.ClientTimeout(total=25)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(url, headers=headers) as response:
                body = await response.text()
                if response.status not in (200, 202):
                    safe_body = body[:700] if body else "Sin detalles de Render."
                    log.error("Render rechazó reinicio (HTTP %s): %s", response.status, safe_body)
                    await context.bot.send_message(
                        chat_id=ADMIN_ID,
                        text=f"❌ Render no aceptó el reinicio (HTTP {response.status}).\n{safe_body}\n\nComprueba que la API key tenga permiso Services: Write y que el ID del servicio sea correcto."
                    )
                    return
                log.warning("Render aceptó solicitud de reinicio del servicio %s", RENDER_TARGET_SERVICE_ID)
    except asyncio.TimeoutError:
        log.exception("Tiempo de espera agotado al solicitar reinicio a Render")
        await context.bot.send_message(chat_id=ADMIN_ID, text="⚠️ Se agotó el tiempo de espera al contactar con Render. Comprueba el estado del servicio en el panel antes de volver a intentarlo.")
    except Exception as exc:
        log.exception("No se pudo solicitar reinicio a Render")
        await context.bot.send_message(chat_id=ADMIN_ID, text=f"❌ No se pudo solicitar el reinicio: {type(exc).__name__}: {exc}")


async def maintenance_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    q = update.callback_query
    if not is_admin(q.from_user.id) or q.message.chat.type != "private":
        await q.answer("No autorizado", show_alert=True)
        return
    if q.data == "maintenance:cancel":
        await q.answer("Cancelado")
        await q.edit_message_text("Entrada en mantenimiento cancelada. El servicio sigue funcionando.")
        return
    await q.answer()
    global MAINTENANCE_ACTIVE, BACKUP_IN_PROGRESS
    token = _maintenance_write_scope()
    try:
        with db() as con:
            con.execute("INSERT INTO bot_settings(setting_key,setting_value) VALUES('maintenance_mode','1') ON CONFLICT(setting_key) DO UPDATE SET setting_value='1'")
            con.execute("INSERT INTO audit_log(admin_id,action,details,created_at) VALUES(?,?,?,?)", (q.from_user.id,"maintenance_on","Mantenimiento activado",iso_now()))
    finally:
        _MAINTENANCE_WRITE_ALLOWED.reset(token)
    MAINTENANCE_ACTIVE = True
    await q.edit_message_text("🛠️ Mantenimiento activado. Bloqueando nuevas escrituras y enviando avisos...")
    try:
        sent, failed = await send_status_announcement(context.application, operational=False)
        await asyncio.sleep(1.0)
        BACKUP_IN_PROGRESS += 1
        try:
            backup_path = create_database_backup()
        finally:
            BACKUP_IN_PROGRESS = max(0, BACKUP_IN_PROGRESS - 1)
        with backup_path.open("rb") as fh:
            await context.bot.send_document(chat_id=ADMIN_ID, document=InputFile(fh, filename=backup_path.name), caption="💾 RESPALDO DE MANTENIMIENTO · SQLite completo e idéntico en contenido al respaldo manual y al automático.")
        await context.bot.send_message(chat_id=ADMIN_ID, text=f"Avisos privados enviados: {sent}. Fallidos: {failed}.\nRespaldo completo creado: {backup_path.name}\nEl bot permanece en mantenimiento hasta una restauración validada y reinicio del servicio.")
    except Exception:
        log.exception("Error durante aviso/respaldo de mantenimiento; el modo mantenimiento permanece activo")
        await context.bot.send_message(chat_id=ADMIN_ID, text="⚠️ Hubo un error al enviar avisos o crear el respaldo. El bot permanece en mantenimiento; revisa los registros antes de continuar.")


def apply_pending_restore_before_startup():
    """Aplica un SQLite staged antes de abrir conexiones normales; requiere reinicio Render."""
    global RESTORE_APPLIED_ON_STARTUP
    staged = Path(PENDING_RESTORE_PATH)
    marker = Path(str(PENDING_RESTORE_PATH) + ".ready")
    if not staged.is_file() or not marker.is_file():
        return
    protection = None
    try:
        metadata = json.loads(marker.read_text(encoding="utf-8"))
        current = Path(DB_PATH).expanduser()
        current.parent.mkdir(parents=True, exist_ok=True)
        if current.is_file() and current.stat().st_size:
            protection = Path(BACKUP_DIR).expanduser() / f"rifas_pre_restore_{datetime.now().strftime('%Y%m%d_%H%M%S')}.sqlite3"
            protection.parent.mkdir(parents=True, exist_ok=True)
            src = sqlite3.connect(str(current), timeout=60)
            dst = sqlite3.connect(str(protection), timeout=60)
            try:
                src.backup(dst)
                dst.commit()
            finally:
                dst.close(); src.close()
        # Mantiene bloqueadas las operaciones durante el arranque posterior a la restauración.
        staged_conn = sqlite3.connect(str(staged), timeout=30)
        try:
            staged_conn.execute("INSERT INTO bot_settings(setting_key,setting_value) VALUES('maintenance_mode','1') ON CONFLICT(setting_key) DO UPDATE SET setting_value='1'")
            staged_conn.commit()
            if staged_conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("El respaldo preparado no superó integrity_check")
        finally:
            staged_conn.close()
        for suffix in ("-wal", "-shm"):
            Path(str(current) + suffix).unlink(missing_ok=True)
        replacement = Path(str(current) + ".incoming")
        shutil.copy2(staged, replacement)
        os.replace(replacement, current)
        check = sqlite3.connect(f"file:{current}?mode=ro", uri=True, timeout=30)
        try:
            if check.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("La base instalada no superó integrity_check")
        finally:
            check.close()
        staged.unlink(missing_ok=True); marker.unlink(missing_ok=True)
        RESTORE_APPLIED_ON_STARTUP = True
        log.warning("Respaldo SQLite restaurado al iniciar. Protección previa: %s. Origen: %s", protection, metadata.get("source_filename"))
    except Exception:
        log.exception("Falló la restauración durante el arranque; se intenta conservar/restaurar la copia de protección")
        if protection and protection.is_file():
            shutil.copy2(protection, DB_PATH)
        raise


def channel_join_keyboard():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 Unirme al canal", url=CHANNEL_JOIN_URL)],
        [InlineKeyboardButton("💬 Unirme al grupo", url=COMMUNITY_GROUP_JOIN_URL)],
        [InlineKeyboardButton("✅ Ya me uní a ambos · Verificar", callback_data="channel:check")]
    ])


async def group_id_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Permite al administrador obtener el ID numérico del grupo desde el propio grupo."""
    if not update.effective_user or not is_admin(update.effective_user.id):
        await update.effective_message.reply_text("⛔ Solo el administrador puede consultar este dato.")
        return
    chat = update.effective_chat
    if not chat or chat.type not in {"group", "supergroup"}:
        await update.effective_message.reply_text(
            "Añade el bot al grupo comunitario, conviértelo en administrador y ejecuta /id_grupo dentro de ese grupo."
        )
        return
    try:
        bot_member = await context.bot.get_chat_member(chat.id, context.bot.id)
        if bot_member.status not in {"administrator", "creator"}:
            await update.effective_message.reply_text(
                f"El grupo se detectó (ID {chat.id}), pero el bot todavía no es administrador. "
                "Promuévelo a administrador y vuelve a ejecutar /id_grupo."
            )
            return
        await update.effective_message.reply_text(
            f"🆔 ID del grupo: <code>{chat.id}</code>\n"
            f"Nombre: {html.escape(chat.title or 'Grupo')}\n"
            f"Estado del bot: {html.escape(bot_member.status)}\n\n"
            "Copia ese ID en Render como variable COMMUNITY_GROUP_ID. Mantén COMMUNITY_GROUP_JOIN_URL con el enlace de invitación.",
            parse_mode="HTML"
        )
    except Exception as exc:
        log.exception("No se pudo consultar el grupo comunitario")
        await update.effective_message.reply_text(f"No pude consultar el grupo: {type(exc).__name__}: {exc}. Añade el bot como administrador e inténtalo otra vez.")

def eligible_user_count():
    """Total de miembros del canal informado por Telegram; BD solo como respaldo inicial."""
    return int(CHANNEL_MEMBER_COUNT) if CHANNEL_MEMBER_COUNT is not None else 0


async def start_web_server():
    async def health(_request):
        return web.Response(text="Bot de rifas activo")
    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", PORT)
    await site.start()
    log.info("Servidor web activo en puerto %s", PORT)


async def main():
    if not BOT_TOKEN or not ADMIN_ID:
        raise RuntimeError("Configura TELEGRAM_TOKEN y ADMIN_TELEGRAM_ID en las variables de entorno.")
    apply_pending_restore_before_startup()
    migrate_legacy_database_if_needed()
    init_db()
    maintenance_is_active()
    resolved_db_path = Path(DB_PATH).expanduser().resolve()
    log.info("Base SQLite activa: %s", resolved_db_path)
    if _IS_RENDER and not str(resolved_db_path).startswith("/var/data/"):
        log.warning(
            "DB_PATH no apunta a /var/data. En Render configura un Persistent Disk "
            "montado en /var/data y DB_PATH=/var/data/rifas.sqlite3 para conservar "
            "usuarios, listas y pagos entre despliegues."
        )
    if not CHANNEL_CHAT_ID:
        log.warning("CHANNEL_CHAT_ID no configurado: publicaciones públicas de jugadas/ganador/comprobante desactivadas.")
    if not COMMUNITY_GROUP_ID:
        log.warning("COMMUNITY_GROUP_ID no configurado: el acceso de participantes permanecerá pendiente hasta configurar el ID del grupo comunitario.")
    await start_web_server()

    global user_client
    if TELETHON_API_ID and TELETHON_API_HASH and TELETHON_SESSION:
        try:
            from telethon import TelegramClient
            from telethon.sessions import StringSession
            user_client = TelegramClient(
                StringSession(TELETHON_SESSION),
                int(TELETHON_API_ID), TELETHON_API_HASH
            )
            await user_client.start()
            log.info("Cuenta dedicada conectada.")
        except Exception:
            user_client = None
            log.exception("No se pudo iniciar la cuenta dedicada; los DMs privados quedarán pendientes.")
    else:
        log.warning("Telethon no configurado: no se enviarán mensajes privados desde la cuenta dedicada.")

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .post_init(post_init)
        .build()
    )
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("listas", lists_cmd))
    app.add_handler(CommandHandler("diagnostico", diagnostic_cmd))
    app.add_handler(CommandHandler("diagnostico_canal", channel_diagnostic_cmd))
    app.add_handler(CommandHandler("id_grupo", group_id_cmd))
    app.add_handler(CommandHandler("admin", admin_cmd))
    app.add_error_handler(telegram_error_handler)
    # Grupo -1: captura cada actualización privada antes de que un handler específico
    # la procese. La actividad del usuario queda desacoplada del panel del administrador.
    app.add_handler(TypeHandler(Update, track_user_activity_update), group=-1)
    app.add_handler(CommandHandler("nueva", new_raffle_cmd))
    app.add_handler(CommandHandler("ganador", winner_cmd))
    app.add_handler(CommandHandler("pick3", pick3_cmd))
    app.add_handler(MessageHandler(filters.StatusUpdate.NEW_CHAT_MEMBERS, welcome_new_members))
    app.add_handler(ChatMemberHandler(welcome_channel_member, ChatMemberHandler.CHAT_MEMBER))
    app.add_handler(CallbackQueryHandler(restore_callback, pattern=r"^restore:"))
    app.add_handler(CallbackQueryHandler(maintenance_callback, pattern=r"^maintenance:"))
    app.add_handler(CallbackQueryHandler(render_restart_callback, pattern=r"^render:restart:"))
    app.add_handler(CallbackQueryHandler(callback_handler))
    app.add_handler(MessageHandler(filters.PHOTO & filters.ChatType.PRIVATE, prize_receipt_photo_handler))
    app.add_handler(MessageHandler(filters.Document.ALL, document_handler))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, message_handler))
    # Grupo 1: después de procesar cualquier botón o mensaje del administrador,
    # recoloca el único aviso de actividad al final del chat sin dejar copias.
    app.add_handler(TypeHandler(Update, refresh_activity_after_admin_update), group=1)
    try:
        await app.initialize()
        me = await app.bot.get_me()
        log.info("Conectado a Telegram como @%s (ID %s)", me.username, me.id)
        # Elimina un webhook anterior: getUpdates (polling) no funciona mientras haya uno activo.
        webhook = await app.bot.get_webhook_info()
        if webhook.url:
            log.warning("Había un webhook configurado (%s); se eliminará para activar polling.", webhook.url)
            await app.bot.delete_webhook(drop_pending_updates=False)
        await app.start()
        # post_init no se ejecuta al usar initialize/start manualmente.
        await post_init(app)
        # Consulta el total real del canal directamente a Telegram en cada reinicio.
        startup_registered = await refresh_channel_member_count(app.bot)
        if startup_registered is None:
            log.error("No se pudo obtener el contador del canal al arrancar; se conserva el respaldo local.")
        # Mantiene el contador actualizado aunque no entren ni salgan usuarios.
        asyncio.create_task(channel_member_count_monitor(app.bot))
        asyncio.create_task(live_activity_refresh_loop(app.bot))
        startup_context = type("Context", (), {"bot": app.bot})()
        await update_admin_counter(startup_context)
        await update_user_counters(startup_context)
        if app.updater is None:
            raise RuntimeError("Application no tiene Updater; no se puede iniciar polling.")
        await app.updater.start_polling(
            drop_pending_updates=False,
            bootstrap_retries=5,
            allowed_updates=Update.ALL_TYPES,
        )
        log.info("POLLING ACTIVO: el bot ya está escuchando mensajes y comandos.")
        await asyncio.Event().wait()
    except Exception:
        log.exception("Error fatal al iniciar o mantener el bot de Telegram")
        raise
    finally:
        if app.updater and app.updater.running:
            await app.updater.stop()
        if app.running:
            await app.stop()
        await app.shutdown()
        if user_client:
            await user_client.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
