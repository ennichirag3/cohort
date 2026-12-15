import re
from pathlib import Path
from typing import Any, Dict, List

from dotenv import load_dotenv
from graph_store import graph_store


# Load credentials from prototype/backend/.env, regardless of the terminal folder.
load_dotenv(Path(__file__).with_name(".env"))

NO_EVIDENCE_ANSWER = "Insufficient evidence in repository history to answer this question."

STOP_WORDS = {
    "a", "about", "an", "and", "are", "as", "at", "be", "been", "by",
    "can", "code", "does", "do", "for", "from", "had", "has", "have",
    "how", "i", "in", "is", "it", "of", "on", "or", "our", "the", "their",
    "this", "to", "was", "were", "what", "when", "where", "which", "who",
    "why", "will", "with",
}


class EvidenceRAGPipeline:
    """Find repository evidence in the always-on graph store and summarize it."""

    def __init__(self) -> None:
        self.store = graph_store

    def extract_keywords(self, question: str) -> List[str]:
        """Keep meaningful words from a natural-language question."""
        words = re.findall(r"[a-zA-Z0-9_]+", question.lower())

        keywords = [
            word
            for word in words
            if len(word) > 1
            and word not in STOP_WORDS
        ]

        return list(dict.fromkeys(keywords))

    def fetch_graph_evidence(
        self,
        question: str,
        repository: str | None = None,
    ) -> List[Dict[str, Any]]:
        """Return matching records, optionally restricted to one repository."""
        keywords = self.extract_keywords(question)
        if not keywords:
            return []

        return self.store.search_evidence(
            keywords=keywords,
            repository=repository,
            limit=10,
        )

    def make_evidence_answer(
        self,
        evidence_records: List[Dict[str, Any]],
    ) -> str:
        """Summarize what matching records say without inventing a rationale."""
        if not evidence_records:
            return NO_EVIDENCE_ANSWER

        lines = [
            "### DIRECT EVIDENCE",
            "These repository records matched the words in your question:",
        ]

        for record in evidence_records[:5]:
            detail = str(record.get("detail") or "").replace("\n", " ").strip()
            if len(detail) > 500:
                detail = detail[:497] + "..."

            lines.append(
                f"- **[{record.get('entity_type', 'Evidence')}]** "
                f"`{record.get('identifier', 'N/A')}`: {detail}"
            )

        lines.extend(
            [
                "",
                "### LIMITATION",
                "These records show what was recorded, but matching text alone "
                "does not prove why the change was made. Open the source links "
                "to read the original context.",
                "",
                "*(Generated using the no-cost evidence path.)*",
            ]
        )
        return "\n".join(lines)

    def answer_question(self, question: str) -> Dict[str, Any]:
        """Retrieve matching records and return an evidence-based response."""
        question = question.strip()
        if not question:
            return {
                "question": question,
                "answer": NO_EVIDENCE_ANSWER,
                "evidence_found": False,
                "sources": [],
            }

        evidence_records = self.fetch_graph_evidence(question)

        return {
            "question": question,
            "answer": self.make_evidence_answer(evidence_records),
            "evidence_found": bool(evidence_records),
            "sources": evidence_records,
        }

    def close(self) -> None:
        pass


# main.py imports this shared instance.
rag_pipeline = EvidenceRAGPipeline()
