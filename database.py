import sqlite3
import hashlib
import secrets

from contextlib import contextmanager
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

DB_NAME = "manager_bot.db"


@contextmanager
def get_connection():
    """Создаёт безопасное подключение к SQLite."""

    connection = sqlite3.connect(DB_NAME, timeout=10)
    connection.row_factory = sqlite3.Row

    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA journal_mode = WAL")

    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def init_db():
    """Создаёт таблицы и индексы."""

    with get_connection() as conn:

        conn.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                telegram_id INTEGER UNIQUE NOT NULL,
                username TEXT,
                first_name TEXT,
                role TEXT NOT NULL DEFAULT 'user'
                    CHECK(role IN ('admin', 'user')),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK(status IN (
                        'pending',
                        'awaiting_pin',
                        'active',
                        'blocked'
                    )),
                pin_hash TEXT,
                pin_salt TEXT,
                created_at TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS incomes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                service TEXT NOT NULL,
                created_at TEXT NOT NULL,

                FOREIGN KEY (user_id)
                    REFERENCES users(id)
                    ON DELETE RESTRICT
            )
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_incomes_user_date
            ON incomes(user_id, created_at)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_users_status
            ON users(status)
        """)

def migrate_income_service_constraint():

    with get_connection() as conn:

        schema = conn.execute("""
            SELECT sql
            FROM sqlite_master
            WHERE type = 'table' AND name = 'incomes'
        """).fetchone()

        if not schema:
            return

        normalized = "".join(schema["sql"].lower().split())

        if "check(length(trim(service))>0)" not in normalized:
            return

        conn.execute("""
            CREATE TABLE incomes_new (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK(amount > 0),
                service TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (user_id)
                    REFERENCES users(id)
                    ON DELETE RESTRICT
            )
        """)

        conn.execute("""
            INSERT INTO incomes_new (
                id, user_id, amount, service, created_at
            )
            SELECT id, user_id, amount, service, created_at
            FROM incomes
        """)

        conn.execute("DROP TABLE incomes")

        conn.execute("""
            ALTER TABLE incomes_new RENAME TO incomes
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_incomes_user_date
            ON incomes(user_id, created_at)
        """)


def get_current_time():
    """Возвращает текущее время в UTC."""

    return datetime.now(timezone.utc).isoformat(
        timespec="seconds"
    )


def ensure_admin(telegram_id, first_name=None, username=None):
    """Создаёт или обновляет администратора."""

    with get_connection() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO users (
                telegram_id,
                username,
                first_name,
                role,
                status,
                created_at
            )
            VALUES (?, ?, ?, 'admin', 'active', ?)
        """, (
            telegram_id,
            username,
            first_name,
            get_current_time()
        ))

        conn.execute("""
            UPDATE users
            SET username = ?,
                first_name = ?,
                status = 'active'
            WHERE telegram_id = ? AND role = 'admin'
        """, (username, first_name, telegram_id))


def get_user_by_telegram_id(telegram_id):
    """Находит пользователя по Telegram ID."""

    with get_connection() as conn:

        user = conn.execute("""
            SELECT *
            FROM users
            WHERE telegram_id = ?
        """, (telegram_id,)).fetchone()

        return dict(user) if user else None


def register_user(telegram_id, first_name=None, username=None):
    """Автоматически регистрирует нового пользователя."""

    with get_connection() as conn:
        cursor = conn.execute("""
            INSERT OR IGNORE INTO users (
                telegram_id,
                username,
                first_name,
                role,
                status,
                created_at
            )
            VALUES (?, ?, ?, 'user', 'active', ?)
        """, (
            telegram_id,
            username,
            first_name,
            get_current_time()
        ))

        # Обновляем данные уже зарегистрированного пользователя.
        # Старые заявки тоже автоматически активируются.
        conn.execute("""
            UPDATE users
            SET username = ?,
                first_name = ?,
                status = CASE
                    WHEN status IN ('pending', 'awaiting_pin')
                    THEN 'active'
                    ELSE status
                END
            WHERE telegram_id = ?
        """, (username, first_name, telegram_id))

        user = conn.execute("""
            SELECT *
            FROM users
            WHERE telegram_id = ?
        """, (telegram_id,)).fetchone()

        return dict(user), cursor.rowcount == 1


