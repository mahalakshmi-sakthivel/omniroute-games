"""FastAPI backend for AI Detective: The Last Clue.

Run from the backend directory:

    python -m uvicorn main:app --reload --port 8000

Endpoints:
    GET     /api/case                     — case file + public state (killer hidden)
    POST    /api/evidence/{evidence_id}/discover
    POST    /api/evidence/connect        {evidence_a, evidence_b}
    POST    /api/interrogate             {suspect, question}
    POST    /api/accuse                  {suspect}
    POST    /api/reset                   — restart the case

The interrogate endpoint calls the local OpenAI-compatible server at
http://localhost:20128/v1/chat/completions
(model openrouter/openrouter/free, Authorization: Bearer from the
OMNIROUTE_API_KEY environment variable). A built-in local fallback keeps
the suspects talking when that endpoint is unavailable.
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Dict, List, Optional

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

try:  # package-style import first, then plain-script fallback
    from . import case_data as case
except ImportError:  # running `uvicorn main:app` from the backend directory
    import case_data as case

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("ai-detective")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

LLM_BASE_URL = os.getenv("OMNIROUTE_BASE_URL", "http://localhost:20128")
LLM_CHAT_URL = f"{LLM_BASE_URL.rstrip('/')}/v1/chat/completions"
LLM_MODEL = os.getenv("OMNIROUTE_MODEL", "openrouter/openrouter/free")
LLM_API_KEY = os.getenv("OMNIROUTE_API_KEY", "")
LLM_TIMEOUT = float(os.getenv("OMNIROUTE_TIMEOUT", "45"))

CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()]

SCORE_DISCOVER = 10
SCORE_CONNECT = 25
SCORE_INTERROGATE = 5
SCORE_INTERROGATION_CAP = 25
SCORE_ACCUSATION_BASE = 250
SPEED_PENALTY_CAP = 100

CONFESSION_RE = re.compile(
    r"\b("
    r"i (killed|murdered|stabbed|bludgeoned|poisoned|struck him|did it)|"
    r"(the )?(killer|murderer|culprit|guilty one) is|"
    r"it was me|i confess|me (killed|did)"
    r")\b",
    re.IGNORECASE,
)

FALLBACK_REPLIES: Dict[str, List[str]] = {
    "richard": [
        "I have answered that already, and I will not be badgered in this house. "
        "If you have evidence, sir, lay it on the table.",
        "The cellar, the silver, the lock — that is my evening, every evening. "
        "Ask the house; it keeps better time than you do.",
        "Nothing in this study concerns me except the silver and my duty. "
        "Good night.",
    ],
    "olivia": [
        "Good heavens, Inspector, you do ask the most vulgar things. "
        "I was on the telephone — ask my sister if you doubt me.",
        "I do not remember, or perhaps I do not wish to. Either way, "
        "that is your answer.",
        "Grief is private. So am I. Please stop hovering.",
    ],
    "daniel": [
        "Tavern until half eleven. Ask the landlord — he poured me out himself.",
        "I have nothing to hide and no reason to lie. Now, did you want "
        "to discuss the partnership, or are we just going to stand here?",
        "Back at the house? Hardly. I left at five to nine and never returned.",
    ],
    "martha": [
        "Kitchen until the plates were done, then my room at ten. "
        "That is all I saw.",
        "A housekeeper hears things, but a good one does not repeat them.",
        "I heard nothing, saw nothing, and I remember nothing else.",
    ],
    "victor": [
        "Evening rounds, Inspector. My last call was at half past ten, "
        "and this house was not on the list.",
        "The deceased had ailments, as we all do at sixty-three. "
        "The rest is private between doctor and patient.",
        "I arrived after the police. Before that, I was a mile away.",
    ],
}

# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------

class ConnectRequest(BaseModel):
    evidence_a: str = Field(..., min_length=1, max_length=32)
    evidence_b: str = Field(..., min_length=1, max_length=32)


class InterrogateRequest(BaseModel):
    suspect: str = Field(..., min_length=1, max_length=64)
    question: str = Field(..., min_length=1, max_length=800)


class AccuseRequest(BaseModel):
    suspect: str = Field(..., min_length=1, max_length=64)
    reasoning: Optional[str] = Field(default=None, max_length=1000)


# ---------------------------------------------------------------------------
# In-memory game state
# ---------------------------------------------------------------------------

class GameState:
    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.started_at = time.time()
        self.finished_at: Optional[float] = None
        self.discovered: Dict[str, float] = {}
        self.connections: List[Dict[str, Any]] = []
        self.interrogated: set = set()
        self.bonus: int = 0
        self.accusation: Optional[Dict[str, Any]] = None

    def elapsed(self) -> int:
        t = self.finished_at if self.finished_at is not None else time.time()
        return int(t - self.started_at)

    def score(self) -> int:
        base = len(self.discovered) * SCORE_DISCOVER
        base += len(self.connections) * SCORE_CONNECT
        base += min(len(self.interrogated) * SCORE_INTERROGATE, SCORE_INTERROGATION_CAP)
        base += self.bonus
        return max(0, base)


STATE = GameState()

# ---------------------------------------------------------------------------
# App
# ---------------------------------------------------------------------------

app = FastAPI(title="AI Detective: The Last Clue", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def find_evidence(evidence_id: str) -> Dict[str, Any]:
    try:
        return case.get_evidence(evidence_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Unknown evidence: {evidence_id}")


def public_state() -> Dict[str, Any]:
    """Client-visible snapshot; the killer is never included."""
    return {
        "case": case.public_case(),
        "suspects": [case.public_suspect(s) for s in case.SUSPECTS],
        "evidence": [
            case.public_evidence(e, e["id"] in STATE.discovered) for e in case.EVIDENCE
        ],
        "state": {
            "discovered": sorted(STATE.discovered.keys()),
            "connections": [
                {"a": c["a"], "b": c["b"], "explanation": c["explanation"]}
                for c in STATE.connections
            ],
            "interrogated": sorted(STATE.interrogated),
            "score": STATE.score(),
            "elapsed_seconds": STATE.elapsed(),
            "closed": STATE.accusation is not None,
            "outcome": None if STATE.accusation is None else STATE.accusation["correct"],
        },
    }


def scrub_reply(text: str) -> str:
    """Strip any sentence that confesses or names the killer."""
    sentences = re.split(r"(?<=[.!?])\s+", text.strip())
    kept = [s for s in sentences if not CONFESSION_RE.search(s)]
    return " ".join(kept).strip()


def local_reply(suspect_id: str, question: str) -> str:
    """Deterministic in-character fallback when the LLM is unavailable."""
    replies = FALLBACK_REPLIES.get(suspect_id, FALLBACK_REPLIES["richard"])
    index = sum(ord(ch) for ch in question) % len(replies)
    return replies[index]


async def call_llm(
    suspect: Dict[str, Any], discovered: List[Dict[str, Any]], question: str
) -> str:
    """Ask the remote persona endpoint, with strict anti-spoiler scrubbing."""
    if not LLM_API_KEY:
        raise RuntimeError("OMNIROUTE_API_KEY not set")

    dossier = case.interrogation_dossier(suspect, discovered)
    messages = [
        {"role": "system", "content": dossier},
        {"role": "user", "content": question},
    ]
    headers = {
        "Authorization": f"Bearer {LLM_API_KEY}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": LLM_MODEL,
        "messages": messages,
        "temperature": 0.8,
        "max_tokens": 220,
    }
    async with httpx.AsyncClient(timeout=LLM_TIMEOUT) as client:
        response = await client.post(LLM_CHAT_URL, headers=headers, json=payload)
        response.raise_for_status()
        data = response.json()
    text = (
        data.get("choices", [{}])[0].get("message", {}).get("content", "").strip()
    )
    if not text:
        raise RuntimeError("empty reply from LLM")
    return scrub_reply(text)


def resolve_suspect(name: str) -> Dict[str, Any]:
    try:
        return case.get_suspect(name)
    except KeyError:
        valid = [s["name"] for s in case.SUSPECTS]
        raise HTTPException(
            status_code=404, detail=f"Unknown suspect: {name}. Valid: {valid}"
        )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

@app.get("/api/case")
def get_case() -> Dict[str, Any]:
    return public_state()


@app.post("/api/evidence/{evidence_id}/discover")
def discover_evidence(evidence_id: str) -> Dict[str, Any]:
    item = find_evidence(evidence_id)
    if item["id"] in STATE.discovered:
        return {
            "evidence": case.public_evidence(item, True),
            "already_discovered": True,
            "score": STATE.score(),
            "elapsed_seconds": STATE.elapsed(),
        }
    STATE.discovered[item["id"]] = time.time()
    return {
        "evidence": case.public_evidence(item, True),
        "already_discovered": False,
        "points": SCORE_DISCOVER,
        "score": STATE.score(),
        "elapsed_seconds": STATE.elapsed(),
    }


@app.post("/api/evidence/connect")
def connect_evidence(payload: ConnectRequest) -> Dict[str, Any]:
    if STATE.accusation is not None:
        raise HTTPException(status_code=409, detail="Case already closed")

    item_a = find_evidence(payload.evidence_a)
    item_b = find_evidence(payload.evidence_b)

    discovered_lower = {d.lower() for d in STATE.discovered}
    for item in (item_a, item_b):
        if item["id"].lower() not in discovered_lower:
            raise HTTPException(
                status_code=400,
                detail=f"Evidence {item['id']} must be discovered before linking",
            )

    existing = any(
        {c["a"].lower(), c["b"].lower()} == {item_a["id"].lower(), item_b["id"].lower()}
        for c in STATE.connections
    )
    if existing:
        return {
            "connected": False,
            "already_linked": True,
            "explanation": case.is_valid_connection(item_a["id"], item_b["id"]),
            "score": STATE.score(),
            "elapsed_seconds": STATE.elapsed(),
        }

    explanation = case.is_valid_connection(item_a["id"], item_b["id"])
    if not explanation:
        return {
            "connected": False,
            "already_linked": False,
            "note": "Those two clues do not support a deduction together.",
            "score": STATE.score(),
            "elapsed_seconds": STATE.elapsed(),
        }

    STATE.connections.append(
        {"a": item_a["id"], "b": item_b["id"], "explanation": explanation, "at": time.time()}
    )
    return {
        "connected": True,
        "points": SCORE_CONNECT,
        "explanation": explanation,
        "score": STATE.score(),
        "elapsed_seconds": STATE.elapsed(),
    }


@app.post("/api/interrogate")
async def interrogate(payload: InterrogateRequest) -> Dict[str, Any]:
    if STATE.accusation is not None:
        raise HTTPException(status_code=409, detail="Case already closed")

    suspect = resolve_suspect(payload.suspect)
    question = payload.question.strip()
    discovered = [
        case.public_evidence(e, True) for e in case.EVIDENCE if e["id"] in STATE.discovered
    ]

    reply: str
    engine: str
    try:
        reply = await call_llm(suspect, discovered, question)
        engine = "llm"
    except Exception as exc:
        log.warning("LLM unavailable (%s); using local fallback", exc)
        reply = local_reply(suspect["id"], question)
        engine = "local"

    is_new = suspect["id"] not in STATE.interrogated
    if is_new:
        STATE.interrogated.add(suspect["id"])
    points = SCORE_INTERROGATE if is_new else 0
    if len(STATE.interrogated) * SCORE_INTERROGATE > SCORE_INTERROGATION_CAP:
        points = 0

    return {
        "suspect": case.public_suspect(suspect),
        "reply": reply,
        "engine": engine,
        "model": LLM_MODEL if engine == "llm" else None,
        "points": points,
        "score": STATE.score(),
        "elapsed_seconds": STATE.elapsed(),
    }


@app.post("/api/accuse")
def accuse(payload: AccuseRequest) -> Dict[str, Any]:
    if STATE.accusation is not None:
        raise HTTPException(status_code=409, detail="Case already closed")

    suspect = resolve_suspect(payload.suspect)
    correct = case.is_killer(suspect["name"])

    if correct:
        penalty = min(SPEED_PENALTY_CAP, STATE.elapsed() // 6)
        STATE.bonus = max(0, SCORE_ACCUSATION_BASE - penalty)
    else:
        STATE.bonus = 0

    STATE.finished_at = time.time()
    STATE.accusation = {
        "suspect": suspect["name"],
        "correct": correct,
        "reasoning": payload.reasoning,
        "bonus": STATE.bonus,
        "at": STATE.finished_at,
    }

    response: Dict[str, Any] = {
        "correct": correct,
        "accused": suspect["name"],
        "score": STATE.score(),
        "elapsed_seconds": STATE.elapsed(),
        "case_closed": True,
    }
    if correct:
        response["verdict"] = "Case closed. The chain holds."
        response["reveal"] = {
            "killer": case.SOLUTION["killer"],
            "motive": case.SOLUTION["motive"],
            "method": case.SOLUTION["method"],
            "proof_chain": case.SOLUTION["proof_chain"],
            "closing": case.SOLUTION["closing"],
        }
    else:
        response["verdict"] = (
            "The clues do not hold together. The court will not convict on this."
        )
    return response


@app.post("/api/reset")
def reset_case() -> Dict[str, Any]:
    STATE.reset()
    return {"reset": True, "score": STATE.score()}
