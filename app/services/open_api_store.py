"""OpenAPI 相关持久化：API Key、流水线预设（publish_profiles）、货盘库（product_catalog）。

独立于 ``db_manager.py`` 的巨型文件，复用其连接与锁；表在首次使用时惰性创建。
"""

from __future__ import annotations

import hashlib
import json
import secrets
from typing import Any, Dict, List, Optional

KEY_PREFIX = "xyb_sk_"


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class OpenApiStore:
    def __init__(self, db):
        self.db = db
        self._ready = False

    # ---------- schema ----------
    def ensure_tables(self) -> None:
        if self._ready:
            return
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                """CREATE TABLE IF NOT EXISTS open_api_keys (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    key_prefix TEXT NOT NULL,
                    key_hash TEXT NOT NULL UNIQUE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TIMESTAMP,
                    revoked INTEGER DEFAULT 0)"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS publish_profiles (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    description TEXT DEFAULT '',
                    config TEXT NOT NULL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"""
            )
            c.execute(
                """CREATE TABLE IF NOT EXISTS product_catalog (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    cookie_id TEXT NOT NULL,
                    raw_title TEXT NOT NULL,
                    description TEXT DEFAULT '',
                    price REAL NOT NULL DEFAULT 0,
                    delivery_content TEXT DEFAULT '',
                    image_url TEXT DEFAULT '',
                    profile_id INTEGER,
                    pipeline_json TEXT DEFAULT '',
                    prepared_title TEXT DEFAULT '',
                    prepared_description TEXT DEFAULT '',
                    prepared_cover_path TEXT DEFAULT '',
                    cover_source TEXT DEFAULT '',
                    prepared_at TIMESTAMP,
                    compliance_level TEXT DEFAULT 'GREEN',
                    status TEXT DEFAULT 'ready',
                    item_id TEXT,
                    error TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    published_at TIMESTAMP)"""
            )
            c.execute("PRAGMA table_info(product_catalog)")
            existing_cols = {row[1] for row in c.fetchall()}
            migrations = [
                ("pipeline_json", "TEXT DEFAULT ''"),
                ("prepared_title", "TEXT DEFAULT ''"),
                ("prepared_description", "TEXT DEFAULT ''"),
                ("prepared_cover_path", "TEXT DEFAULT ''"),
                ("cover_source", "TEXT DEFAULT ''"),
                ("prepared_at", "TIMESTAMP"),
            ]
            for col_name, col_def in migrations:
                if col_name not in existing_cols:
                    c.execute(f"ALTER TABLE product_catalog ADD COLUMN {col_name} {col_def}")
            c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='item_info'")
            if c.fetchone():
                c.execute("""UPDATE item_info SET published_at = (
                             SELECT MAX(p.published_at) FROM product_catalog p
                             WHERE p.cookie_id=item_info.cookie_id AND p.item_id=item_info.item_id)
                             WHERE published_at IS NULL AND EXISTS (
                             SELECT 1 FROM product_catalog p WHERE p.cookie_id=item_info.cookie_id
                             AND p.item_id=item_info.item_id AND p.published_at IS NOT NULL)""")
            self.db.conn.commit()
        self._ready = True
        self._seed_profiles()

    def _seed_profiles(self) -> None:
        defaults = [
            ("预设A-原样直通", "关闭全部AI，原样上架",
             {"compliance_mode": "strict", "title_mode": "raw", "description_mode": "raw", "cover_mode": "provided"}),
            ("预设B-AI全自动", "AI改写SEO标题/正文并生成知识卡片封面+发货说明副图",
             {"compliance_mode": "strict", "title_mode": "ai", "description_mode": "ai",
              "cover_mode": "ai_card", "append_delivery_card": True}),
            ("预设C-模板免Token", "固定模板补全声明+文字封面",
             {"compliance_mode": "strict", "title_mode": "template", "description_mode": "template",
              "cover_mode": "template_card"}),
            ("预设D-Gemini海报全自动", "真人感书桌/备忘录/留白风 Gemini 封面直出 + 发货说明副图（可选）",
             {"compliance_mode": "strict", "title_mode": "ai", "description_mode": "ai",
              "cover_mode": "gemini_raw", "card_theme": "auto", "append_delivery_card": True}),
        ]
        for name, desc, cfg in defaults:
            if not self.get_profile_by_name(name):
                self.create_profile(name, desc, cfg)

    # ---------- api keys ----------
    def create_key(self, name: str) -> Dict[str, Any]:
        self.ensure_tables()
        key = KEY_PREFIX + secrets.token_hex(16)
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                "INSERT INTO open_api_keys (name, key_prefix, key_hash) VALUES (?, ?, ?)",
                (name, key[:12], _hash_key(key)),
            )
            self.db.conn.commit()
            key_id = c.lastrowid
        return {"id": key_id, "name": name, "key_prefix": key[:12], "api_key": key}

    def verify_key(self, key: str) -> Optional[Dict[str, Any]]:
        if not key or not key.startswith(KEY_PREFIX):
            return None
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                "SELECT id, name FROM open_api_keys WHERE key_hash = ? AND revoked = 0", (_hash_key(key),)
            )
            row = c.fetchone()
            if not row:
                return None
            c.execute("UPDATE open_api_keys SET last_used_at = CURRENT_TIMESTAMP WHERE id = ?", (row[0],))
            self.db.conn.commit()
        return {"key_id": row[0], "key_name": row[1]}

    def list_keys(self) -> List[Dict[str, Any]]:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                "SELECT id, name, key_prefix, created_at, last_used_at, revoked FROM open_api_keys ORDER BY id DESC"
            )
            return [
                {"id": r[0], "name": r[1], "key_prefix": r[2], "created_at": str(r[3] or ""),
                 "last_used_at": str(r[4]) if r[4] else None, "revoked": bool(r[5])}
                for r in c.fetchall()
            ]

    def revoke_key(self, key_id: int) -> bool:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute("UPDATE open_api_keys SET revoked = 1 WHERE id = ?", (key_id,))
            self.db.conn.commit()
            return c.rowcount > 0

    # ---------- profiles ----------
    @staticmethod
    def _profile_row(r) -> Dict[str, Any]:
        return {"id": r[0], "name": r[1], "description": r[2] or "", "config": json.loads(r[3] or "{}"),
                "created_at": str(r[4] or ""), "updated_at": str(r[5] or "")}

    def list_profiles(self) -> List[Dict[str, Any]]:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute("SELECT id, name, description, config, created_at, updated_at FROM publish_profiles ORDER BY id")
            return [self._profile_row(r) for r in c.fetchall()]

    def get_profile(self, profile_id: int) -> Optional[Dict[str, Any]]:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                "SELECT id, name, description, config, created_at, updated_at FROM publish_profiles WHERE id = ?",
                (profile_id,),
            )
            r = c.fetchone()
            return self._profile_row(r) if r else None

    def get_profile_by_name(self, name: str) -> Optional[Dict[str, Any]]:
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                "SELECT id, name, description, config, created_at, updated_at FROM publish_profiles WHERE name = ?",
                (name,),
            )
            r = c.fetchone()
            return self._profile_row(r) if r else None

    def create_profile(self, name: str, description: str, config: Dict[str, Any]) -> int:
        self.ensure_tables() if self._ready else None
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                "INSERT INTO publish_profiles (name, description, config) VALUES (?, ?, ?)",
                (name, description or "", json.dumps(config, ensure_ascii=False)),
            )
            self.db.conn.commit()
            return c.lastrowid

    def update_profile(self, profile_id: int, name: Optional[str], description: Optional[str],
                       config: Optional[Dict[str, Any]]) -> bool:
        cur = self.get_profile(profile_id)
        if not cur:
            return False
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                "UPDATE publish_profiles SET name=?, description=?, config=?, updated_at=CURRENT_TIMESTAMP WHERE id=?",
                (name or cur["name"], cur["description"] if description is None else description,
                 json.dumps(config if config is not None else cur["config"], ensure_ascii=False), profile_id),
            )
            self.db.conn.commit()
        return True

    def delete_profile(self, profile_id: int) -> bool:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute("DELETE FROM publish_profiles WHERE id = ?", (profile_id,))
            self.db.conn.commit()
            return c.rowcount > 0

    # ---------- catalog ----------
    _CAT_COLS = (
        "id", "cookie_id", "raw_title", "description", "price", "delivery_content", "image_url",
        "profile_id", "pipeline_json", "prepared_title", "prepared_description", "prepared_cover_path",
        "cover_source", "prepared_at", "compliance_level", "status", "item_id", "error", "created_at", "published_at",
    )

    def _cat_row(self, r) -> Dict[str, Any]:
        d = dict(zip(self._CAT_COLS, r))
        d["created_at"] = str(d["created_at"] or "")
        d["published_at"] = str(d["published_at"]) if d["published_at"] else None
        d["prepared_at"] = str(d["prepared_at"]) if d["prepared_at"] else None
        d["cover_source"] = str(d.get("cover_source") or "")
        try:
            d["pipeline"] = json.loads(d["pipeline_json"]) if d.get("pipeline_json") else None
        except Exception:
            d["pipeline"] = None
        d["has_prepared_cover"] = bool(d.get("prepared_cover_path"))
        return d

    def add_catalog_entry(
        self,
        cookie_id: str,
        raw_title: str,
        price: float,
        delivery_content: str = "",
        image_url: str = "",
        description: str = "",
        profile_id: Optional[int] = None,
        compliance_level: str = "GREEN",
        status: str = "ready",
        pipeline: Optional[Dict[str, Any]] = None,
    ) -> int:
        self.ensure_tables()
        pipe_str = json.dumps(pipeline, ensure_ascii=False) if pipeline else ""
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                """INSERT INTO product_catalog (cookie_id, raw_title, description, price, delivery_content,
                   image_url, profile_id, pipeline_json, compliance_level, status)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (cookie_id, raw_title, description, price, delivery_content, image_url, profile_id,
                 pipe_str, compliance_level, status),
            )
            self.db.conn.commit()
            return c.lastrowid

    def save_catalog_prepared(
        self,
        entry_id: int,
        prepared_title: str,
        prepared_description: str,
        prepared_cover_path: str = "",
        compliance_level: str = "GREEN",
        status: str = "ready",
        cover_source: str = "",
    ) -> None:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                """UPDATE product_catalog
                   SET prepared_title=?, prepared_description=?, prepared_cover_path=?, cover_source=?,
                       compliance_level=?, status=?, error='', prepared_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (prepared_title, prepared_description, prepared_cover_path, cover_source,
                 compliance_level, status, entry_id),
            )
            self.db.conn.commit()

    def update_catalog_cover(self, entry_id: int, prepared_cover_path: str, cover_source: str) -> None:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                """UPDATE product_catalog
                   SET prepared_cover_path=?, cover_source=?, prepared_at=CURRENT_TIMESTAMP
                   WHERE id=?""",
                (prepared_cover_path, cover_source, entry_id),
            )
            self.db.conn.commit()

    def count_gemini_ready(self, cookie_id: str) -> int:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                "SELECT COUNT(*) FROM product_catalog WHERE cookie_id=? AND status='ready' AND cover_source='gemini_ready'",
                (cookie_id,),
            )
            return int(c.fetchone()[0])

    def next_gemini_pending_entry(
        self, cookie_id: str, prioritize_low_price: bool = False
    ) -> Optional[Dict[str, Any]]:
        self.ensure_tables()
        order_clause = "ORDER BY price ASC, id ASC" if prioritize_low_price else "ORDER BY id ASC"
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                f"SELECT {', '.join(self._CAT_COLS)} FROM product_catalog "
                "WHERE cookie_id=? AND status='ready' AND cover_source='gemini_pending' "
                f"{order_clause} LIMIT 1",
                (cookie_id,),
            )
            r = c.fetchone()
            return self._cat_row(r) if r else None

    def update_catalog_prepared_text(
        self,
        entry_id: int,
        prepared_title: str,
        prepared_description: str,
        price: Optional[float] = None,
        delivery_content: Optional[str] = None,
        status: Optional[str] = None,
    ) -> bool:
        self.ensure_tables()
        sets = ["prepared_title=?", "prepared_description=?"]
        params: list = [prepared_title, prepared_description]
        if price is not None:
            sets.append("price=?")
            params.append(float(price))
        if delivery_content is not None:
            sets.append("delivery_content=?")
            params.append(delivery_content)
        if status in ("draft", "ready"):
            sets.append("status=?")
            params.append(status)
        params.append(entry_id)
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(f"UPDATE product_catalog SET {', '.join(sets)} WHERE id=?", tuple(params))
            self.db.conn.commit()
            return c.rowcount > 0

    def list_catalog(self, cookie_id: Optional[str] = None, status: Optional[str] = None,
                     limit: int = 200) -> List[Dict[str, Any]]:
        self.ensure_tables()
        sql = f"SELECT {', '.join(self._CAT_COLS)} FROM product_catalog WHERE 1=1"
        params: list = []
        if cookie_id:
            sql += " AND cookie_id = ?"
            params.append(cookie_id)
        if status:
            sql += " AND status = ?"
            params.append(status)
        sql += " ORDER BY id LIMIT ?"
        params.append(limit)
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(sql, tuple(params))
            return [self._cat_row(r) for r in c.fetchall()]

    def get_catalog_entry(self, entry_id: int) -> Optional[Dict[str, Any]]:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(f"SELECT {', '.join(self._CAT_COLS)} FROM product_catalog WHERE id = ?", (entry_id,))
            r = c.fetchone()
            return self._cat_row(r) if r else None

    def find_catalog_by_item_id(self, cookie_id: str, item_id: str) -> Optional[Dict[str, Any]]:
        """按账号与线上 item_id 反查货盘条目（用于售出后自动补发同款）。"""
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                f"SELECT {', '.join(self._CAT_COLS)} FROM product_catalog "
                "WHERE cookie_id = ? AND item_id = ? ORDER BY id DESC LIMIT 1",
                (str(cookie_id), str(item_id)),
            )
            r = c.fetchone()
            return self._cat_row(r) if r else None

    def update_catalog_status(self, entry_id: int, status: str, item_id: Optional[str] = None,
                              error: str = "") -> None:
        with self.db.lock:
            c = self.db.conn.cursor()
            if status == "published":
                c.execute(
                    "UPDATE product_catalog SET status=?, item_id=?, error='', published_at=CURRENT_TIMESTAMP WHERE id=?",
                    (status, item_id, entry_id),
                )
            else:
                c.execute("UPDATE product_catalog SET status=?, error=? WHERE id=?", (status, error[:500], entry_id))
            self.db.conn.commit()

    def delete_catalog_entry(self, entry_id: int) -> bool:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute("DELETE FROM product_catalog WHERE id = ?", (entry_id,))
            self.db.conn.commit()
            return c.rowcount > 0

    def count_published_today(self, cookie_id: str) -> int:
        self.ensure_tables()
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                "SELECT COUNT(*) FROM product_catalog WHERE cookie_id=? AND status='published' "
                "AND date(published_at, 'localtime') = date('now', 'localtime')",
                (cookie_id,),
            )
            return int(c.fetchone()[0])

    def last_published_epoch(self, cookie_id: str) -> Optional[float]:
        with self.db.lock:
            c = self.db.conn.cursor()
            c.execute(
                "SELECT strftime('%s', MAX(published_at)) FROM product_catalog WHERE cookie_id=? AND status='published'",
                (cookie_id,),
            )
            r = c.fetchone()
            return float(r[0]) if r and r[0] else None
