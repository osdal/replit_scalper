# -*- coding: utf-8 -*-
"""Тесты баннеров pro-billing: лимиты, модерация, кулдаун, админка.

Запуск на сервере из /opt/trading-bot/pro-billing:
    python3 -m unittest test_banners.py -v

Тесты используют временный каталог и временную БД (переменные окружения
задаются до импорта app), продовые data/billing.db и data/banners не трогаются.
"""

import base64
import json
import os
import shutil
import sqlite3
import struct
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zlib
from datetime import timedelta

_TMP_DIR = tempfile.mkdtemp(prefix="pro_billing_banners_test_")
os.environ["PRO_BILLING_DATA_DIR"] = _TMP_DIR
os.environ["PRO_BILLING_DB"] = os.path.join(_TMP_DIR, "billing_test.db")
os.environ["PRO_BILLING_BANNERS_DIR"] = os.path.join(_TMP_DIR, "banners")
os.environ["PRO_BILLING_DISABLE_WORKER"] = "1"
os.environ["PRO_BILLING_ADMIN_TOKEN"] = "test-admin-token"
os.environ["PRO_BILLING_TELEGRAM_CONFIG"] = os.path.join(_TMP_DIR, "missing_telegram_config.json")
os.environ["PRO_BILLING_LICENSE_PRIVATE_KEY"] = os.path.join(_TMP_DIR, "test_license_private.pem")
os.environ["PRO_BILLING_ARCHIVE"] = os.path.join(_TMP_DIR, "archive.zip")
os.environ["PRO_BILLING_WALLET_ADDRESS"] = ""
os.environ["PRO_BILLING_DEV_MODE"] = "0"
os.environ["PRO_BILLING_TEST_MODE"] = "0"
os.environ.pop("PRO_BILLING_ADMIN_TELEGRAM_ID", None)
os.environ.pop("PRO_BILLING_BOT_TOKEN", None)
os.environ.pop("PRO_BILLING_BOT_USERNAME", None)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as billing  # noqa: E402


ADMIN_HEADERS = {"X-Admin-Token": os.environ["PRO_BILLING_ADMIN_TOKEN"]}


def make_png(width, height, salt=b"a"):
    """Минимальный PNG с корректным заголовком IHDR (валиден для _parse_image_info)."""

    def chunk(tag, data):
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00" + salt)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", idat)
        + chunk(b"IEND", b"")
    )


def image_spec(kind="pc", salt=b"a"):
    size = (1920, 200) if kind == "pc" else (720, 160)
    data = make_png(size[0], size[1], salt=salt)
    return {"data": base64.b64encode(data).decode("ascii"), "mime": "image/png"}


def reset_storage():
    for suffix in ("", "-wal", "-shm"):
        path = billing.DB_PATH + suffix
        if os.path.exists(path):
            os.remove(path)
    if os.path.isdir(billing.BANNERS_DIR):
        shutil.rmtree(billing.BANNERS_DIR)
    os.makedirs(billing.BANNERS_DIR, exist_ok=True)
    billing.ensure_schema()


def iso_ago(**kwargs):
    return billing.dt_to_iso(billing.utc_now_dt() - timedelta(**kwargs))


class BaseBannerTest(unittest.TestCase):
    def setUp(self):
        reset_storage()
        self._seq = 0

    # ── фабрики данных ──

    def make_user(self, tg_id=1001, *, paid_days_from_now=10.0, expired=False, granted_days=0):
        now = billing.utc_now_dt()
        if paid_days_from_now is None:
            paid_until = None
        else:
            delta = timedelta(days=paid_days_from_now)
            if expired:
                delta = -delta
            paid_until = billing.dt_to_iso(now + delta)
        ts = billing.utc_now()
        with billing.db_tx() as conn:
            cur = conn.execute(
                "INSERT INTO users (telegram_id, username, first_name, last_name, status, "
                "paid_until, granted_days, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    int(tg_id), f"user{tg_id}", "Test", "User", "active",
                    paid_until, int(granted_days), ts, ts,
                ),
            )
            return int(cur.lastrowid)

    def add_paid_invoice(self, user_id, days):
        self._seq += 1
        now = billing.utc_now()
        with billing.db_tx() as conn:
            conn.execute(
                "INSERT INTO invoices (user_id, days, amount_units, amount_display, status, "
                "created_at, expires_at, paid_at, credited_days) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    int(user_id), int(days), str(self._seq * 10 ** 18 + self._seq),
                    f"{int(days)}.{self._seq % 1000:03d}", "paid", now, now, now, int(days),
                ),
            )

    def create_banner(self, user_id, link="https://example.com/one", salt=b"a", *,
                      rules_accepted=True):
        return billing.create_banner(
            int(user_id), link, image_spec("pc", salt), image_spec("mobile", salt),
            rules_accepted=rules_accepted,
        )

    def create_and_approve(self, user_id, link="https://example.com/one", salt=b"a"):
        row = self.create_banner(user_id, link, salt)
        billing.admin_approve_banner(int(row["id"]))
        return billing.get_banner_for_user(int(user_id), int(row["id"]))

    def set_banner_fields(self, banner_id, **fields):
        assignments = ", ".join(f"{k}=?" for k in fields)
        with billing.db_tx() as conn:
            conn.execute(
                f"UPDATE banners SET {assignments} WHERE id=?",
                (*fields.values(), int(banner_id)),
            )

    def get_banner(self, banner_id):
        with billing.db_conn() as conn:
            return conn.execute("SELECT * FROM banners WHERE id=?", (int(banner_id),)).fetchone()

    def get_user(self, user_id):
        with billing.db_conn() as conn:
            return conn.execute("SELECT * FROM users WHERE id=?", (int(user_id),)).fetchone()

    def public_ids(self):
        return [int(r["id"]) for r in billing.list_public_banners()]

    def license_token(self, user_id):
        row = self.get_user(user_id)
        token, _ = billing.issue_license_token(row, "test-install-0001")
        return token


