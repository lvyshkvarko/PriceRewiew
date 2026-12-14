import sqlite3
from datetime import datetime, timedelta, timezone

CHECK_INTERVAL = 2 * 60 * 60
SIGNAL_WINDOW = 30 * 24 * 60 * 60
GRAPH_DAYS = 90
GRAPH_WINDOW = GRAPH_DAYS * 24 * 60 * 60
MAX_PRODUCTS = 50
FREE_SLOTS = 15  # products a user of the public bot tracks for free
TRACKING_DAYS = 30  # a product of the public bot is tracked this long unless the user renews it
TRACKING_PERIOD = TRACKING_DAYS * 24 * 60 * 60
RENEW_WINDOW = 3 * 24 * 60 * 60  # the reminder comes and renewal opens this long before the end
MOSCOW = timezone(timedelta(hours=3))
PRICE_KINDS = ("regular", "wallet")
DISPLAY_KINDS = (*PRICE_KINDS, "reported")


# Stores that publish a separate price for paying with their card, wallet or Pay service.
PAYMENT_PRICE_MARKETS = {"ozon", "wb", "yandex"}


def price_kinds(market):
    return PRICE_KINDS if market in PAYMENT_PRICE_MARKETS else ("regular",)


def price_label(market, kind):
    if kind == "reported":
        return "Цена WBCON"
    if market == "dns":
        return "Цена DNS"
    if market == "ozon":
        return "Без банковской скидки" if kind == "regular" else "С банковской скидкой Ozon"
    if market == "yandex":
        return "Без Яндекс Пэй" if kind == "regular" else "С Яндекс Пэй"
    return "Без WB Кошелька" if kind == "regular" else "С WB Кошельком"


def money(cents):
    rubles, kopecks = divmod(cents, 100)
    amount = f"{rubles:,}".replace(",", " ")
    return f"{amount},{kopecks:02d} ₽" if kopecks else f"{amount} ₽"


def moment(timestamp, *, year=False):
    pattern = "%d.%m.%Y %H:%M МСК" if year else "%d.%m %H:%M МСК"
    return datetime.fromtimestamp(timestamp, MOSCOW).strftime(pattern)


def product_title(item):
    return item["title"] or f"Товар {item['sku']}"


def change_label(old, new):
    percent = f"{(new - old) * 100 / old:+.2f}".rstrip("0").rstrip(".").replace(".", ",")
    return f"{money(old)} → {money(new)} ({percent}%)"


