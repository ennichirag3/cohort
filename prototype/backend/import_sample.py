import json
import os
from pathlib import Path

from dotenv import load_dotenv
from graph_store import graph_store

try:
    from neo4j import GraphDatabase
except ImportError:  # pragma: no cover
    GraphDatabase = None


def import_data(tx, data):
    """Batched Neo4j Cypher import using UNWIND to avoid N+1 round-trips."""
    repo = data["repository"]
    repo_id = repo["id"]

    tx.run(
        """
        MERGE (r:Repository {id: $id})
        SET r.name = $name,
            r.source_url = $source_url,
            r.url = $source_url
        """,
        id=repo_id,
        name=repo["name"],
        source_url=repo.get("source_url"),
    )

    commits = data.get("commits", [])
    if commits:
        commit_rows = [
            {
                "id": c["id"],
                "message": c.get("message", ""),
                "date": c.get("committed_at"),
                "author": c.get("author_login"),
                "source_url": c.get("source_url"),
                "files": [
                    {"id": f"{repo_id}:{path}", "path": path}
                    for path in c.get("files", [])
                ],
            }
            for c in commits
        ]
        tx.run(
            """
            MATCH (r:Repository {id: $repo_id})
            UNWIND $rows AS row
            MERGE (c:Commit {id: row.id})
            SET c.message = row.message,
                c.date = row.date,
                c.author = row.author,
                c.source_url = row.source_url,
                c.url = row.source_url
            MERGE (r)-[:HAS_COMMIT]->(c)
            FOREACH (_ IN CASE WHEN row.author IS NOT NULL THEN [1] ELSE [] END |
                MERGE (d:Developer {id: 'github:' + row.author})
                SET d.login = row.author
                MERGE (c)-[:AUTHORED_BY]->(d)
            )
            FOREACH (file IN row.files |
                MERGE (f:File {id: file.id})
                SET f.path = file.path
                MERGE (c)-[:CHANGED]->(f)
            )
            """,
            repo_id=repo_id,
            rows=commit_rows,
        )

    issues = data.get("issues", [])
    if issues:
        issue_rows = [
            {
                "id": i["id"],
                "title": i.get("title", ""),
                "body": i.get("body") or i.get("body_excerpt", ""),
                "author": i.get("author_login"),
                "created_at": i.get("created_at"),
                "source_url": i.get("source_url"),
            }
            for i in issues
        ]
        tx.run(
            """
            MATCH (r:Repository {id: $repo_id})
            UNWIND $rows AS row
            MERGE (i:Issue {id: row.id})
            SET i.title = row.title,
                i.body = row.body,
                i.author = row.author,
                i.created_at = row.created_at,
                i.source_url = row.source_url,
                i.url = row.source_url
            MERGE (r)-[:HAS_ISSUE]->(i)
            """,
            repo_id=repo_id,
            rows=issue_rows,
        )

    pull_requests = data.get("pull_requests", [])
    if pull_requests:
        pr_rows = [
            {
                "id": p["id"],
                "title": p.get("title", ""),
                "body": p.get("body", ""),
                "author": p.get("author_login"),
                "source_url": p.get("source_url"),
                "created_at": p.get("created_at"),
                "merged_at": p.get("merged_at"),
                "commit_ids": p.get("commit_ids", []),
                "issue_ids": p.get("issue_ids", []),
            }
            for p in pull_requests
        ]
        tx.run(
            """
            MATCH (r:Repository {id: $repo_id})
            UNWIND $rows AS row
            MERGE (p:PullRequest {id: row.id})
            SET p.title = row.title,
                p.body = row.body,
                p.author = row.author,
                p.source_url = row.source_url,
                p.url = row.source_url,
                p.created_at = row.created_at,
                p.merged_at = row.merged_at
            MERGE (r)-[:HAS_PULL_REQUEST]->(p)
            """,
            repo_id=repo_id,
            rows=pr_rows,
        )
        tx.run(
            """
            UNWIND $rows AS row
            MATCH (p:PullRequest {id: row.id})
            UNWIND row.commit_ids AS commit_id
            MATCH (c:Commit {id: commit_id})
            MERGE (p)-[:INCLUDES_COMMIT]->(c)
            """,
            rows=pr_rows,
        )
        tx.run(
            """
            UNWIND $rows AS row
            MATCH (p:PullRequest {id: row.id})
            UNWIND row.issue_ids AS issue_id
            MATCH (i:Issue {id: issue_id})
            MERGE (p)-[:REFERENCES_ISSUE]->(i)
            """,
            rows=pr_rows,
        )


def import_repository_data(data):
    """Import one normalized repository dataset into the always-on local store
    and optionally mirror to Neo4j if configured and reachable.
    """
    graph_store.import_repository_data(data)

    load_dotenv(Path(__file__).with_name(".env"))
    uri = os.getenv("NEO4J_URI")
    username = os.getenv("NEO4J_USERNAME") or os.getenv("NEO4J_USER")
    password = os.getenv("NEO4J_PASSWORD")

    if GraphDatabase is not None and all([uri, username, password]):
        try:
            driver = GraphDatabase.driver(
                uri,
                auth=(username, password),
                connection_timeout=3.0,
            )
            try:
                with driver.session() as session:
                    session.execute_write(import_data, data)
            finally:
                driver.close()
        except Exception as exc:
            print(f"Optional Neo4j mirror skipped ({exc}). Local graph store is up to date.")


def main():
    data_path = Path(__file__).parent / "data" / "pallets_click_final.json"
    with data_path.open(encoding="utf-8") as file:
        data = json.load(file)

    import_repository_data(data)
    print("Final GitHub dataset imported into graph store.")


if __name__ == "__main__":
    main()