# ─────────────────────────── лимиты ───────────────────────────


class BannerLimitTest(BaseBannerTest):
    def test_limit_thresholds(self):
        cases = {
            -5: 0, 0: 0, 1: 1, 5: 1, 29: 1,
            30: 2, 60: 2, 89: 2,
            90: 3, 365: 3, 10000: 3,
        }
        for days, expected in cases.items():
            with self.subTest(days=days):
                self.assertEqual(billing.banner_limit_for_days(days), expected)
        self.assertEqual(billing.banner_limit_for_days(None), 0)
        self.assertEqual(billing.banner_limit_for_days("abc"), 0)

    def test_limit_by_paid_history_29_30_89_90(self):
        uid = self.make_user(3001, paid_days_from_now=120)
        self.add_paid_invoice(uid, 29)
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_history_days_for_user(conn, uid), 29)
            self.assertEqual(billing.banner_limit_for_user(conn, uid), 1)

        b1 = self.create_banner(uid, "https://example.com/a")
        self.assertEqual(b1["status"], "pending")
        with self.assertRaises(billing.BannerError) as ctx:
            self.create_banner(uid, "https://example.com/a2")
        self.assertEqual(ctx.exception.code, "limit_reached")
        self.assertEqual(ctx.exception.status, 409)

        self.add_paid_invoice(uid, 1)  # 30 дней → лимит 2
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_limit_for_user(conn, uid), 2)
        self.create_banner(uid, "https://example.com/b")

        self.add_paid_invoice(uid, 59)  # 89 дней → всё ещё 2
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_history_days_for_user(conn, uid), 89)
            self.assertEqual(billing.banner_limit_for_user(conn, uid), 2)
        with self.assertRaises(billing.BannerError) as ctx:
            self.create_banner(uid, "https://example.com/c")
        self.assertEqual(ctx.exception.code, "limit_reached")

        self.add_paid_invoice(uid, 1)  # 90 дней → лимит 3
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_limit_for_user(conn, uid), 3)
        self.create_banner(uid, "https://example.com/c")
        with self.assertRaises(billing.BannerError) as ctx:
            self.create_banner(uid, "https://example.com/d")
        self.assertEqual(ctx.exception.code, "limit_reached")

    def test_limit_counts_granted_days_and_gifts(self):
        # Начисленные вручную сутки (admin_grant_days) входят в историю.
        uid = self.make_user(3002, paid_days_from_now=None)
        billing.admin_grant_days(uid, 29, "test")
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_history_days_for_user(conn, uid), 29)
            self.assertEqual(billing.banner_limit_for_user(conn, uid), 1)
        billing.admin_grant_days(uid, 1, "test")
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_limit_for_user(conn, uid), 2)
        billing.admin_grant_days(uid, 60, "test")
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_history_days_for_user(conn, uid), 90)
            self.assertEqual(billing.banner_limit_for_user(conn, uid), 3)

        # Подаренные USD (1 USD = 1 день) тоже входят в историю.
        uid2 = self.make_user(3003, paid_days_from_now=1)
        billing.admin_set_gift(uid2, 29, "gift")
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_history_days_for_user(conn, uid2), 29)
            self.assertEqual(billing.banner_limit_for_user(conn, uid2), 1)
        billing.admin_set_gift(uid2, 30, "gift")
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_limit_for_user(conn, uid2), 2)

    def test_active_pro_required_and_zero_history(self):
        # Активная Pro без истории оплат (например, paid_until задан вручную) — лимит 1.
        uid = self.make_user(3004, paid_days_from_now=5, granted_days=0)
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_history_days_for_user(conn, uid), 0)
            self.assertEqual(billing.banner_limit_for_user(conn, uid), 1)
        banner = self.create_and_approve(uid, "https://example.com/zero", salt=b"z")
        self.assertEqual(self.public_ids(), [int(banner["id"])])

        # Истёкшая Pro: лимит 0, создание запрещено, публичный показ скрыт.
        self.set_banner_fields(int(banner["id"]), approved_at=iso_ago(hours=3))
        with billing.db_tx() as conn:
            conn.execute(
                "UPDATE users SET paid_until=? WHERE id=?",
                (iso_ago(days=2), uid),
            )
        with billing.db_conn() as conn:
            self.assertEqual(billing.banner_limit_for_user(conn, uid), 0)
        self.assertEqual(self.public_ids(), [])
        self.assertIsNone(billing.get_active_paid_banner(int(banner["id"])))
        with self.assertRaises(billing.BannerError) as ctx:
            self.create_banner(uid, "https://example.com/expired")
        self.assertEqual(ctx.exception.code, "payment_required")
        self.assertEqual(ctx.exception.status, 403)

    def test_public_list_keeps_only_newest_approved_within_limit(self):
        uid = self.make_user(3005, paid_days_from_now=200, granted_days=90)
        b1 = self.create_and_approve(uid, "https://example.com/1", salt=b"1")
        b2 = self.create_and_approve(uid, "https://example.com/2", salt=b"2")
        b3 = self.create_and_approve(uid, "https://example.com/3", salt=b"3")
        id1, id2, id3 = int(b1["id"]), int(b2["id"]), int(b3["id"])
        self.set_banner_fields(id1, approved_at=iso_ago(hours=3))
        self.set_banner_fields(id2, approved_at=iso_ago(hours=2))
        self.set_banner_fields(id3, approved_at=iso_ago(hours=1))
        self.assertEqual(self.public_ids(), [id1, id2, id3])

        # Лимит снизился до 2 (например, из-за пересчёта истории) — только 2 самых новых.
        with billing.db_tx() as conn:
            conn.execute("UPDATE users SET granted_days=30 WHERE id=?", (uid,))
        self.assertEqual(self.public_ids(), [id2, id3])

        # Лимит 1 — только самый новый одобренный.
        with billing.db_tx() as conn:
            conn.execute("UPDATE users SET granted_days=0 WHERE id=?", (uid,))
        self.assertEqual(self.public_ids(), [id3])
        self.assertIsNone(billing.get_active_paid_banner(id1))
        self.assertIsNotNone(billing.get_active_paid_banner(id3))

        # Новая версия на проверке не вытесняет старую одобренную и не поднимает приоритет.
        self.set_banner_fields(id3, last_change_at=iso_ago(hours=25))
        billing.update_banner(
            uid, id3, "https://example.com/3-new", None, None, rules_accepted=True
        )
        self.assertEqual(self.public_ids(), [id3])
        public = billing.list_public_banners()
        self.assertEqual(len(public), 1)
        # Публично отдаётся прежняя (одобренная) ссылка, а не черновик.
        self.assertEqual(
            billing.serialize_public_banner(public[0])["link_url"],
            "https://example.com/3",
        )

        # Удалённый баннер не показывается; при лимите 3 остаются id1/id2.
        with billing.db_tx() as conn:
            conn.execute("UPDATE users SET granted_days=90 WHERE id=?", (uid,))
        billing.delete_banner(uid, id3)
        self.assertEqual(self.public_ids(), [id1, id2])


