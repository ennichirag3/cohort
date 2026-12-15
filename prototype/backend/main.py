import re
import time
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from fetch_github_data import fetch_repository_dataset
from graph_store import graph_store
from import_sample import import_repository_data
from rag_pipeline import rag_pipeline


# 1. Define explicit response models with descriptive fields
class MessageResponse(BaseModel):
    message: str = Field(..., example="Welcome to CodeInsight API")
    status: str = Field(..., example="active")


class HealthResponse(BaseModel):
    status: str = Field(..., example="healthy")
    database: str = Field(default="postgresql (persistent)", example="postgresql (persistent)")
    stats: dict = Field(default_factory=dict)


class QueryRequest(BaseModel):
    question: str = Field(..., example="Why does Click handle empty strings or shell completion?")
    repository: str | None = Field(
        default=None,
        max_length=200,
        example="pallets/click",
        description="Optional owner/repo filter. When omitted, evidence is searched across all imported repositories.",
    )


class RepositoryImportRequest(BaseModel):
    repository: str = Field(
        ...,
        min_length=3,
        max_length=500,
        example="https://github.com/pallets/click",
    )


class QueryResponse(BaseModel):
    answer: str
    sources: list[dict] = Field(default_factory=list)


# 2. Instantiate the app with rich metadata
app = FastAPI(
    title="CodeInsight API",
    description="Backend API services for CodeInsight Evidence Engine & Graph Explorer.",
    version="1.1.0",
    docs_url=None,
)

# 3. Enable CORS middleware to allow communication from frontend (port 5500 and hosted)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://cohort-do0y.onrender.com",
        "http://localhost:5500",
        "http://127.0.0.1:5500",
    ],
    allow_origin_regex=r"https://.*\.onrender\.com|http://(localhost|127\.0\.0\.1)(:\d+)?",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# 4. Define standard endpoints
@app.get(
    "/",
    tags=["Root"],
    summary="Root Welcome Endpoint",
    description="Returns a welcoming status message confirming that the CodeInsight API backend is online and active.",
    response_model=MessageResponse,
)
async def read_root():
    return {"message": "Welcome to CodeInsight API", "status": "active"}


@app.get(
    "/health",
    tags=["System"],
    summary="System Health Check",
    description="Performs a lightweight health check on the FastAPI application server and graph database.",
    response_model=HealthResponse,
)
async def health_check():
    healthy = graph_store.is_healthy()
    return {
        "status": "healthy" if healthy else "degraded",
        "database": graph_store.backend_name,
        "stats": graph_store.stats() if healthy else {},
    }


def parse_public_github_repository(value: str) -> tuple[str, str]:
    """Accept an owner/repo slug or HTTPS GitHub repository URL."""
    value = value.strip()
    if value.startswith("https://") or value.startswith("http://"):
        parsed = urlsplit(value)
        if (
            parsed.scheme != "https"
            or parsed.hostname != "github.com"
            or parsed.netloc.lower() != "github.com"
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise HTTPException(
                status_code=422,
                detail="Enter a public GitHub repository URL such as https://github.com/owner/repo.",
            )
        parts = [part for part in parsed.path.strip("/").split("/") if part]
        if len(parts) != 2:
            raise HTTPException(
                status_code=422,
                detail="Use the repository URL only; remove tabs such as /issues or /pulls.",
            )
        owner, repo = parts
        if repo.endswith(".git"):
            repo = repo[:-4]
    else:
        parts = value.strip("/").split("/")
        if len(parts) != 2:
            raise HTTPException(
                status_code=422,
                detail="Enter owner/repo or a URL like https://github.com/owner/repo.",
            )
        owner, repo = parts
        if repo.endswith(".git"):
            repo = repo[:-4]

    if not re.fullmatch(r"[A-Za-z0-9_.-]+", owner) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+", repo
    ):
        raise HTTPException(
            status_code=422,
            detail="The GitHub owner or repository name contains unsupported characters.",
        )
    return owner, repo


