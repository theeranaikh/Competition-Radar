import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Literal

from search_verify import Competition, name_key, url_key


@dataclass(frozen=True)
class Forum:
    guild_id: int
    forum_channel_id: int
    tag_ids: dict[str, int]


@dataclass(frozen=True)
class Post:
    id: int
    competition: Competition
    thread_id: int | None
    status: Literal["active", "deleted"]
    near_deadline: bool


def identities(event: Competition) -> set[str]:
    return {"name:" + name_key(event.name), "url:" + url_key(event.source_url),
            "url:" + url_key(event.registration_url)}


class Database:
    def __init__(self, path: str):
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript("""
            PRAGMA foreign_keys = ON;
            CREATE TABLE IF NOT EXISTS forums (
                guild_id INTEGER PRIMARY KEY,
                forum_channel_id INTEGER NOT NULL,
                tag_ids TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY,
                guild_id INTEGER NOT NULL REFERENCES forums(guild_id),
                thread_id INTEGER UNIQUE,
                deadline_date TEXT,
                status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'deleted')),
                near_deadline INTEGER NOT NULL DEFAULT 0,
                event TEXT NOT NULL,
                UNIQUE (guild_id, id)
            );
            CREATE TABLE IF NOT EXISTS identities (
                guild_id INTEGER NOT NULL,
                value TEXT NOT NULL,
                post_id INTEGER NOT NULL,
                PRIMARY KEY (guild_id, value),
                FOREIGN KEY (guild_id, post_id) REFERENCES posts(guild_id, id)
            );
        """)

    def close(self) -> None:
        self.connection.close()

    def forums(self) -> list[Forum]:
        with closing(self.connection.execute("SELECT * FROM forums")) as rows:
            return [Forum(row["guild_id"], row["forum_channel_id"], json.loads(row["tag_ids"])) for row in rows]

    def save_forum(self, forum: Forum) -> None:
        with self.connection:
            self.connection.execute("""
                INSERT INTO forums VALUES (?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    forum_channel_id = excluded.forum_channel_id, tag_ids = excluded.tag_ids
            """, (forum.guild_id, forum.forum_channel_id, json.dumps(forum.tag_ids)))

    @staticmethod
    def post(row: sqlite3.Row) -> Post:
        return Post(row["id"], Competition.model_validate_json(row["event"]),
                    row["thread_id"], row["status"], bool(row["near_deadline"]))

    def active(self, guild_id: int) -> list[Post]:
        with closing(self.connection.execute(
            "SELECT * FROM posts WHERE guild_id = ? AND status = 'active'", (guild_id,)
        )) as rows:
            return [self.post(row) for row in rows]

    def reserve(self, guild_id: int, event: Competition) -> tuple[Post | None, bool]:
        keys = identities(event)
        marks = ", ".join("?" for _ in keys)
        with self.connection:
            # Serialize lookup and reservation even when two SQLite connections attempt it.
            self.connection.execute("BEGIN IMMEDIATE")
            rows = self.connection.execute(f"""
                SELECT DISTINCT posts.* FROM posts JOIN identities ON posts.id = identities.post_id
                WHERE identities.guild_id = ? AND identities.value IN ({marks})
            """, (guild_id, *keys)).fetchall()
            if len(rows) > 1:
                return None, False
            if rows:
                return self.post(rows[0]), False
            cursor = self.connection.execute(
                "INSERT INTO posts (guild_id, deadline_date, event) VALUES (?, ?, ?)",
                (guild_id, self.deadline(event), event.model_dump_json()),
            )
            self.connection.executemany(
                "INSERT INTO identities VALUES (?, ?, ?)",
                [(guild_id, key, cursor.lastrowid) for key in keys],
            )
            return Post(cursor.lastrowid, event, None, "active", False), True

    @staticmethod
    def deadline(event: Competition) -> str | None:
        return event.deadline_date.isoformat() if event.deadline_date else None

    def save_post(self, post_id: int, event: Competition, thread_id: int, near: bool) -> None:
        with self.connection:
            self.connection.executemany("""
                INSERT INTO identities (guild_id, value, post_id)
                SELECT guild_id, ?, id FROM posts WHERE id = ?
                ON CONFLICT(guild_id, value) DO NOTHING
            """, [(key, post_id) for key in identities(event)])
            self.connection.execute("""
                UPDATE posts SET event = ?, deadline_date = ?, thread_id = ?, near_deadline = ?
                WHERE id = ? AND status = 'active'
            """, (event.model_dump_json(), self.deadline(event), thread_id, int(near), post_id))

    def mark_deleted(self, post_id: int) -> None:
        with self.connection:
            self.connection.execute("UPDATE posts SET status = 'deleted' WHERE id = ?", (post_id,))