# ─────────────────────────── согласие с правилами ───────────────────────────


class BannerRulesTest(BaseBannerTest):
    def test_rules_accepted_required_on_create(self):
        uid = self.make_user(4001, granted_days=90)
        for bad in (False, None, 0, "", "no"):
            with self.subTest(bad=bad):
                with self.assertRaises(billing.BannerError) as ctx:
                    self.create_banner(uid, rules_accepted=bad)
                self.assertEqual(ctx.exception.code, "rules_required")
                self.assertEqual(ctx.exception.status, 400)
        row = self.create_banner(uid, rules_accepted="true")
        self.assertTrue(row["rules_accepted_at"])
        self.assertEqual(row["status"], "pending")

    def test_rules_accepted_required_on_update(self):
        uid = self.make_user(4002, granted_days=90)
        row = self.create_and_approve(uid, "https://example.com/one")
        bid = int(row["id"])
        self.set_banner_fields(bid, last_change_at=iso_ago(hours=25))
        with self.assertRaises(billing.BannerError) as ctx:
            billing.update_banner(
                uid, bid, "https://example.com/two", None, None, rules_accepted=False
            )
        self.assertEqual(ctx.exception.code, "rules_required")
        # Без согласия ничего не изменилось.
        fresh = self.get_banner(bid)
        self.assertEqual(fresh["status"], "approved")
        self.assertEqual(fresh["link_url"], "https://example.com/one")
        updated = billing.serialize_banner(
            billing.update_banner(
                uid, bid, "https://example.com/two", None, None, rules_accepted=True
            ),
            with_stats=False,
        )
        self.assertEqual(updated["status"], "pending")
        self.assertEqual(updated["link_url"], "https://example.com/two")
        self.assertEqual(updated["approved"]["link_url"], "https://example.com/one")


# ─────────────────────────── модерация ───────────────────────────