@app.post(
    "/api/repositories",
    tags=["GitHub Ingestion"],
    summary="Import a public GitHub repository",
    description=(
        "Concurrently fetches a bounded window of recent public commits, merged pull requests, "
        "and issues, then imports them into the always-on graph database."
    ),
)
def add_github_repository(body: RepositoryImportRequest):
    owner, repo = parse_public_github_repository(body.repository)
    started_at = time.perf_counter()

    try:
        data, request_count = fetch_repository_dataset(
            owner,
            repo,
            commits=20,
            pull_requests=10,
            issues=15,
            commit_details=8,
            linked_issue_details=5,
        )
        import_repository_data(data)
    except RuntimeError as exc:
        message = str(exc)
        status_code = 404 if "could not find" in message.lower() else 502
        raise HTTPException(status_code=status_code, detail=message) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Could not save repository data: {exc}",
        ) from exc

    elapsed = round(time.perf_counter() - started_at, 2)
    return {
        "status": "imported",
        "repository": data["repository"]["id"],
        "counts": {
            "commits": len(data.get("commits", [])),
            "pull_requests": len(data.get("pull_requests", [])),
            "issues": len(data.get("issues", [])),
        },
        "api_requests": request_count,
        "elapsed_seconds": elapsed,
        "message": f"Imported recent public history for {owner}/{repo} in {elapsed}s.",
    }


# 5. Main GraphRAG Query Endpoint
@app.post(
    "/api/ask",
    tags=["GraphRAG"],
    summary="Execute Architectural Query",
    description="Searches the graph store for evidence related to the question, optionally limited to one imported repository.",
    response_model=QueryResponse,
)
def ask_question(body: QueryRequest):
    try:
        evidence = rag_pipeline.fetch_graph_evidence(
            body.question,
            repository=body.repository,
        )
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Could not retrieve evidence from graph store: {exc}",
        ) from exc

    sources = []
    for record in evidence:
        detail = (
            record.get("detail")
            or record.get("summary")
            or record.get("description")
            or record.get("message")
            or record.get("body")
            or ""
        )
        title = (
            record.get("title")
            or (detail.splitlines()[0][:180] if detail else None)
            or str(record.get("identifier", "Graph evidence"))
        )

        sources.append(
            {
                "type": record.get("entity_type", "Evidence"),
                "title": title,
                "url": record.get("source_url") or record.get("url"),
                "excerpt": detail or title,
                "detail": detail or title,
                "identifier": str(record.get("identifier", "")),
                "repository": record.get("repository") or body.repository or "",
                "match_reason": record.get("match_reason", "Direct keyword match"),
                "author": record.get("author", "Unknown"),
                "date": str(record.get("date", "N/A")),
            }
        )

    if not sources:
        answer = (
            "I couldn't find matching evidence in the graph database. "
            "Try asking with specific words that appear in a commit, issue, or pull request."
        )
    else:
        direct_count = sum(
            source["match_reason"] == "Direct keyword match"
            for source in sources
        )
        related_count = len(sources) - direct_count
        answer = (
            f"I found {direct_count} direct text match(es) and "
            f"{related_count} linked context record(s) in the graph database. "
            "Review the sources for supporting evidence."
        )

    return {"answer": answer, "sources": sources}


# 6. Live Graph Explorer endpoint backed by always-on graph store
@app.get(
    "/api/graph",
    tags=["GraphRAG"],
    summary="Get Knowledge Graph Topology",
    description="Retrieves graph nodes and relationships for Graph Explorer.",
)
def get_graph_topology(
    q: str | None = None,
    focus: str | None = Query(default=None, max_length=2000),
):
    try:
        return graph_store.get_topology(search_term=q, focus=focus, limit=150)
    except Exception as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Could not load the knowledge graph: {exc}",
        ) from exc


# 7. Keep the backend docs URL as a same-tab entry point to the frontend documentation page.
@app.get("/docs", include_in_schema=False)
async def custom_swagger_ui_html():
    return RedirectResponse(url="https://cohort-do0y.onrender.com/docs.html", status_code=307)
