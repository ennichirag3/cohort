"""Persistent graph store backed by PostgreSQL (when DATABASE_URL is set)
with an automatic local SQLite fallback for zero-config development.

Using PostgreSQL with a connection pool keeps data persistent across server
restarts/redeploys (no ephemeral disk resets) while keeping queries fast.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional

from dotenv import load_dotenv

try:
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool
except ImportError:  # pragma: no cover - optional if psycopg is not installed
    dict_row = None
    ConnectionPool = None


load_dotenv(Path(__file__).with_name(".env"))

DEFAULT_DB_PATH = Path(__file__).parent / "data" / "codeinsight_graph.db"
DEFAULT_SEED_PATH = Path(__file__).parent / "data" / "pallets_click_final.json"

RELATION_PRIORITY = {
    "HAS_PULL_REQUEST": 0,
    "HAS_ISSUE": 1,
    "HAS_COMMIT": 2,
    "INCLUDES_COMMIT": 3,
    "REFERENCES_ISSUE": 4,
    "CHANGED": 5,
    "AUTHORED_BY": 6,
}


def _normalize_postgres_url(url: str) -> str:
    url = url.strip()
    if url.startswith("postgres://"):
        return "postgresql://" + url[len("postgres://") :]
    return url


class GraphStore:
    """Thread-safe graph database using pooled PostgreSQL or local SQLite."""

    def __init__(
        self,
        database_url: str | None = None,
        db_path: str | Path | None = None,
    ) -> None:
        raw_pg_url = database_url if database_url is not None else (
            os.getenv("DATABASE_URL") or os.getenv("POSTGRES_URL") or ""
        )
        self.postgres_url = _normalize_postgres_url(raw_pg_url) if raw_pg_url.strip() else ""
        self.use_postgres = bool(self.postgres_url)
        self.backend_name = "postgresql (persistent)" if self.use_postgres else "sqlite-graph (local)"

        self._lock = threading.Lock()
        self._pool: Optional[Any] = None

        if self.use_postgres:
            if ConnectionPool is None or dict_row is None:
                raise RuntimeError(
                    "DATABASE_URL is set, but psycopg/psycopg_pool is not installed. "
                    "Install psycopg[binary] and psycopg_pool."
                )
            self._pool = ConnectionPool(
                conninfo=self.postgres_url,
                min_size=1,
                max_size=10,
                kwargs={"row_factory": dict_row, "connect_timeout": 10},
                open=True,
            )
            self.db_path = None
        else:
            configured = db_path or os.getenv("GRAPH_DB_PATH") or DEFAULT_DB_PATH
            self.db_path = Path(configured)
            self.db_path.parent.mkdir(parents=True, exist_ok=True)

        self._init_schema()
        self._seed_if_empty()

    def _sql(self, query: str) -> str:
        return query.replace("?", "%s") if self.use_postgres else query

    @contextmanager
    def _connect(self) -> Iterator[Any]:
        if self.use_postgres:
            assert self._pool is not None
            with self._pool.connection() as conn:
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            return

        conn = sqlite3.connect(
            str(self.db_path),
            timeout=10.0,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        statements = [
            """
            CREATE TABLE IF NOT EXISTS nodes (
                id TEXT PRIMARY KEY,
                type TEXT NOT NULL,
                label TEXT DEFAULT '',
                title TEXT DEFAULT '',
                message TEXT DEFAULT '',
                body TEXT DEFAULT '',
                author TEXT DEFAULT 'Unknown',
                date TEXT DEFAULT '',
                url TEXT DEFAULT '',
                path TEXT DEFAULT '',
                repository TEXT DEFAULT ''
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_nodes_type ON nodes(type)",
            "CREATE INDEX IF NOT EXISTS idx_nodes_repo ON nodes(repository)",
            """
            CREATE TABLE IF NOT EXISTS edges (
                source TEXT NOT NULL,
                target TEXT NOT NULL,
                relation TEXT NOT NULL,
                PRIMARY KEY (source, relation, target)
            )
            """,
            "CREATE INDEX IF NOT EXISTS idx_edges_source ON edges(source)",
            "CREATE INDEX IF NOT EXISTS idx_edges_target ON edges(target)",
            "CREATE INDEX IF NOT EXISTS idx_edges_rel ON edges(relation)",
        ]
        with self._lock, self._connect() as conn:
            for stmt in statements:
                conn.execute(stmt)

    def _seed_if_empty(self) -> None:
        """Auto-seed with bundled sample dataset only when the database is empty."""
        if not DEFAULT_SEED_PATH.exists():
            return
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM nodes").fetchone()
            count = row["cnt"] if isinstance(row, dict) else row[0]
            if count > 0:
                return
        try:
            with DEFAULT_SEED_PATH.open(encoding="utf-8") as seed_file:
                data = json.load(seed_file)
            self.import_repository_data(data)
        except Exception as exc:
            print(f"Warning: failed to auto-seed graph database: {exc}")

    def is_healthy(self) -> bool:
        try:
            with self._connect() as conn:
                conn.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False

    def stats(self) -> Dict[str, int]:
        with self._connect() as conn:
            n_row = conn.execute("SELECT COUNT(*) AS cnt FROM nodes").fetchone()
            e_row = conn.execute("SELECT COUNT(*) AS cnt FROM edges").fetchone()
            r_row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM nodes WHERE type = 'Repository'"
            ).fetchone()
        return {
            "repositories": r_row["cnt"] if isinstance(r_row, dict) else r_row[0],
            "nodes": n_row["cnt"] if isinstance(n_row, dict) else n_row[0],
            "edges": e_row["cnt"] if isinstance(e_row, dict) else e_row[0],
        }

    def import_repository_data(self, data: Dict[str, Any]) -> None:
        """Batch-upsert a normalized repository dataset in a single transaction."""
        repo = data["repository"]
        repo_id = repo["id"]
        repo_url = repo.get("source_url") or repo.get("url") or ""

        nodes_to_upsert: List[tuple] = [
            (
                repo_id,
                "Repository",
                repo.get("name") or repo_id,
                repo.get("name") or repo_id,
                "",
                "",
                "Repository",
                "",
                repo_url,
                "",
                repo_id.lower(),
            )
        ]
        edges_to_upsert: List[tuple] = []

        for commit in data.get("commits", []):
            commit_id = commit["id"]
            message = commit.get("message") or ""
            author = commit.get("author_login") or "Unknown"
            committed_at = commit.get("committed_at") or ""
            commit_url = commit.get("source_url") or commit.get("url") or ""

            nodes_to_upsert.append(
                (
                    commit_id,
                    "Commit",
                    message.splitlines()[0][:120] if message else commit_id,
                    "",
                    message,
                    "",
                    author,
                    committed_at,
                    commit_url,
                    "",
                    repo_id.lower(),
                )
            )
            edges_to_upsert.append((repo_id, commit_id, "HAS_COMMIT"))

            raw_author = commit.get("author_login")
            if raw_author:
                dev_id = f"github:{raw_author}"
                nodes_to_upsert.append(
                    (
                        dev_id,
                        "Developer",
                        raw_author,
                        raw_author,
                        "",
                        "",
                        raw_author,
                        "",
                        f"https://github.com/{raw_author}",
                        "",
                        repo_id.lower(),
                    )
                )
                edges_to_upsert.append((commit_id, dev_id, "AUTHORED_BY"))

            for file_path in commit.get("files", []):
                file_id = f"{repo_id}:{file_path}"
                nodes_to_upsert.append(
                    (
                        file_id,
                        "File",
                        file_path,
                        file_path,
                        "",
                        "",
                        "Unknown",
                        "",
                        "",
                        file_path,
                        repo_id.lower(),
                    )
                )
                edges_to_upsert.append((commit_id, file_id, "CHANGED"))

        for issue in data.get("issues", []):
            issue_id = issue["id"]
            title = issue.get("title") or ""
            body = issue.get("body") or issue.get("body_excerpt") or ""
            author = issue.get("author_login") or "Unknown"
            created_at = issue.get("created_at") or ""
            issue_url = issue.get("source_url") or issue.get("url") or ""

            nodes_to_upsert.append(
                (
                    issue_id,
                    "Issue",
                    title or issue_id,
                    title,
                    "",
                    body,
                    author,
                    created_at,
                    issue_url,
                    "",
                    repo_id.lower(),
                )
            )
            edges_to_upsert.append((repo_id, issue_id, "HAS_ISSUE"))

        for pr in data.get("pull_requests", []):
            pr_id = pr["id"]
            title = pr.get("title") or ""
            body = pr.get("body") or ""
            author = pr.get("author_login") or "Unknown"
            pr_date = pr.get("merged_at") or pr.get("created_at") or ""
            pr_url = pr.get("source_url") or pr.get("url") or ""

            nodes_to_upsert.append(
                (
                    pr_id,
                    "PullRequest",
                    title or pr_id,
                    title,
                    "",
                    body,
                    author,
                    pr_date,
                    pr_url,
                    "",
                    repo_id.lower(),
                )
            )
            edges_to_upsert.append((repo_id, pr_id, "HAS_PULL_REQUEST"))

            for commit_id in pr.get("commit_ids", []):
                edges_to_upsert.append((pr_id, commit_id, "INCLUDES_COMMIT"))

            for issue_id in pr.get("issue_ids", []):
                edges_to_upsert.append((pr_id, issue_id, "REFERENCES_ISSUE"))

        node_sql = self._sql(
            """
            INSERT INTO nodes (
                id, type, label, title, message, body,
                author, date, url, path, repository
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                type = excluded.type,
                label = excluded.label,
                title = excluded.title,
                message = excluded.message,
                body = excluded.body,
                author = excluded.author,
                date = excluded.date,
                url = excluded.url,
                path = excluded.path,
                repository = excluded.repository
            """
        )
        edge_sql = self._sql(
            """
            INSERT INTO edges (source, target, relation)
            VALUES (?, ?, ?)
            ON CONFLICT (source, relation, target) DO NOTHING
            """
        )

        with self._lock, self._connect() as conn:
            if self.use_postgres:
                with conn.cursor() as cur:
                    cur.executemany(node_sql, nodes_to_upsert)
                    cur.executemany(edge_sql, edges_to_upsert)
            else:
                conn.executemany(node_sql, nodes_to_upsert)
                conn.executemany(edge_sql, edges_to_upsert)

    @staticmethod
    def _repo_from_id(node_id: str, fallback: str = "") -> str:
        if "@" in node_id:
            return node_id.split("@", 1)[0]
        if "#" in node_id:
            return node_id.split("#", 1)[0]
        return fallback

    def search_evidence(
        self,
        keywords: List[str],
        repository: Optional[str] = None,
        limit: int = 10,
    ) -> List[Dict[str, Any]]:
        """Search Commit, PullRequest, and Issue nodes and traverse linked PR/commit context."""
        if not keywords:
            return []

        repo_filter = repository.strip().lower() if repository and repository.strip() else None
        lower_keywords = [kw.lower() for kw in keywords if kw]
        if not lower_keywords:
            return []

        sql = """
            SELECT id, type, title, message, body, author, date, url, repository
            FROM nodes
            WHERE type IN ('Commit', 'PullRequest', 'Issue')
        """
        params: List[Any] = []
        if repo_filter:
            sql += " AND (repository = ? OR lower(id) LIKE ? OR lower(id) LIKE ?)"
            params.extend([repo_filter, f"{repo_filter}@%", f"{repo_filter}#%"])

        # Push keyword pre-filtering into SQL so PostgreSQL returns only matching rows.
        kw_clauses = []
        for kw in lower_keywords:
            like = f"%{kw}%"
            kw_clauses.append(
                "(lower(message) LIKE ? OR lower(title) LIKE ? OR lower(body) LIKE ?)"
            )
            params.extend([like, like, like])
        sql += " AND (" + " OR ".join(kw_clauses) + ")"

        with self._connect() as conn:
            rows = conn.execute(self._sql(sql), params).fetchall()

        direct_records: List[Dict[str, Any]] = []
        for row in rows:
            title_text = f"{row['message'] or ''} {row['title'] or ''}".lower()
            body_text = (row["body"] or "").lower()

            match_score = 0
            for kw in lower_keywords:
                if kw in title_text:
                    match_score += 2
                elif kw in body_text:
                    match_score += 1

            if match_score <= 0:
                continue

            detail = row["message"] or row["title"] or row["body"] or ""
            direct_records.append(
                {
                    "entity_type": row["type"],
                    "identifier": row["id"],
                    "title": row["title"] or "",
                    "detail": detail,
                    "author": row["author"] or "Unknown",
                    "date": row["date"] or "Unknown Date",
                    "url": row["url"] or "",
                    "source_url": row["url"] or "",
                    "match_score": match_score,
                    "repository": self._repo_from_id(row["id"], row["repository"] or ""),
                    "match_reason": "Direct keyword match",
                }
            )

        direct_records.sort(
            key=lambda item: (item["match_score"], str(item["date"])),
            reverse=True,
        )
        direct_records = direct_records[:limit]

        matched_issue_ids = [
            rec["identifier"] for rec in direct_records if rec.get("entity_type") == "Issue"
        ]
        if matched_issue_ids:
            placeholders = ",".join("?" for _ in matched_issue_ids)
            with self._connect() as conn:
                linked_prs = conn.execute(
                    self._sql(
                        f"""
                        SELECT
                            e.target AS issue_id,
                            p.id, p.title, p.body, p.author, p.date, p.url, p.repository
                        FROM edges e
                        JOIN nodes p ON p.id = e.source
                        WHERE e.relation = 'REFERENCES_ISSUE'
                          AND e.target IN ({placeholders})
                        LIMIT 10
                        """
                    ),
                    matched_issue_ids,
                ).fetchall()

                linked_commits = conn.execute(
                    self._sql(
                        f"""
                        SELECT
                            e1.target AS issue_id,
                            e1.source AS pr_id,
                            c.id, c.message, c.author, c.date, c.url, c.repository
                        FROM edges e1
                        JOIN edges e2 ON e2.source = e1.source AND e2.relation = 'INCLUDES_COMMIT'
                        JOIN nodes c ON c.id = e2.target
                        WHERE e1.relation = 'REFERENCES_ISSUE'
                          AND e1.target IN ({placeholders})
                        LIMIT 10
                        """
                    ),
                    matched_issue_ids,
                ).fetchall()

            seen = {
                (rec.get("entity_type"), str(rec.get("identifier", "")))
                for rec in direct_records
            }
            for row in linked_prs:
                key = ("PullRequest", row["id"])
                if key not in seen:
                    seen.add(key)
                    direct_records.append(
                        {
                            "entity_type": "PullRequest",
                            "identifier": row["id"],
                            "title": row["title"] or "",
                            "detail": row["title"] or row["body"] or "",
                            "author": row["author"] or "Unknown",
                            "date": row["date"] or "Unknown Date",
                            "url": row["url"] or "",
                            "source_url": row["url"] or "",
                            "match_score": 0,
                            "repository": self._repo_from_id(row["id"], row["repository"] or ""),
                            "match_reason": f"Linked to matching issue {row['issue_id']}",
                        }
                    )
            for row in linked_commits:
                key = ("Commit", row["id"])
                if key not in seen:
                    seen.add(key)
                    direct_records.append(
                        {
                            "entity_type": "Commit",
                            "identifier": row["id"],
                            "title": "",
                            "detail": row["message"] or "",
                            "author": row["author"] or "Unknown",
                            "date": row["date"] or "Unknown Date",
                            "url": row["url"] or "",
                            "source_url": row["url"] or "",
                            "match_score": 0,
                            "repository": self._repo_from_id(row["id"], row["repository"] or ""),
                            "match_reason": f"Linked through PR {row['pr_id']} for issue {row['issue_id']}",
                        }
                    )

        return direct_records

    def get_topology(
        self,
        search_term: Optional[str] = None,
        focus: Optional[str] = None,
        limit: int = 150,
    ) -> Dict[str, Any]:
        """Return nodes and edges formatted for Graph Explorer."""
        term = search_term.strip().lower().rstrip("/") if search_term and search_term.strip() else None
        focus_ids = {
            value.strip().lower()
            for value in (focus or "").split(",")
            if value.strip()
        }

        sql = """
            SELECT
                e.source AS source_id,
                e.target AS target_id,
                e.relation AS relation,
                s.type AS source_type,
                s.label AS source_label,
                s.title AS source_title,
                s.message AS source_message,
                s.body AS source_body,
                s.author AS source_author,
                s.date AS source_date,
                s.url AS source_url,
                s.path AS source_path,
                t.type AS target_type,
                t.label AS target_label,
                t.title AS target_title,
                t.message AS target_message,
                t.body AS target_body,
                t.author AS target_author,
                t.date AS target_date,
                t.url AS target_url,
                t.path AS target_path
            FROM edges e
            JOIN nodes s ON s.id = e.source
            JOIN nodes t ON t.id = e.target
        """
        params: List[Any] = []
        if term:
            sql += """
                WHERE lower(s.id) = ?
                   OR lower(t.id) = ?
                   OR lower(s.id) LIKE ?
                   OR lower(s.id) LIKE ?
                   OR lower(s.id) LIKE ?
                   OR lower(t.id) LIKE ?
                   OR lower(t.id) LIKE ?
                   OR lower(t.id) LIKE ?
            """
            params.extend(
                [
                    term,
                    term,
                    f"{term}@%",
                    f"{term}#%",
                    f"{term}:%",
                    f"{term}@%",
                    f"{term}#%",
                    f"{term}:%",
                ]
            )

        with self._connect() as conn:
            rows = conn.execute(self._sql(sql), params).fetchall()

        sorted_rows = sorted(
            rows,
            key=lambda r: (
                0
                if (
                    r["source_id"].lower() in focus_ids
                    or r["target_id"].lower() in focus_ids
                )
                else 1,
                RELATION_PRIORITY.get(r["relation"], 7),
                r["source_type"],
                r["source_id"].lower(),
                r["target_type"],
                r["target_id"].lower(),
            ),
        )[:limit]

        nodes: List[Dict[str, Any]] = []
        edges: List[Dict[str, Any]] = []
        added_nodes = set()

        for row in sorted_rows:
            src_id = row["source_id"]
            tgt_id = row["target_id"]

            if src_id not in added_nodes:
                src_detail = (
                    row["source_message"]
                    or row["source_title"]
                    or row["source_body"]
                    or row["source_path"]
                    or ""
                )
                nodes.append(
                    {
                        "id": src_id,
                        "label": row["source_label"] or row["source_title"] or src_id,
                        "type": row["source_type"],
                        "details": {
                            "id": src_id,
                            "text": src_detail,
                            "author": row["source_author"] or "Unknown",
                            "date": row["source_date"] or "",
                            "url": row["source_url"] or "",
                            "path": row["source_path"] or "",
                        },
                    }
                )
                added_nodes.add(src_id)

            if tgt_id not in added_nodes:
                tgt_detail = (
                    row["target_message"]
                    or row["target_title"]
                    or row["target_body"]
                    or row["target_path"]
                    or ""
                )
                nodes.append(
                    {
                        "id": tgt_id,
                        "label": row["target_label"] or row["target_title"] or tgt_id,
                        "type": row["target_type"],
                        "details": {
                            "id": tgt_id,
                            "text": tgt_detail,
                            "author": row["target_author"] or "Unknown",
                            "date": row["target_date"] or "",
                            "url": row["target_url"] or "",
                            "path": row["target_path"] or "",
                        },
                    }
                )
                added_nodes.add(tgt_id)

            edges.append(
                {
                    "source": src_id,
                    "target": tgt_id,
                    "relation": row["relation"],
                }
            )

        return {"status": "connected", "nodes": nodes, "edges": edges}

    def close(self) -> None:
        if self._pool is not None:
            self._pool.close()
            self._pool = None


graph_store = GraphStore()