class BannerModerationTest(BaseBannerTest):
    def test_new_banner_requires_approval(self):
        uid = self.make_user(5001, paid_days_from_now=30, granted_days=0)
        self.add_paid_invoice(uid, 30)
        row = self.create_banner(uid, "https://example.com/new", salt=b"n")
        bid = int(row["id"])
        # Новый баннер: pending, без одобренной версии, публично не показывается.
        self.assertEqual(row["status"], "pending")
        self.assertIsNone(row["approved_at"])
        self.assertEqual(row["pc_file"], "")
        self.assertEqual(row["mobile_file"], "")
        self.assertEqual(row["draft_pc_file"], f"banner_{bid}_v1_pc.png")
        self.assertEqual(self.public_ids(), [])
        self.assertIsNone(billing.get_active_paid_banner(bid))

        # В админке виден как pending с данными владельца.
        admin_items = billing.admin_list_banners()
        self.assertEqual(len(admin_items), 1)
        item = admin_items[0]
        self.assertEqual(item["id"], bid)
        self.assertEqual(item["status"], "pending")
        self.assertFalse(item["has_approved"])
        self.assertEqual(item["owner"]["telegram_id"], 5001)
        self.assertTrue(item["owner"]["active"])
        self.assertEqual(item["link_url"], "https://example.com/new")

        # Отклонить без причины нельзя.
        with self.assertRaises(billing.BannerError) as ctx:
            billing.admin_reject_banner(bid, "   ")
        self.assertEqual(ctx.exception.code, "reason_required")

        rejected = billing.admin_reject_banner(bid, "Запрещённое обещание дохода")
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["rejection_reason"], "Запрещённое обещание дохода")
        self.assertEqual(self.public_ids(), [])

        # Отклонённую версию можно исправить сразу, без кулдауна 24 часа.
        fixed = billing.serialize_banner(
            billing.update_banner(
                uid, bid, "https://example.com/fixed", None, None, rules_accepted=True
            ),
            with_stats=False,
        )
        self.assertEqual(fixed["status"], "pending")
        self.assertIsNone(fixed["rejection_reason"])
        self.assertEqual(fixed["link_url"], "https://example.com/fixed")
        self.assertIsNone(fixed["approved_at"])
        self.assertFalse(fixed["has_approved"])

        approved = billing.admin_approve_banner(bid)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["link_url"], "https://example.com/fixed")
        self.assertIsNotNone(approved["approved_at"])
        self.assertIsNone(approved["draft_link_url"])
        self.assertIsNone(approved["draft_pc_file"])
        # Файлы после одобрения стали основной версией.
        self.assertEqual(approved["pc_file"], approved["draft_pc_file"] or approved["pc_file"])
        self.assertEqual(approved["pc_file"], f"banner_{bid}_v1_pc.png")
        self.assertEqual(approved["mobile_file"], f"banner_{bid}_v1_mobile.png")
        self.assertEqual(self.public_ids(), [bid])
        public = billing.serialize_public_banner(billing.get_active_paid_banner(bid))
        self.assertEqual(public["link_url"], "https://example.com/fixed")
        self.assertEqual(public["pc"]["file"], f"banner_{bid}_v1_pc.png")

        # Повторно одобрять нечего.
        with self.assertRaises(billing.BannerError) as ctx:
            billing.admin_approve_banner(bid)
        self.assertEqual(ctx.exception.code, "nothing_to_approve")

    def test_pending_and_rejected_changes_keep_previous_approved_version(self):
        uid = self.make_user(5002, granted_days=90)
        row = self.create_and_approve(uid, "https://example.com/old", salt=b"o")
        bid = int(row["id"])
        old_pc = row["pc_file"]
        self.assertEqual(old_pc, f"banner_{bid}_v1_pc.png")

        # Спустя 24 часа меняем ссылку и ПК-картинку → новая версия pending.
        self.set_banner_fields(bid, last_change_at=iso_ago(hours=25))
        new_pc = image_spec("pc", b"new")
        updated = billing.serialize_banner(
            billing.update_banner(
                uid, bid, "https://example.com/new", new_pc, None, rules_accepted=True
            ),
            with_stats=False,
        )
        self.assertEqual(updated["status"], "pending")
        self.assertEqual(updated["link_url"], "https://example.com/new")
        self.assertEqual(updated["pc"]["file"], f"banner_{bid}_v2_pc.png")
        self.assertEqual(updated["approved"]["link_url"], "https://example.com/old")
        self.assertEqual(updated["approved"]["pc"]["file"], old_pc)
        self.assertEqual(updated["mobile"]["file"], f"banner_{bid}_v1_mobile.png")
        self.assertEqual(updated["version"], 2)
        # В БД одобренные поля не перезаписаны черновиком.
        db_row = self.get_banner(bid)
        self.assertEqual(db_row["link_url"], "https://example.com/old")
        self.assertEqual(db_row["pc_file"], old_pc)
        self.assertEqual(db_row["draft_link_url"], "https://example.com/new")
        self.assertEqual(db_row["draft_pc_file"], f"banner_{bid}_v2_pc.png")

        # Публично показывается прежняя версия, черновик публично недоступен.
        public_ids = self.public_ids()
        self.assertEqual(public_ids, [bid])
        public = billing.serialize_public_banner(billing.get_active_paid_banner(bid))
        self.assertEqual(public["link_url"], "https://example.com/old")
        self.assertEqual(public["pc"]["file"], old_pc)
        allowed_public = billing._banner_allowed_files(db_row, public_only=True)
        self.assertNotIn(f"banner_{bid}_v2_pc.png", allowed_public)
        allowed_owner = billing._banner_allowed_files(db_row, public_only=False)
        self.assertIn(f"banner_{bid}_v2_pc.png", allowed_owner)
        self.assertIn(old_pc, allowed_owner)

        # Отклоняем новую версию — на сайте всё ещё прежняя, владелец видит причину.
        rejected_row = billing.admin_reject_banner(bid, "Картинка не соответствует ссылке")
        rejected = billing.serialize_banner(rejected_row, with_stats=False)
        self.assertEqual(rejected["status"], "rejected")
        self.assertEqual(rejected["rejection_reason"], "Картинка не соответствует ссылке")
        self.assertEqual(rejected["link_url"], "https://example.com/new")
        self.assertEqual(rejected["approved"]["link_url"], "https://example.com/old")
        public = billing.serialize_public_banner(billing.get_active_paid_banner(bid))
        self.assertEqual(public["link_url"], "https://example.com/old")
        self.assertEqual(public["pc"]["file"], old_pc)

        # Одобряем исправленную (ту же после отклонения) версию: публично новая.
        billing.admin_approve_banner(bid)
        public = billing.serialize_public_banner(billing.get_active_paid_banner(bid))
        self.assertEqual(public["link_url"], "https://example.com/new")
        self.assertEqual(public["pc"]["file"], f"banner_{bid}_v2_pc.png")
        db_row = self.get_banner(bid)
        self.assertEqual(db_row["pc_file"], f"banner_{bid}_v2_pc.png")
        allowed_public = billing._banner_allowed_files(db_row, public_only=True)
        self.assertNotIn(old_pc, allowed_public)
        self.assertIn(f"banner_{bid}_v2_pc.png", allowed_public)

    def test_update_requires_actual_changes(self):
        uid = self.make_user(5003, granted_days=90)
        row = self.create_and_approve(uid, "https://example.com/same", salt=b"s")
        bid = int(row["id"])
        self.set_banner_fields(bid, last_change_at=iso_ago(hours=25))
        # Только ссылка, без картинок, та же самая → нет изменений.
        with self.assertRaises(billing.BannerError) as ctx:
            billing.update_banner(
                uid, bid, "https://example.com/same", None, None, rules_accepted=True
            )
        self.assertEqual(ctx.exception.code, "no_changes")
        # Те же байты картинки и та же ссылка → тоже нет изменений.
        with self.assertRaises(billing.BannerError) as ctx:
            billing.update_banner(
                uid, bid, "https://example.com/same",
                image_spec("pc", b"s"), image_spec("mobile", b"s"),
                rules_accepted=True,
            )
        self.assertEqual(ctx.exception.code, "no_changes")

    def test_admin_delete_banner_with_compensation(self):
        uid = self.make_user(5004, paid_days_from_now=5)
        self.add_paid_invoice(uid, 30)
        row = self.create_and_approve(uid, "https://example.com/violation", salt=b"v")
        bid = int(row["id"])
        before = self.get_user(uid)

        # Удаление за нарушение: без продления срока и без возврата денег.
        res = billing.admin_delete_banner(bid, reason="violation")
        self.assertTrue(res["deleted"])
        self.assertEqual(res["compensate_days"], 0)
        self.assertIsNone(res["user"])
        after = self.get_user(uid)
        self.assertEqual(after["paid_until"], before["paid_until"])
        self.assertEqual(self.public_ids(), [])
        self.assertEqual(billing.admin_list_banners(), [])
        with self.assertRaises(LookupError):
            billing.admin_delete_banner(bid)

        # Удаление по ошибке: срок Pro продлевается, granted_days растёт.
        uid2 = self.make_user(5005, paid_days_from_now=5)
        self.add_paid_invoice(uid2, 30)
        row2 = self.create_and_approve(uid2, "https://example.com/mistake", salt=b"m")
        bid2 = int(row2["id"])
        before2 = self.get_user(uid2)
        with billing.db_conn() as conn:
            total_before = billing.paid_days_total_for_user(conn, uid2)
        res2 = billing.admin_delete_banner(bid2, reason="mistake", compensate_days=7)
        self.assertEqual(res2["compensate_days"], 7)
        self.assertIsNotNone(res2["user"])
        after2 = self.get_user(uid2)
        old_until = billing.parse_iso(before2["paid_until"])
        new_until = billing.parse_iso(after2["paid_until"])
        self.assertAlmostEqual(
            (new_until - old_until).total_seconds(), 7 * 86400, delta=5
        )
        self.assertEqual(int(after2["granted_days"]), 7)
        with billing.db_conn() as conn:
            # История для баннеров выросла на 7 дней, а база для лицензий/AI — нет.
            self.assertEqual(billing.banner_history_days_for_user(conn, uid2), 37)
            self.assertEqual(billing.paid_days_total_for_user(conn, uid2), total_before)
        with self.assertRaises(billing.BannerError) as ctx:
            billing.admin_delete_banner(bid2, reason="mistake", compensate_days=-1)
        self.assertEqual(ctx.exception.code, "invalid_compensate_days")


