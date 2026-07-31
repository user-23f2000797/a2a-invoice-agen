"""
A2A 1.0 invoice-action agent.

Layering (kept deliberately separate, per the assignment's build order):
  - This file: protocol surface (auth, version, media type, envelopes,
    idempotency, lifecycle, races, isolation).
  - storage.py: persistence (tasks, message dedup, decision cache, locks).
  - ai.py: the one batched model call per set of *uncached* packages.
"""
import json
import os

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from . import ai
from .constants import (
    A2A_CONTENT_TYPE,
    A2A_VERSION,
    MEDIA_BATCH,
    MEDIA_PROPOSALS,
    MEDIA_RECEIPTS,
    MEDIA_RESULTS,
    ROLE_USER,
    TASK_STATE_CANCELED,
    TASK_STATE_COMPLETED,
    TASK_STATE_INPUT_REQUIRED,
    TERMINAL_STATES,
)
from .storage import storage
from .utils import hash_message_for_dedup, hash_package_content, new_id, now_iso

app = FastAPI()

BASE_URL = os.environ.get("A2A_BASE_URL", "https://example.invalid/a2a")
AGENT_NAME = os.environ.get("A2A_AGENT_NAME", "Invoice Action Agent")


# --------------------------------------------------------------------------- helpers
def error_response(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message}},
        media_type=A2A_CONTENT_TYPE,
    )


def json_ok(payload: dict, status_code: int = 200) -> JSONResponse:
    return JSONResponse(status_code=status_code, content=payload, media_type=A2A_CONTENT_TYPE)


def check_protocol_headers(request: Request, require_body_media_type: bool) -> JSONResponse | None:
    version = request.headers.get("A2A-Version")
    if version != A2A_VERSION:
        return error_response(400, "UNSUPPORTED_VERSION", "A2A-Version must be 1.0")
    if require_body_media_type:
        content_type = request.headers.get("Content-Type", "")
        if not content_type.split(";")[0].strip() == A2A_CONTENT_TYPE:
            return error_response(
                400, "UNSUPPORTED_MEDIA_TYPE", f"Content-Type must be {A2A_CONTENT_TYPE}"
            )
    return None


def get_principal(request: Request) -> str | None:
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer ") or len(auth) <= len("Bearer "):
        return None
    token = auth[len("Bearer "):].strip()
    return token or None


def require_auth(request: Request) -> tuple[str | None, JSONResponse | None]:
    principal = get_principal(request)
    if principal is None:
        return None, error_response(401, "UNAUTHENTICATED", "A valid Bearer token is required")
    return principal, None


# --------------------------------------------------------------------------- agent card
@app.get("/.well-known/agent-card.json")
async def agent_card():
    card = {
        "name": AGENT_NAME,
        "description": (
            "Reads invoice claim batches, proposes exactly one typed action per "
            "package with cited evidence, and executes only accepted proposals."
        ),
        "version": "1.0.0",
        "capabilities": {},
        "skills": [
            {
                "id": "invoice_action_agent",
                "name": "Invoice Action Agent",
                "description": (
                    "Understands invoice packages and proposes settle/approve/hold/"
                    "reject/exception actions with cited evidence, executing only "
                    "grader-accepted proposals."
                ),
                "tags": ["invoice", "finance", "accounts-payable", "a2a"],
            }
        ],
        "supportedInterfaces": [
            {
                "url": BASE_URL,
                "protocolBinding": "HTTP+JSON",
                "protocolVersion": A2A_VERSION,
            }
        ],
        "defaultInputModes": [MEDIA_BATCH, MEDIA_RESULTS],
        "defaultOutputModes": [MEDIA_PROPOSALS, MEDIA_RECEIPTS],
    }
    return json_ok(card)


# --------------------------------------------------------------------------- message:send
@app.post("/a2a/message:send")
async def message_send(request: Request):
    hdr_err = check_protocol_headers(request, require_body_media_type=True)
    if hdr_err:
        return hdr_err
    principal, auth_err = require_auth(request)
    if auth_err:
        return auth_err

    try:
        body = await request.json()
        message = body["message"]
        message_id = message["messageId"]
    except Exception:
        return error_response(400, "VALIDATION_ERROR", "malformed message envelope")

    dedup_key = f"msg:{principal}:{message_id}"
    with storage.task_lock(dedup_key):
        existing = storage.get_message(principal, message_id)
        msg_hash = hash_message_for_dedup(message)

        if existing:
            if existing["message_hash"] == msg_hash:
                record = json.loads(existing["response_json"])
                return json_ok(record["body"], status_code=record["status_code"])
            return error_response(
                409, "IDEMPOTENCY_CONFLICT", "messageId reused with different content"
            )

        parts = message.get("parts", [])
        batch_part = next((p for p in parts if p.get("mediaType") == MEDIA_BATCH), None)
        results_part = next((p for p in parts if p.get("mediaType") == MEDIA_RESULTS), None)

        if batch_part is not None:
            status_code, body_out = _handle_initial_batch(principal, message, batch_part)
        elif results_part is not None:
            status_code, body_out = _handle_continuation(principal, message, results_part)
        else:
            status_code, body_out = (
                400,
                {"error": {"code": "UNSUPPORTED_MEDIA_TYPE", "message": "no recognized part mediaType"}},
            )

        storage.save_message(
            principal, message_id, msg_hash, body_out.get("task", {}).get("id", ""),
            json.dumps({"status_code": status_code, "body": body_out}), now_iso(),
        )
        return json_ok(body_out, status_code=status_code)