def median_cents(values):
    ordered = sorted(values)
    return (ordered[len(ordered) // 2] + ordered[(len(ordered) - 1) // 2]) // 2


class Tracker:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA journal_mode = WAL;
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                market TEXT NOT NULL, sku TEXT NOT NULL, url TEXT NOT NULL, title TEXT,
                target INTEGER, state TEXT NOT NULL DEFAULT 'waiting', error TEXT, basis TEXT,
                signal TEXT, signal_note TEXT, last_attempt INTEGER, next_check INTEGER NOT NULL,
                UNIQUE (market, sku)
            );
            CREATE TABLE IF NOT EXISTS samples (
                id INTEGER PRIMARY KEY, product INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                stamp INTEGER NOT NULL, cents INTEGER NOT NULL, basis TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS sample_history ON samples (product, basis, stamp, id);
            CREATE TABLE IF NOT EXISTS outbox (
                id INTEGER PRIMARY KEY, product INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
                message TEXT NOT NULL, stamp INTEGER NOT NULL
            );
        """)
        self.migrate_price_kinds()
        self.migrate_notifications()
        self.migrate_reported_price()
        self.migrate_product_photos()
        self.migrate_first_cards()
        self.migrate_chats()
        self.migrate_admin_alerts()
        self.migrate_users_and_feedback()
        self.migrate_slots()
        self.migrate_expiry()
        self.migrate_consent()

    def migrate_price_kinds(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 1:
            return
        self.db.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE products ADD COLUMN regular_current INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE products ADD COLUMN wallet_current INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE products ADD COLUMN wallet_signal TEXT;
            ALTER TABLE products ADD COLUMN wallet_signal_note TEXT;
            ALTER TABLE samples ADD COLUMN kind TEXT NOT NULL DEFAULT 'regular';
            UPDATE samples SET kind = 'unclassified' WHERE basis = 'wb:storefront';
            UPDATE products SET state = 'waiting', basis = NULL, signal = NULL, signal_note = NULL,
                next_check = 0 WHERE basis = 'wb:storefront';
            UPDATE products SET regular_current = 1 WHERE state = 'ok';
            DROP INDEX IF EXISTS sample_history;
            CREATE INDEX sample_history ON samples (product, kind, basis, stamp, id);
            CREATE INDEX IF NOT EXISTS last_price_by_kind ON samples (product, kind, id);
            PRAGMA user_version = 1;
            COMMIT;
        """)

    def close(self):
        self.db.close()

    def migrate_notifications(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 2:
            return
        self.db.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE products ADD COLUMN notifications_enabled INTEGER NOT NULL DEFAULT 1;
            UPDATE products SET next_check = 0 WHERE title IS NULL AND state = 'error';
            PRAGMA user_version = 2;
            COMMIT;
        """)

    def migrate_reported_price(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 3:
            return
        self.db.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE products ADD COLUMN reported_current INTEGER NOT NULL DEFAULT 0;
            PRAGMA user_version = 3;
            COMMIT;
        """)

    def migrate_product_photos(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 4:
            return
        self.db.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE products ADD COLUMN photo_url TEXT;
            ALTER TABLE products ADD COLUMN photo_file_id TEXT;
            PRAGMA user_version = 4;
            COMMIT;
        """)

    def migrate_first_cards(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 5:
            return
        self.db.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE products ADD COLUMN first_card_message_id INTEGER;
            PRAGMA user_version = 5;
            COMMIT;
        """)

    def migrate_chats(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 6:
            return
        self.db.execute("PRAGMA foreign_keys = OFF")
        try:
            self.db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TABLE products_for_chats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    market TEXT NOT NULL, sku TEXT NOT NULL, url TEXT NOT NULL, title TEXT,
                    target INTEGER, state TEXT NOT NULL DEFAULT 'waiting', error TEXT, basis TEXT,
                    signal TEXT, signal_note TEXT, last_attempt INTEGER, next_check INTEGER NOT NULL,
                    regular_current INTEGER NOT NULL DEFAULT 0, wallet_current INTEGER NOT NULL DEFAULT 0,
                    wallet_signal TEXT, wallet_signal_note TEXT, notifications_enabled INTEGER NOT NULL DEFAULT 1,
                    reported_current INTEGER NOT NULL DEFAULT 0, photo_url TEXT, photo_file_id TEXT,
                    first_card_message_id INTEGER,
                    chat_id INTEGER NOT NULL,
                    first_card_retry_at INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (chat_id, market, sku)
                );
                INSERT INTO products_for_chats
                    (id, market, sku, url, title, target, state, error, basis, signal, signal_note, last_attempt, next_check,
                     regular_current, wallet_current, wallet_signal, wallet_signal_note, notifications_enabled,
                     reported_current, photo_url, photo_file_id, first_card_message_id, chat_id)
                    SELECT id, market, sku, COALESCE(url, CASE market
                             WHEN 'wb' THEN 'https://www.wildberries.ru/catalog/' || sku || '/detail.aspx'
                             WHEN 'ozon' THEN 'https://www.ozon.ru/product/' || sku || '/'
                             ELSE 'https://market.yandex.ru/card/' || sku
                           END),
                           title, target, state, error, basis, signal, signal_note, last_attempt, next_check,
                           regular_current, wallet_current, wallet_signal, wallet_signal_note, notifications_enabled,
                           reported_current, photo_url, photo_file_id, first_card_message_id,
                           COALESCE((SELECT CAST(value AS INTEGER) FROM settings WHERE key = 'owner'), 0)
                    FROM products;
                INSERT INTO sqlite_sequence(name, seq)
                    SELECT 'products_for_chats', 0
                    WHERE NOT EXISTS (SELECT 1 FROM sqlite_sequence WHERE name = 'products_for_chats');
                UPDATE sqlite_sequence
                    SET seq = MAX(seq, COALESCE((SELECT seq FROM sqlite_sequence WHERE name = 'products'), 0))
                    WHERE name = 'products_for_chats';
                DROP TABLE products;
                ALTER TABLE products_for_chats RENAME TO products;
                CREATE INDEX products_chat_order ON products (chat_id, id);
                CREATE INDEX products_due ON products (next_check, id);
                CREATE INDEX products_source_due ON products (market, sku, url, next_check);
                ALTER TABLE outbox ADD COLUMN retry_at INTEGER NOT NULL DEFAULT 0;
                PRAGMA user_version = 6;
            """)
            if self.db.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("Миграция не сохранила связи между товарами, ценами и уведомлениями")
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise
        finally:
            self.db.execute("PRAGMA foreign_keys = ON")

    def migrate_admin_alerts(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 7:
            return
        self.db.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE outbox ADD COLUMN admin_alert INTEGER NOT NULL DEFAULT 0;
            PRAGMA user_version = 7;
            COMMIT;
        """)

    def migrate_users_and_feedback(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 8:
            return
        self.db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE users (
                chat_id INTEGER PRIMARY KEY, username TEXT, name TEXT,
                first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, blocked INTEGER NOT NULL DEFAULT 0
            );
            INSERT INTO users (chat_id, first_seen, last_seen)
                SELECT DISTINCT chat_id, CAST(strftime('%s', 'now') AS INTEGER), CAST(strftime('%s', 'now') AS INTEGER)
                FROM products WHERE chat_id > 0;
            CREATE TABLE feedback (
                id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id INTEGER NOT NULL, text TEXT NOT NULL,
                stamp INTEGER NOT NULL, read INTEGER NOT NULL DEFAULT 0, reply TEXT, replied_at INTEGER
            );
            CREATE INDEX feedback_by_chat ON feedback (chat_id, stamp);
            PRAGMA user_version = 8;
            COMMIT;
        """)

    def migrate_slots(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 9:
            return
        self.db.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE users ADD COLUMN extra_slots INTEGER NOT NULL DEFAULT 0;
            ALTER TABLE users ADD COLUMN wants_slots_at INTEGER;
            PRAGMA user_version = 9;
            COMMIT;
        """)

    def migrate_expiry(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 10:
            return
        # Products added before the limit keep tracking without an end date (expires_at IS NULL).
        self.db.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE products ADD COLUMN expires_at INTEGER;
            ALTER TABLE products ADD COLUMN expiry_notice INTEGER NOT NULL DEFAULT 0;
            CREATE INDEX products_expiry ON products (expires_at, expiry_notice);
            PRAGMA user_version = 10;
            COMMIT;
        """)

    def migrate_consent(self):
        if self.db.execute("PRAGMA user_version").fetchone()[0] >= 11:
            return
        self.db.executescript("""
            BEGIN IMMEDIATE;
            ALTER TABLE users ADD COLUMN consent_at INTEGER;
            PRAGMA user_version = 11;
            COMMIT;
        """)

    def has_consent(self, chat_id):
        row = self.db.execute("SELECT consent_at FROM users WHERE chat_id = ?", (chat_id,)).fetchone()
        return bool(row and row["consent_at"])

    def give_consent(self, chat_id, now, *, username=None, name=None):
        with self.db:
            self.db.execute("""
                INSERT INTO users (chat_id, username, name, first_seen, last_seen, consent_at) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (chat_id) DO UPDATE SET consent_at = excluded.consent_at, last_seen = excluded.last_seen,
                    username = COALESCE(excluded.username, users.username), name = COALESCE(excluded.name, users.name)
            """, (chat_id, username, name, now, now, now))

    def delete_user_data(self, chat_id):
        """Withdrawal of consent: products (with their price history and queued messages), feedback, the user."""
        with self.db:
            products = self.db.execute("DELETE FROM products WHERE chat_id = ?", (chat_id,)).rowcount
            self.db.execute("DELETE FROM feedback WHERE chat_id = ?", (chat_id,))
            self.db.execute("DELETE FROM users WHERE chat_id = ?", (chat_id,))
        return products

    def expiry_due(self, now):
        """Products whose owners must hear about the end of tracking: 1 = reminder, 2 = paused."""
        return self.db.execute("""
            SELECT products.*, CASE WHEN expires_at <= ? THEN 2 ELSE 1 END AS notice
            FROM products WHERE expires_at IS NOT NULL AND chat_id > 0
              AND ((expires_at <= ? AND expiry_notice < 2) OR (expires_at - ? <= ? AND expiry_notice < 1))
            ORDER BY chat_id, expires_at, id
        """, (now, now, RENEW_WINDOW, now)).fetchall()

    def set_expiry_notice(self, product_ids, notice):
        with self.db:
            self.db.executemany("UPDATE products SET expiry_notice = MAX(expiry_notice, ?) WHERE id = ?",
                                [(notice, product_id) for product_id in product_ids])

    def renewable(self, chat_id, now):
        return self.db.execute("""
            SELECT * FROM products WHERE chat_id = ? AND expires_at IS NOT NULL AND expires_at - ? <= ?
            ORDER BY id DESC
        """, (chat_id, RENEW_WINDOW, now)).fetchall()

    def renew(self, product_id, now):
        """Extend tracking by TRACKING_DAYS; only inside the renewal window, so days cannot pile up."""
        with self.db:
            return self.db.execute("""
                UPDATE products SET expires_at = MAX(expires_at, ?) + ?, expiry_notice = 0,
                    next_check = CASE WHEN expires_at <= ? THEN ? ELSE next_check END
                WHERE id = ? AND expires_at IS NOT NULL AND expires_at - ? <= ?
            """, (now, TRACKING_PERIOD, now, now, product_id, RENEW_WINDOW, now)).rowcount > 0

    def slot_limit(self, chat_id):
        row = self.db.execute("SELECT extra_slots FROM users WHERE chat_id = ?", (chat_id,)).fetchone()
        return min(MAX_PRODUCTS, FREE_SLOTS + (row["extra_slots"] if row else 0))

    def set_extra_slots(self, chat_id, slots):
        with self.db:
            return self.db.execute("UPDATE users SET extra_slots = ? WHERE chat_id = ?",
                                   (max(0, min(slots, MAX_PRODUCTS - FREE_SLOTS)), chat_id)).rowcount > 0

    def want_slots(self, chat_id, now):
        with self.db:
            self.db.execute("UPDATE users SET wants_slots_at = ? WHERE chat_id = ?", (now, chat_id))

    # ----------------------------------------------------------------------------------------- users and feedback
    def touch_user(self, chat_id, now, *, username=None, name=None):
        with self.db:
            self.db.execute("""
                INSERT INTO users (chat_id, username, name, first_seen, last_seen) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (chat_id) DO UPDATE SET username = excluded.username,
                    name = COALESCE(excluded.name, users.name), last_seen = excluded.last_seen, blocked = 0
            """, (chat_id, username, name, now, now))

    def user(self, chat_id):
        return self.db.execute("SELECT * FROM users WHERE chat_id = ?", (chat_id,)).fetchone()

    def mark_blocked(self, chat_id):
        with self.db:
            self.db.execute("UPDATE users SET blocked = 1 WHERE chat_id = ?", (chat_id,))

    def users_page(self, offset, limit):
        return self.db.execute("""
            SELECT users.*, (SELECT COUNT(*) FROM products WHERE products.chat_id = users.chat_id) AS products
            FROM users ORDER BY last_seen DESC, chat_id LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()

    def users_count(self):
        return self.db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def add_feedback(self, chat_id, text, now):
        with self.db:
            return self.db.execute("INSERT INTO feedback (chat_id, text, stamp) VALUES (?, ?, ?)",
                                   (chat_id, text, now)).lastrowid

    def feedback_since(self, chat_id, since):
        return self.db.execute("SELECT COUNT(*) FROM feedback WHERE chat_id = ? AND stamp >= ?",
                               (chat_id, since)).fetchone()[0]

    def feedback(self, feedback_id):
        return self.db.execute("""
            SELECT feedback.*, users.username, users.name FROM feedback
            LEFT JOIN users ON users.chat_id = feedback.chat_id WHERE feedback.id = ?
        """, (feedback_id,)).fetchone()

    def feedback_page(self, offset, limit):
        return self.db.execute("""
            SELECT feedback.*, users.username, users.name FROM feedback
            LEFT JOIN users ON users.chat_id = feedback.chat_id ORDER BY feedback.id DESC LIMIT ? OFFSET ?
        """, (limit, offset)).fetchall()

    def feedback_count(self, *, unread=False):
        return self.db.execute("SELECT COUNT(*) FROM feedback WHERE ? = 0 OR read = 0", (unread,)).fetchone()[0]

    def mark_feedback_read(self, feedback_ids):
        with self.db:
            self.db.executemany("UPDATE feedback SET read = 1 WHERE id = ?", [(item,) for item in feedback_ids])

    def reply_feedback(self, feedback_id, text, now):
        with self.db:
            self.db.execute("UPDATE feedback SET reply = ?, replied_at = ?, read = 1 WHERE id = ?",
                            (text, now, feedback_id))

    def admin_stats(self, now):
        day, week, month = now - 24 * 3600, now - 7 * 24 * 3600, now - 30 * 24 * 3600
        users = self.db.execute("""
            SELECT COUNT(*) AS total,
                   COALESCE(SUM(blocked = 0 AND EXISTS (SELECT 1 FROM products WHERE products.chat_id = users.chat_id
                       AND (products.expires_at IS NULL OR products.expires_at > ?))), 0) AS active,
                   COALESCE(SUM(blocked = 0 AND last_seen >= ?), 0) AS seen_week,
                   COALESCE(SUM(blocked = 0 AND last_seen >= ?), 0) AS seen_month,
                   COALESCE(SUM(first_seen >= ?), 0) AS new_week,
                   COALESCE(SUM(blocked), 0) AS blocked,
                   COALESCE(SUM(wants_slots_at IS NOT NULL), 0) AS wants_slots,
                   COALESCE(SUM(extra_slots > 0), 0) AS with_extra_slots
            FROM users
        """, (now, week, month, week)).fetchone()
        products = self.db.execute("""
            SELECT COUNT(*) AS total_products, COUNT(DISTINCT market || ':' || sku) AS unique_products,
                   COALESCE(SUM(state = 'error'), 0) AS errors, COALESCE(SUM(last_attempt >= ?), 0) AS checked_day,
                   COALESCE(SUM(expires_at <= ?), 0) AS paused,
                   COALESCE(SUM(expires_at > ? AND expires_at - ? <= ?), 0) AS expiring
            FROM products WHERE chat_id > 0
        """, (day, now, now, RENEW_WINDOW, now)).fetchone()
        markets = dict(self.db.execute(
            "SELECT market, COUNT(*) FROM products WHERE chat_id > 0 GROUP BY market").fetchall())
        return {**dict(users), **dict(products), "markets": markets,
                "feedback": self.feedback_count(), "feedback_unread": self.feedback_count(unread=True)}

    def backup(self, path):
        target = sqlite3.connect(path)
        try:
            self.db.backup(target)
        finally:
            target.close()

    def get_setting(self, key):
        row = self.db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else None

    def set_setting(self, key, value):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, str(value)))

    def product(self, product_id, *, chat_id=None):
        return self.db.execute("SELECT * FROM products WHERE id = ? AND (? IS NULL OR chat_id = ?)",
                               (product_id, chat_id, chat_id)).fetchone()

    def assign_private_owner(self, chat_id):
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO settings VALUES ('owner', ?)", (str(chat_id),))
            self.db.execute("UPDATE products SET chat_id = ? WHERE chat_id = 0", (chat_id,))

    def cache_product_photo(self, product_id, file_id):
        with self.db:
            self.db.execute("UPDATE products SET photo_file_id = ? WHERE id = ?", (file_id, product_id))

    def add(self, product, now, title=None, *, send_first_card=False, chat_id=None, limit=MAX_PRODUCTS, lifetime=None):
        if chat_id is None:
            chat_id = int(self.get_setting("owner") or 0)
        with self.db:
            existing = self.db.execute("SELECT id FROM products WHERE chat_id = ? AND market = ? AND sku = ?",
                                       (chat_id, product.market, product.sku)).fetchone()
            if existing:
                return existing["id"], False
            if self.count(chat_id=chat_id) >= limit:
                return None, False
            # -1 ждёт ответа об добавлении, 0 означает отправку отдельным сообщением.
            message_id = -1 if send_first_card else None
            result = self.db.execute("""
                INSERT INTO products (market, sku, url, next_check, title, first_card_message_id, chat_id, expires_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (product.market, product.sku, product.url, now, title, message_id, chat_id,
                  now + lifetime if lifetime else None))
            return result.lastrowid, True

    def release_first_cards(self, product_ids, message_id=0):
        with self.db:
            self.db.executemany("UPDATE products SET first_card_message_id = ? WHERE id = ? AND first_card_message_id = -1",
                                ((message_id, product_id) for product_id in product_ids))

    def resume_first_cards(self):
        with self.db:
            self.db.execute("UPDATE products SET first_card_message_id = 0 WHERE first_card_message_id = -1")

    def next_first_card(self, timestamp=None, *, chat_id=None):
        return self.db.execute("""
            SELECT * FROM products WHERE last_attempt IS NOT NULL AND first_card_message_id >= 0
              AND (? IS NULL OR (chat_id > 0 AND first_card_retry_at <= ?))
              AND (? IS NULL OR chat_id = ?)
            ORDER BY id LIMIT 1
        """, (timestamp, timestamp, chat_id, chat_id)).fetchone()

    def first_card_sent(self, product_id):
        with self.db:
            self.db.execute("UPDATE products SET first_card_message_id = NULL WHERE id = ?", (product_id,))

    def defer_first_card(self, product_id, timestamp):
        with self.db:
            self.db.execute("UPDATE products SET first_card_retry_at = ? WHERE id = ?", (timestamp, product_id))

    def count(self, *, chat_id=None):
        return self.db.execute("SELECT COUNT(*) FROM products WHERE ? IS NULL OR chat_id = ?",
                               (chat_id, chat_id)).fetchone()[0]

    def page(self, offset, limit, *, chat_id=None):
        return self.db.execute("""
            SELECT * FROM products WHERE ? IS NULL OR chat_id = ? ORDER BY id DESC LIMIT ? OFFSET ?
        """, (chat_id, chat_id, limit, offset)).fetchall()

    def position(self, product_id, *, chat_id):
        return self.db.execute("SELECT COUNT(*) + 1 FROM products WHERE chat_id = ? AND id > ?",
                               (chat_id, product_id)).fetchone()[0]

    def neighbors(self, product_id, *, chat_id):
        return self.db.execute("""
            SELECT (SELECT MIN(id) FROM products WHERE chat_id = ? AND id > ?),
                   (SELECT MAX(id) FROM products WHERE chat_id = ? AND id < ?)
        """, (chat_id, product_id, chat_id, product_id)).fetchone()

    def due(self, now, *, owned=False, chat_id=None):
        return self.db.execute("""
            SELECT id FROM products WHERE next_check <= ? AND (? = 0 OR chat_id > 0)
              AND (? IS NULL OR chat_id = ?) AND (expires_at IS NULL OR expires_at > ?)
            ORDER BY next_check, id LIMIT 1
        """, (now, owned, chat_id, chat_id, now)).fetchone()

    def due_for_product(self, product, timestamp):
        return self.db.execute("""
            SELECT id, title FROM products
            WHERE market = ? AND sku = ? AND url = ? AND next_check <= ? AND chat_id > 0
              AND (expires_at IS NULL OR expires_at > ?)
        """, (product.market, product.sku, product.url, timestamp, timestamp)).fetchall()

    def schedule_product(self, market, sku):
        with self.db:
            self.db.execute("UPDATE products SET next_check = 0 WHERE market = ? AND sku = ?", (market, sku))

    def schedule_browser_check(self, now, *, include_ozon=False):
        with self.db:
            self.db.execute("""
                UPDATE products SET next_check = MIN(next_check, ?)
                WHERE (market = 'wb' OR (market = 'ozon' AND ?))
                  AND (state != 'ok' OR basis IS NULL OR basis != market || ':local-chrome')
            """, (now, include_ozon))

    def delete(self, product_id):
        with self.db:
            self.db.execute("DELETE FROM products WHERE id = ?", (product_id,))

    def set_notifications(self, product_id, enabled):
        with self.db:
            self.db.execute("UPDATE products SET notifications_enabled = ? WHERE id = ?", (enabled, product_id))
            if not enabled:
                self.db.execute("DELETE FROM outbox WHERE product = ? AND admin_alert = 0", (product_id,))

    def latest(self, product_id, kind="regular"):
        return self.db.execute("SELECT * FROM samples WHERE product = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                               (product_id, kind)).fetchone()

    def history(self, product_id, basis, after, before_id=None, *, kind="regular"):
        return self.db.execute("""
            SELECT * FROM samples WHERE product = ? AND kind = ? AND basis = ? AND stamp >= ?
             AND (? IS NULL OR id < ?) ORDER BY stamp, id
        """, (product_id, kind, basis, after, before_id, before_id)).fetchall()

    def recent_history(self, product_id, kind, timestamp):
        return self.db.execute("""
            SELECT * FROM samples WHERE product = ? AND kind = ? AND stamp BETWEEN ? AND ? ORDER BY stamp, id
        """, (product_id, kind, timestamp - GRAPH_WINDOW, timestamp)).fetchall()

    def archived_history(self, product_id, kind, timestamp):
        return self.db.execute("""
            SELECT * FROM samples WHERE product = ? AND kind = ? AND stamp < ? ORDER BY stamp, id
        """, (product_id, kind, timestamp - GRAPH_WINDOW)).fetchall()

    def signal_for(self, item, cents, basis, now, *, kind, before_id=None):
        if item["target"] and cents <= item["target"]:
            return "target", f"Цена достигла вашей цели {money(item['target'])}."
        past = self.history(item["id"], basis, now - SIGNAL_WINDOW, before_id, kind=kind)
        # Count at most one price per two-hour period so repeated manual checks cannot skew the baseline.
        periods = {sample["stamp"] // CHECK_INTERVAL: sample for sample in past}
        if len(periods) < 6 or now - past[0]["stamp"] < 24 * 60 * 60:
            return None, None
        median = median_cents(sample["cents"] for sample in periods.values())
        if cents * 10 > median * 9:
            return None, None
        discount = (median - cents) * 100 // median
        return "history", f"Цена на {discount}% ниже медианы за последние 30 дней ({money(median)})."

    def set_target(self, product_id, cents, now):
        with self.db:
            self.db.execute("UPDATE products SET target = ? WHERE id = ?", (cents, product_id))
            item = self.product(product_id)
            if not item:
                return
            signals = []
            for kind in PRICE_KINDS:
                quote = self.latest(product_id, kind)
                if item["state"] == "ok" and item[f"{kind}_current"] and quote:
                    signals.extend(self.signal_for(item, quote["cents"], quote["basis"], now,
                                                   kind=kind, before_id=quote["id"]))
                else:
                    signals.extend([None, None])
            self.db.execute("""UPDATE products SET signal = ?, signal_note = ?, wallet_signal = ?,
                            wallet_signal_note = ? WHERE id = ?""", (*signals, product_id))

    def record_error(self, product_id, error, now, title=None, *, notify_admin=False):
        with self.db:
            updated = self.db.execute("""UPDATE products SET state = 'error', error = ?, last_attempt = ?, next_check = ?,
                                      title = COALESCE(title, ?) WHERE id = ?""",
                                      (error, now, now + CHECK_INTERVAL, title, product_id))
            if updated.rowcount and notify_admin:
                self.db.execute("INSERT INTO outbox (product, message, stamp, admin_alert) VALUES (?, ?, ?, 1)",
                                (product_id, error, now))
            return bool(updated.rowcount)

    def record(self, product_id, quote, now):
        with self.db:
            item = self.product(product_id)
            if item is None:
                return
            prices = (quote.cents, quote.wallet_cents)
            state = "ok" if any(price is not None for price in (*prices, quote.reported_cents)) else "unavailable"
            signals = []
            lines = []
            stamp = min(quote.observed_at, now) if quote.observed_at is not None else now
            for kind, price in zip(PRICE_KINDS, prices):
                signal_key = "signal" if kind == "regular" else "wallet_signal"
                if price is None:
                    stored = [item[signal_key], item[f"{signal_key}_note"]] if state == "ok" else [None, None]
                    signals.extend(stored)
                    continue
                basis = (quote.wallet_basis or quote.basis) if kind == "wallet" else quote.basis
                previous = self.latest(product_id, kind)
                same_basis = previous is not None and previous["basis"] == basis
                if same_basis and quote.observed_at is not None and stamp <= previous["stamp"]:
                    signals.extend([item[signal_key], item[f"{signal_key}_note"]])
                    continue
                signal, note = self.signal_for(item, price, basis, now, kind=kind)
                signals.extend([signal, note])
                self.db.execute("INSERT INTO samples (product, stamp, cents, basis, kind) VALUES (?, ?, ?, ?, ?)",
                                (product_id, stamp, price, basis, kind))
                label = price_label(item["market"], kind)
                moved = same_basis and previous["cents"] != price
                if moved:
                    direction = "📈 Цена выросла" if price > previous["cents"] else "📉 Цена снизилась"
                    lines.extend([f"{direction} · {label}", change_label(previous["cents"], price), ""])
                if signal and (signal != item[signal_key] or not same_basis):
                    lines.extend([f"✅ Можно покупать · {label}", f"{money(price)} · {note}", ""])
            if quote.reported_cents is not None:
                self.record_reported(item, quote, now, lines)
            self.db.execute("""
                UPDATE products SET title = COALESCE(?, title), photo_url = COALESCE(photo_url, ?),
                    state = ?, basis = ?, error = NULL,
                    signal = ?, signal_note = ?, wallet_signal = ?, wallet_signal_note = ?,
                    regular_current = ?, wallet_current = ?, reported_current = ?, last_attempt = ?, next_check = ? WHERE id = ?
            """, (quote.title, quote.image_url, state, quote.basis, *signals, *(price is not None for price in prices),
                  quote.reported_cents is not None, now, now + CHECK_INTERVAL, product_id))
            if lines and item["notifications_enabled"]:
                title = quote.title or product_title(item)
                self.db.execute("INSERT INTO outbox (product, message, stamp) VALUES (?, ?, ?)",
                                (product_id, "\n".join([title, "", *lines, f"Проверено {moment(now)}"]), now))

    def record_reported(self, item, quote, now, lines):
        stamp = quote.observed_at if quote.observed_at is not None else now
        price = quote.reported_cents
        previous = self.latest(item["id"], "reported")
        same_basis = previous is not None and previous["basis"] == quote.basis
        if same_basis and stamp <= previous["stamp"]:
            return
        self.db.execute("INSERT INTO samples (product, stamp, cents, basis, kind) VALUES (?, ?, ?, ?, 'reported')",
                        (item["id"], stamp, price, quote.basis))
        if same_basis and previous["cents"] != price:
            direction = "📈 Цена выросла" if price > previous["cents"] else "📉 Цена снизилась"
            lines.extend([f"{direction} · Цена WBCON", change_label(previous["cents"], price),
                          f"Замер WBCON {moment(stamp)} · способ оплаты не указан", ""])

    def next_notification(self, timestamp=None, *, chat_id=None, include_admin=False):
        return self.db.execute("""
            SELECT outbox.*, products.url, products.chat_id, products.market, products.sku, products.title
            FROM outbox JOIN products ON products.id = outbox.product
            WHERE (? IS NULL OR outbox.retry_at <= ?)
              AND ((outbox.admin_alert = 1 AND ?)
                OR (outbox.admin_alert = 0 AND products.notifications_enabled = 1
                    AND (? IS NULL OR products.chat_id > 0)
                    AND (? IS NULL OR products.chat_id = ?)))
            ORDER BY outbox.id LIMIT 1
        """, (timestamp, timestamp, include_admin, timestamp, chat_id, chat_id)).fetchone()

    def notification_sent(self, event_id):
        with self.db:
            self.db.execute("DELETE FROM outbox WHERE id = ?", (event_id,))

    def defer_notification(self, event_id, timestamp):
        with self.db:
            self.db.execute("UPDATE outbox SET retry_at = ? WHERE id = ?", (timestamp, event_id))