# ─────────────────────────── кулдаун 24 часа ───────────────────────────


class BannerCooldownTest(BaseBannerTest):
    def test_update_cooldown_24h_and_rejected_bypass(self):
        uid = self.make_user(6001, granted_days=90)
        row = self.create_and_approve(uid, "https://example.com/one", salt=b"1")
        bid = int(row["id"])

        # Сразу после создания/одобрения замена запрещена.
        with self.assertRaises(billing.BannerError) as ctx:
            billing.update_banner(
                uid, bid, "https://example.com/two", None, None, rules_accepted=True
            )
        self.assertEqual(ctx.exception.code, "cooldown")
        self.assertEqual(ctx.exception.status, 429)

        # Через 23 часа — ещё нельзя, через 25 часов — можно.
        self.set_banner_fields(bid, last_change_at=iso_ago(hours=23))
        with self.assertRaises(billing.BannerError) as ctx:
            billing.update_banner(
                uid, bid, "https://example.com/two", None, None, rules_accepted=True
            )
        self.assertEqual(ctx.exception.code, "cooldown")
        self.set_banner_fields(bid, last_change_at=iso_ago(hours=25))
        pending = billing.serialize_banner(
            billing.update_banner(
                uid, bid, "https://example.com/two", None, None, rules_accepted=True
            ),
            with_stats=False,
        )
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(pending["link_url"], "https://example.com/two")

        # Повторная замена, пока версия на проверке, снова ждёт 24 часа (ПК и телефон вместе).
        with self.assertRaises(billing.BannerError) as ctx:
            billing.update_banner(
                uid, bid, "https://example.com/three", image_spec("pc", b"x"), None,
                rules_accepted=True,
            )
        self.assertEqual(ctx.exception.code, "cooldown")
        self.assertEqual(pending["approved"]["link_url"], "https://example.com/one")

        # Админ отклонил версию → исправить можно сразу, несмотря на last_change_at.
        billing.admin_reject_banner(bid, "Ссылка не совпадает с баннером")
        fixed = billing.serialize_banner(
            billing.update_banner(
                uid, bid, "https://example.com/fixed", None, None, rules_accepted=True
            ),
            with_stats=False,
        )
        self.assertEqual(fixed["status"], "pending")
        self.assertEqual(fixed["link_url"], "https://example.com/fixed")
        self.assertEqual(fixed["approved"]["link_url"], "https://example.com/one")
        # После исправления снова действует кулдаун.
        with self.assertRaises(billing.BannerError) as ctx:
            billing.update_banner(
                uid, bid, "https://example.com/again", None, None, rules_accepted=True
            )
        self.assertEqual(ctx.exception.code, "cooldown")

    def test_delete_and_reupload_does_not_bypass_cooldown(self):
        uid = self.make_user(6002, paid_days_from_now=10)
        self.add_paid_invoice(uid, 10)  # лимит 1
        row = self.create_and_approve(uid, "https://example.com/first", salt=b"f")
        bid = int(row["id"])
        self.assertTrue(billing.delete_banner(uid, bid))
        self.assertEqual(self.public_ids(), [])

        # Удалил и сразу загрузил новый — нельзя (24 часа с удаления).
        with self.assertRaises(billing.BannerError) as ctx:
            self.create_banner(uid, "https://example.com/second")
        self.assertEqual(ctx.exception.code, "cooldown")
        self.assertEqual(ctx.exception.status, 429)

        # Через 23 часа всё ещё нельзя, через 25 — можно (слот освободился).
        self.set_banner_fields(bid, deleted_at=iso_ago(hours=23))
        with self.assertRaises(billing.BannerError) as ctx:
            self.create_banner(uid, "https://example.com/second")
        self.assertEqual(ctx.exception.code, "cooldown")
        self.set_banner_fields(bid, deleted_at=iso_ago(hours=25))
        second = self.create_banner(uid, "https://example.com/second", salt=b"s")
        self.assertEqual(second["status"], "pending")
        billing.admin_approve_banner(int(second["id"]))
        # Удалённый старый баннер не возвращается в публичный список.
        self.assertEqual(self.public_ids(), [int(second["id"])])
        # Лимит 1 по-прежнему не даёт держать два активных слота.
        with self.assertRaises(billing.BannerError) as ctx:
            self.create_banner(uid, "https://example.com/third")
        self.assertEqual(ctx.exception.code, "limit_reached")

    def test_cooldown_is_per_banner_not_per_user(self):
        # Замена ограничена одним баннером; новый слот в пределах лимита можно создать сразу.
        uid = self.make_user(6003, paid_days_from_now=120)
        self.add_paid_invoice(uid, 90)  # лимит 3
        self.create_banner(uid, "https://example.com/one", salt=b"1")
        self.create_banner(uid, "https://example.com/two", salt=b"2")
        with billing.db_conn() as conn:
            cnt = conn.execute(
                "SELECT COUNT(*) AS c FROM banners WHERE user_id=? AND deleted_at IS NULL",
                (uid,),
            ).fetchone()["c"]
        self.assertEqual(cnt, 2)