def approve_user(user_id):
    """Одобряет регистрацию пользователя."""

    with get_connection() as conn:

        cursor = conn.execute("""
            UPDATE users
            SET status = 'awaiting_pin'
            WHERE id = ?
              AND role = 'user'
              AND status = 'pending'
        """, (user_id,))

        return cursor.rowcount == 1


def hash_pin(pin):
    """Создаёт соль и хеш PIN-кода."""

    salt = secrets.token_hex(16)

    pin_hash = hashlib.pbkdf2_hmac(
        "sha256",
        pin.encode("utf-8"),
        salt.encode("utf-8"),
        528_000
    ).hex()

    return pin_hash, salt


def verify_pin(pin, pin_hash, pin_salt):
    """Проверяет введённый PIN-код."""

    if not pin_hash or not pin_salt:
        return False

    calculated_hash = hashlib.pbkdf2_hmac(
        "sha256",
        pin.encode("utf-8"),
        pin_salt.encode("utf-8"),
        528_000
    ).hex()

    return secrets.compare_digest(
        calculated_hash,
        pin_hash
    )


def set_user_pin(user_id, pin):
    """Сохраняет хеш PIN-кода пользователя."""

    if not pin.isdigit() or len(pin) != 4:
        raise ValueError("PIN должен состоять из 4 цифр")

    pin_hash, pin_salt = hash_pin(pin)

    with get_connection() as conn:

        cursor = conn.execute("""
            UPDATE users
            SET pin_hash = ?,
                pin_salt = ?,
                status = 'active'
            WHERE id = ?
              AND status = 'awaiting_pin'
        """, (pin_hash, pin_salt, user_id))

        return cursor.rowcount == 1

def add_income(user_id, amount, service, created_at=None):
    """Добавляет доход пользователя."""

    if not isinstance(amount, int) or amount <= 0:
        raise ValueError("Некорректная сумма")

    service = service.strip()

    if created_at is None:
        created_at = datetime.now(
            ZoneInfo("Europe/Moscow")
        ).isoformat(timespec="seconds")

    with get_connection() as conn:

        cursor = conn.execute("""
            INSERT INTO incomes (
                user_id,
                amount,
                service,
                created_at
            )
            SELECT id, ?, ?, ?
            FROM users
            WHERE id = ?
              AND status = 'active'
        """, (
            amount,
            service,
            created_at,
            user_id
        ))

        if cursor.rowcount != 1:
            raise ValueError("Пользователь не найден или заблокирован")

        return cursor.lastrowid


def get_user_total_income(user_id, period=""):
    """Возвращает доход за всё время, месяц или день."""
    with get_connection() as conn:
        result = conn.execute("""
            SELECT COALESCE(SUM(amount), 0) AS total
            FROM incomes
            WHERE user_id = :user_id
              AND substr(created_at, 1, length(:period)) = :period
        """, {"user_id": user_id, "period": period}).fetchone()

        return result["total"]

def get_user_income_periods(user_id, month=""):
    """Возвращает месяцы с доходами или дни с доходами за указанный месяц."""
    with get_connection() as conn:
        rows = conn.execute("""
            SELECT DISTINCT substr(created_at, 1, :date_length) AS period
            FROM incomes
            WHERE user_id = :user_id
              AND substr(created_at, 1, length(:month)) = :month
            ORDER BY period DESC
        """, {
            "user_id": user_id,
            "month": month,
            "date_length": 10 if month else 7,
        }).fetchall()

        return [row["period"] for row in rows]

def get_income_statistics(user_id, start_date, end_date, by_month=False):
    """Получает суммы доходов по дням или месяцам."""

    date_length = 7 if by_month else 10

    with get_connection() as conn:

        rows = conn.execute("""
            SELECT
                substr(created_at, 1, ?) AS period,
                SUM(amount) AS total
            FROM incomes
            WHERE user_id = ?
              AND created_at >= ?
              AND created_at < ?
            GROUP BY period
            ORDER BY period
        """, (
            date_length,
            user_id,
            start_date.isoformat(),
            end_date.isoformat()
        )).fetchall()

        return {
            row["period"]: row["total"]
            for row in rows
        }


def get_income_history(user_id):
    """Получает историю доходов пользователя."""

    with get_connection() as conn:

        rows = conn.execute("""
            SELECT
                amount,
                service,
                created_at
            FROM incomes
            WHERE user_id = ?
            ORDER BY created_at DESC, id DESC
        """, (user_id,)).fetchall()

        return [dict(row) for row in rows]