def _handle_initial_batch(principal: str, message: dict, batch_part: dict):
    data = batch_part.get("data", {})
    try:
        batch_id = data["batchId"]
        policy_revision = data["policyRevision"]
        packages = data["packages"]
    except KeyError:
        return 400, {"error": {"code": "VALIDATION_ERROR", "message": "batch missing required fields"}}

    package_ids = [p.get("packageId") for p in packages]
    if len(set(package_ids)) != len(package_ids) or any(pid is None for pid in package_ids):
        return 400, {"error": {"code": "VALIDATION_ERROR", "message": "packageId must be present and unique"}}

    decisions = {}
    to_decide = []
    hashes = {}
    for pkg in packages:
        h = hash_package_content(pkg)
        hashes[pkg["packageId"]] = h
        cached = storage.get_decision(h)
        if cached:
            decisions[pkg["packageId"]] = cached
        else:
            to_decide.append(pkg)

    if to_decide:
        try:
            fresh = ai.decide_batch(policy_revision, to_decide)
        except ai.AIDecisionError as exc:
            return 502, {"error": {"code": "AI_DECISION_FAILED", "message": str(exc)}}
        for pid, d in fresh.items():
            decisions[pid] = d
            storage.save_decision(hashes[pid], d, now_iso())

    proposals = []
    action_ids = set()
    for pkg in packages:
        pid = pkg["packageId"]
        d = decisions[pid]
        action_id = new_id("act")
        while action_id in action_ids:
            action_id = new_id("act")
        action_ids.add(action_id)
        proposals.append(
            {
                "packageId": pid,
                "actionId": action_id,
                "action": d["action"],
                "facts": {
                    "vendorName": d["vendorName"],
                    "invoiceNumber": d["invoiceNumber"],
                    "amountMinor": d["amountMinor"],
                    "currency": d["currency"],
                },
                "evidenceRefs": d["evidenceRefs"],
                "rationale": d["rationale"],
            }
        )

    task_id = new_id("task")
    context_id = new_id("ctx")
    history_message = dict(message)
    history_message["taskId"] = task_id
    history_message["contextId"] = context_id
    if "role" not in history_message:
        history_message["role"] = ROLE_USER

    task = {
        "id": task_id,
        "contextId": context_id,
        "status": {"state": TASK_STATE_INPUT_REQUIRED, "timestamp": now_iso()},
        "history": [history_message],
        "artifacts": [
            {
                "artifactId": new_id("artifact"),
                "parts": [
                    {
                        "mediaType": MEDIA_PROPOSALS,
                        "data": {"batchId": batch_id, "proposals": proposals},
                    }
                ],
            }
        ],
    }

    storage.save_task(
        {
            "id": task_id,
            "context_id": context_id,
            "principal": principal,
            "batch_id": batch_id,
            "state": TASK_STATE_INPUT_REQUIRED,
            "data": json.dumps(task),
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
    )
    return 200, {"task": task}


def _find_proposal_artifact(task: dict):
    for art in task["artifacts"]:
        for part in art["parts"]:
            if part["mediaType"] == MEDIA_PROPOSALS:
                return part["data"]
    return None


def _handle_continuation(principal: str, message: dict, results_part: dict):
    data = results_part.get("data", {})
    task_id = message.get("taskId")
    context_id = message.get("contextId")
    try:
        batch_id = data["batchId"]
        results = data["results"]
    except KeyError:
        return 400, {"error": {"code": "VALIDATION_ERROR", "message": "results missing required fields"}}

    if not task_id or not context_id:
        return 400, {"error": {"code": "VALIDATION_ERROR", "message": "taskId/contextId required"}}

    with storage.task_lock(task_id):
        row = storage.get_task(task_id)
        if not row or row["principal"] != principal:
            return 404, {"error": {"code": "NOT_FOUND", "message": "task not found"}}

        task = json.loads(row["data"])

        if row["context_id"] != context_id:
            return 409, {"error": {"code": "MISMATCH", "message": "contextId does not match"}}

        if task["status"]["state"] in TERMINAL_STATES:
            return 409, {"error": {"code": "TASK_TERMINAL", "message": "task already in a terminal state"}}

        if task["status"]["state"] != TASK_STATE_INPUT_REQUIRED:
            return 409, {"error": {"code": "TASK_NOT_READY", "message": "task is not awaiting results"}}

        proposal_data = _find_proposal_artifact(task)
        if not proposal_data or proposal_data.get("batchId") != batch_id:
            return 409, {"error": {"code": "MISMATCH", "message": "batchId does not match stored proposal"}}

        proposals_by_key = {
            (p["packageId"], p["actionId"]): p for p in proposal_data["proposals"]
        }

        executions = []
        for r in results:
            try:
                key = (r["packageId"], r["actionId"])
                outcome = r["outcome"]
            except KeyError:
                return 400, {"error": {"code": "VALIDATION_ERROR", "message": "malformed result entry"}}

            proposal = proposals_by_key.get(key)
            if proposal is None or proposal["action"] != r.get("action"):
                return 409, {
                    "error": {
                        "code": "MISMATCH",
                        "message": "result does not match a stored proposal (package/action id/action)",
                    }
                }

            if outcome == "ACCEPTED":
                if not r.get("receiptNonce"):
                    return 400, {"error": {"code": "VALIDATION_ERROR", "message": "receiptNonce required for ACCEPTED"}}
                executions.append(
                    {
                        "packageId": proposal["packageId"],
                        "actionId": proposal["actionId"],
                        "action": proposal["action"],
                        "receiptNonce": r["receiptNonce"],
                        "facts": proposal["facts"],
                        "evidenceRefs": proposal["evidenceRefs"],
                    }
                )
            elif outcome == "REJECTED":
                continue
            else:
                return 400, {"error": {"code": "VALIDATION_ERROR", "message": "invalid outcome value"}}

        receipt_artifact = {
            "artifactId": new_id("artifact"),
            "parts": [
                {
                    "mediaType": MEDIA_RECEIPTS,
                    "data": {"batchId": batch_id, "executions": executions},
                }
            ],
        }

        history_message = dict(message)
        task["history"].append(history_message)
        task["artifacts"].append(receipt_artifact)
        task["status"] = {"state": TASK_STATE_COMPLETED, "timestamp": now_iso()}

        storage.save_task(
            {
                "id": task_id,
                "context_id": task["contextId"],
                "principal": principal,
                "batch_id": row["batch_id"],
                "state": TASK_STATE_COMPLETED,
                "data": json.dumps(task),
                "created_at": row["created_at"],
                "updated_at": now_iso(),
            }
        )
        return 200, {"task": task}


# --------------------------------------------------------------------------- tasks/{id}
@app.get("/a2a/tasks/{task_id}")
async def get_task(task_id: str, request: Request):
    hdr_err = check_protocol_headers(request, require_body_media_type=False)
    if hdr_err:
        return hdr_err
    principal, auth_err = require_auth(request)
    if auth_err:
        return auth_err

    row = storage.get_task(task_id)
    if not row or row["principal"] != principal:
        return error_response(404, "NOT_FOUND", "task not found")
    return json_ok(json.loads(row["data"]))


@app.get("/a2a/tasks")
async def list_tasks(request: Request):
    hdr_err = check_protocol_headers(request, require_body_media_type=False)
    if hdr_err:
        return hdr_err
    principal, auth_err = require_auth(request)
    if auth_err:
        return auth_err

    rows = storage.list_tasks(principal)
    return json_ok({"tasks": [json.loads(r["data"]) for r in rows]})


@app.post("/a2a/tasks/{task_id}:cancel")
async def cancel_task(task_id: str, request: Request):
    hdr_err = check_protocol_headers(request, require_body_media_type=False)
    if hdr_err:
        return hdr_err
    principal, auth_err = require_auth(request)
    if auth_err:
        return auth_err

    with storage.task_lock(task_id):
        row = storage.get_task(task_id)
        if not row or row["principal"] != principal:
            return error_response(404, "NOT_FOUND", "task not found")

        task = json.loads(row["data"])
        if task["status"]["state"] in TERMINAL_STATES:
            return error_response(409, "TASK_TERMINAL", "task already in a terminal state")

        task["status"] = {"state": TASK_STATE_CANCELED, "timestamp": now_iso()}
        storage.save_task(
            {
                "id": task_id,
                "context_id": row["context_id"],
                "principal": principal,
                "batch_id": row["batch_id"],
                "state": TASK_STATE_CANCELED,
                "data": json.dumps(task),
                "created_at": row["created_at"],
                "updated_at": now_iso(),
            }
        )
        return json_ok(task)


@app.get("/healthz")
async def healthz():
    return {"ok": True}