# ─────────────────────────── Telegram-уведомления ───────────────────────────


class BannerTelegramNotifyTest(BaseBannerTest):
    def test_admin_ids_and_notify(self):
        uid = self.make_user(7001, granted_days=90)
        created = self.create_banner(uid, "https://example.com/notify")
        with billing.db_conn() as conn:
            banner_row = conn.execute(
                "SELECT * FROM banners WHERE id=?", (int(created["id"]),)
            ).fetchone()
            user_row = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()

        self.assertEqual(billing.admin_telegram_ids(), [])
        sent = []
        orig_send = billing._telegram_send_message
        billing._telegram_send_message = lambda chat_id, text: (
            sent.append((chat_id, text)), True
        )[1]
        old_env = os.environ.get("PRO_BILLING_ADMIN_TELEGRAM_ID")
        try:
            # Без PRO_BILLING_ADMIN_TELEGRAM_ID уведомление не шлётся и не падает.
            billing.notify_admin_banner_submitted(banner_row, user_row, event="new")
            self.assertEqual(sent, [])

            os.environ["PRO_BILLING_ADMIN_TELEGRAM_ID"] = "111, 222"
            self.assertEqual(billing.admin_telegram_ids(), ["111", "222"])
            billing.notify_admin_banner_submitted(banner_row, user_row, event="update")
            deadline = time.time() + 3
            while len(sent) < 2 and time.time() < deadline:
                time.sleep(0.02)
            self.assertEqual({chat for chat, _ in sent}, {"111", "222"})
            for _, text in sent:
                self.assertIn("баннер", text.lower())
                self.assertIn(str(int(created["id"])), text)
                self.assertIn("https://example.com/notify", text)
        finally:
            billing._telegram_send_message = orig_send
            if old_env is None:
                os.environ.pop("PRO_BILLING_ADMIN_TELEGRAM_ID", None)
            else:
                os.environ["PRO_BILLING_ADMIN_TELEGRAM_ID"] = old_env


# ─────────────────────────── миграция схемы ───────────────────────────


class BannerMigrationTest(unittest.TestCase):
    def test_migrate_old_database(self):
        path = os.path.join(_TMP_DIR, "old_schema_test.db")
        if os.path.exists(path):
            os.remove(path)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        try:
            conn.executescript(
                """
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    telegram_id INTEGER NOT NULL UNIQUE,
                    username TEXT, first_name TEXT, last_name TEXT, photo_url TEXT,
                    status TEXT NOT NULL DEFAULT 'active',
                    paid_until TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE banners (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    installation_id TEXT NOT NULL,
                    link_url TEXT NOT NULL,
                    pc_file TEXT NOT NULL, pc_mime TEXT NOT NULL,
                    pc_width INTEGER NOT NULL, pc_height INTEGER NOT NULL, pc_bytes INTEGER NOT NULL,
                    mobile_file TEXT NOT NULL, mobile_mime TEXT NOT NULL,
                    mobile_width INTEGER NOT NULL, mobile_height INTEGER NOT NULL,
                    mobile_bytes INTEGER NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                    deleted_at TEXT
                );
                INSERT INTO users (telegram_id, status, paid_until, created_at, updated_at)
                VALUES (9001, 'active', '2099-01-01T00:00:00Z',
                        '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                INSERT INTO banners (user_id, installation_id, link_url,
                    pc_file, pc_mime, pc_width, pc_height, pc_bytes,
                    mobile_file, mobile_mime, mobile_width, mobile_height, mobile_bytes,
                    created_at, updated_at)
                VALUES (1, 'inst00001', 'https://legacy.example.com/',
                    'banner_1_pc.png', 'image/png', 1920, 200, 100,
                    'banner_1_mobile.png', 'image/png', 720, 160, 50,
                    '2026-01-02T00:00:00Z', '2026-01-02T00:00:00Z');
                """
            )
            billing._migrate_schema(conn)
            billing._migrate_schema(conn)  # идемпотентность
            conn.commit()

            user_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(users)").fetchall()
            }
            self.assertIn("granted_days", user_cols)
            banner_cols = {
                r["name"] for r in conn.execute("PRAGMA table_info(banners)").fetchall()
            }
            for col in (
                "status", "rejection_reason", "rules_accepted_at", "last_change_at",
                "approved_at", "reviewed_at", "version",
                "draft_link_url", "draft_pc_file", "draft_mobile_file",
            ):
                self.assertIn(col, banner_cols)

            row = conn.execute("SELECT * FROM banners WHERE id=1").fetchone()
            self.assertEqual(row["status"], "approved")
            self.assertEqual(row["approved_at"], "2026-01-02T00:00:00Z")
            self.assertEqual(row["last_change_at"], "2026-01-02T00:00:00Z")
            self.assertEqual(int(row["version"]), 1)
            approved = billing._approved_version(row)
            self.assertIsNotNone(approved)
            self.assertEqual(approved["link_url"], "https://legacy.example.com/")
            self.assertEqual(approved["pc"]["file"], "banner_1_pc.png")

            # granted_days появился со значением 0 по умолчанию.
            user_row = conn.execute("SELECT * FROM users WHERE id=1").fetchone()
            self.assertEqual(int(user_row["granted_days"]), 0)
        finally:
            conn.close()


# ─────────────────────────── HTTP-маршруты ───────────────────────────


class BannerHttpTest(BaseBannerTest):
    @classmethod
    def setUpClass(cls):
        class QuietHandler(billing.Handler):
            def log_message(self, fmt, *args):
                pass

        cls.server = billing.ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler)
        cls.port = int(cls.server.server_address[1])
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, method, path, body=None, headers=None):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = None
        hdrs = dict(headers or {})
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                status = int(resp.status)
                ctype = resp.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            status = int(exc.code)
            ctype = exc.headers.get("Content-Type", "") if exc.headers else ""
        if "json" in ctype:
            return status, json.loads(raw.decode("utf-8")), raw
        return status, raw, raw

    def test_banners_http_flow(self):
        uid = self.make_user(8001, paid_days_from_now=60)
        self.add_paid_invoice(uid, 30)  # лимит 2, история 30 дней
        token = self.license_token(uid)
        user_headers = {"X-License-Token": token}

        # 1. Создание без согласия с правилами → 400.
        pc_a = image_spec("pc", b"a")
        mobile_a = image_spec("mobile", b"a")
        status, data, _ = self.request("POST", "/banners", {
            "link": "https://example.com/one", "pc": pc_a, "mobile": mobile_a,
        }, user_headers)
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "rules_required")

        # 2. Создание с согласием → pending, публично не виден.
        status, data, _ = self.request("POST", "/banners", {
            "link": "https://example.com/one", "pc": pc_a, "mobile": mobile_a,
            "rules_accepted": True,
        }, user_headers)
        self.assertEqual(status, 200, data)
        banner = data["banner"]
        bid = int(banner["id"])
        self.assertEqual(banner["status"], "pending")
        self.assertEqual(banner["link_url"], "https://example.com/one")
        self.assertEqual(banner["pc"]["file"], f"banner_{bid}_v1_pc.png")

        status, data, _ = self.request("GET", "/banners", headers=user_headers)
        self.assertEqual(status, 200)
        self.assertEqual(data["limit"], 2)
        self.assertEqual(data["paid_days_history"], 30)
        self.assertEqual(data["cooldown_hours"], 24)
        self.assertEqual(len(data["banners"]), 1)
        self.assertEqual(data["banners"][0]["status"], "pending")

        status, data, _ = self.request("GET", "/banners/public")
        self.assertEqual(status, 200)
        self.assertEqual(data["banners"], [])

        # 3. Файлы: черновик недоступен публично, доступен владельцу и админу.
        v1_pc = f"banner_{bid}_v1_pc.png"
        status, body, _ = self.request("GET", f"/banners/public/file/{bid}/{v1_pc}")
        self.assertEqual(status, 404)
        status, body, _ = self.request("GET", f"/banners/file/{bid}/{v1_pc}", headers=user_headers)
        self.assertEqual(status, 200)
        self.assertEqual(body, make_png(1920, 200, b"a"))
        status, body, _ = self.request("GET", f"/admin/banners/{bid}/file/{v1_pc}")
        self.assertEqual(status, 401)
        status, body, _ = self.request(
            "GET", f"/admin/banners/{bid}/file/{v1_pc}", headers=ADMIN_HEADERS
        )
        self.assertEqual(status, 200)
        self.assertEqual(body, make_png(1920, 200, b"a"))
        # Чужое имя файла (не принадлежит баннеру) не отдаётся.
        status, _, _ = self.request(
            "GET", f"/admin/banners/{bid}/file/banner_999_v1_pc.png", headers=ADMIN_HEADERS
        )
        self.assertEqual(status, 404)

        # 4. Админка: список на проверке, одобрение только с токеном.
        status, data, _ = self.request("GET", "/admin/banners")
        self.assertEqual(status, 401)
        status, data, _ = self.request("GET", "/admin/banners", headers=ADMIN_HEADERS)
        self.assertEqual(status, 200)
        self.assertEqual(data["pending"], 1)
        self.assertEqual(len(data["banners"]), 1)
        self.assertEqual(data["banners"][0]["owner"]["telegram_id"], 8001)
        status, data, _ = self.request("GET", "/admin/overview", headers=ADMIN_HEADERS)
        self.assertEqual(status, 200)
        self.assertEqual(data["pending_banners"], 1)

        status, data, _ = self.request("POST", f"/admin/banners/{bid}/approve")
        self.assertEqual(status, 401)
        status, data, _ = self.request(
            "POST", f"/admin/banners/{bid}/approve", {}, ADMIN_HEADERS
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(data["banner"]["status"], "approved")
        status, data, _ = self.request("GET", "/banners/public")
        self.assertEqual([b["id"] for b in data["banners"]], [bid])
        self.assertEqual(data["banners"][0]["link_url"], "https://example.com/one")
        status, body, _ = self.request("GET", f"/banners/public/file/{bid}/{v1_pc}")
        self.assertEqual(status, 200)
        self.assertEqual(body, make_png(1920, 200, b"a"))

        # 5. Кулдаун 24 ч на замену (ПК+телефон вместе) — 429.
        status, data, _ = self.request("PUT", f"/banners/{bid}", {
            "link": "https://example.com/two", "rules_accepted": True,
        }, user_headers)
        self.assertEqual(status, 429, data)
        self.assertEqual(data["error"], "cooldown")

        # Без согласия с правилами — 400 (после истечения кулдауна).
        self.set_banner_fields(bid, last_change_at=iso_ago(hours=25))
        status, data, _ = self.request("PUT", f"/banners/{bid}", {
            "link": "https://example.com/two",
        }, user_headers)
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "rules_required")

        # 6. Смена ссылки → pending, публично остаётся прежняя версия.
        status, data, _ = self.request("PUT", f"/banners/{bid}", {
            "link": "https://example.com/two", "rules_accepted": True,
        }, user_headers)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["banner"]["status"], "pending")
        self.assertEqual(data["banner"]["approved"]["link_url"], "https://example.com/one")
        status, data, _ = self.request("GET", "/banners/public")
        self.assertEqual(data["banners"][0]["link_url"], "https://example.com/one")

        # 7. Смена картинки (после кулдауна) → новая версия v3 (v2 была смена ссылки),
        # публично остаётся старый файл v1.
        self.set_banner_fields(bid, last_change_at=iso_ago(hours=25))
        pc_b = image_spec("pc", b"b")
        status, data, _ = self.request("PUT", f"/banners/{bid}", {
            "link": "https://example.com/two", "pc": pc_b, "rules_accepted": True,
        }, user_headers)
        self.assertEqual(status, 200, data)
        v3_pc = f"banner_{bid}_v3_pc.png"
        self.assertEqual(data["banner"]["pc"]["file"], v3_pc)
        status, _, _ = self.request("GET", f"/banners/public/file/{bid}/{v3_pc}")
        self.assertEqual(status, 404)
        status, body, _ = self.request("GET", f"/banners/public/file/{bid}/{v1_pc}")
        self.assertEqual(status, 200)
        self.assertEqual(body, make_png(1920, 200, b"a"))
        status, body, _ = self.request("GET", f"/banners/file/{bid}/{v3_pc}", headers=user_headers)
        self.assertEqual(status, 200)
        self.assertEqual(body, make_png(1920, 200, b"b"))

        # 8. Отклонение: причина обязательна; отклонённую версию можно исправить сразу.
        status, data, _ = self.request(
            "POST", f"/admin/banners/{bid}/reject", {"reason": ""}, ADMIN_HEADERS
        )
        self.assertEqual(status, 400)
        self.assertEqual(data["error"], "reason_required")
        status, data, _ = self.request(
            "POST", f"/admin/banners/{bid}/reject",
            {"reason": "Ссылка ведёт не туда"}, ADMIN_HEADERS,
        )
        self.assertEqual(status, 200, data)
        self.assertEqual(data["banner"]["status"], "rejected")
        status, data, _ = self.request("GET", "/banners", headers=user_headers)
        self.assertEqual(data["banners"][0]["rejection_reason"], "Ссылка ведёт не туда")
        # Без ожидания 24 часов отправляем исправление.
        status, data, _ = self.request("PUT", f"/banners/{bid}", {
            "link": "https://example.com/three", "rules_accepted": True,
        }, user_headers)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["banner"]["status"], "pending")
        self.assertIsNone(data["banner"]["rejection_reason"])
        self.assertEqual(data["banner"]["approved"]["link_url"], "https://example.com/one")
        # Публично всё ещё прежняя версия (ссылка one, файл v1).
        status, data, _ = self.request("GET", "/banners/public")
        self.assertEqual(data["banners"][0]["link_url"], "https://example.com/one")
        self.assertEqual(data["banners"][0]["pc"]["file"], v1_pc)

        # 9. Одобрение → публично новая версия (three, v3); старый файл v1 больше не отдаётся.
        status, data, _ = self.request(
            "POST", f"/admin/banners/{bid}/approve", {}, ADMIN_HEADERS
        )
        self.assertEqual(status, 200, data)
        status, data, _ = self.request("GET", "/banners/public")
        self.assertEqual(data["banners"][0]["link_url"], "https://example.com/three")
        self.assertEqual(data["banners"][0]["pc"]["file"], v3_pc)
        status, _, _ = self.request("GET", f"/banners/public/file/{bid}/{v1_pc}")
        self.assertEqual(status, 404)

        # 10. Удаление админом по ошибке с продлением срока Pro.
        with billing.db_conn() as conn:
            before_until = billing.parse_iso(
                conn.execute("SELECT paid_until FROM users WHERE id=?", (uid,)).fetchone()["paid_until"]
            )
        status, data, _ = self.request("POST", f"/admin/banners/{bid}/delete", {
            "reason": "mistake", "compensate_days": 3,
        }, ADMIN_HEADERS)
        self.assertEqual(status, 200, data)
        self.assertEqual(data["compensate_days"], 3)
        after_user = self.get_user(uid)
        after_until = billing.parse_iso(after_user["paid_until"])
        self.assertAlmostEqual((after_until - before_until).total_seconds(), 3 * 86400, delta=5)
        self.assertEqual(int(after_user["granted_days"]), 3)
        status, data, _ = self.request("GET", "/banners/public")
        self.assertEqual(data["banners"], [])

        # 11. Удаление + новая загрузка не обходит кулдаун 24 часа.
        status, data, _ = self.request("POST", "/banners", {
            "link": "https://example.com/four", "pc": pc_a, "mobile": mobile_a,
            "rules_accepted": True,
        }, user_headers)
        self.assertEqual(status, 429, data)
        self.assertEqual(data["error"], "cooldown")

        # Через 25 часов после удаления — можно; пользовательское DELETE работает.
        self.set_banner_fields(bid, deleted_at=iso_ago(hours=25))
        status, data, _ = self.request("POST", "/banners", {
            "link": "https://example.com/four", "pc": pc_a, "mobile": mobile_a,
            "rules_accepted": True,
        }, user_headers)
        self.assertEqual(status, 200, data)
        new_id = int(data["banner"]["id"])
        status, data, _ = self.request("DELETE", f"/banners/{new_id}", headers=user_headers)
        self.assertEqual(status, 200, data)
        self.assertTrue(data["ok"])
        status, data, _ = self.request("GET", "/banners", headers=user_headers)
        self.assertEqual(data["banners"], [])
        status, data, _ = self.request("POST", "/banners", {
            "link": "https://example.com/five", "pc": pc_a, "mobile": mobile_a,
            "rules_accepted": True,
        }, user_headers)
        self.assertEqual(status, 429, data)
        self.assertEqual(data["error"], "cooldown")


if __name__ == "__main__":
    unittest.main(verbosity=2)
