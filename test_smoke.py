import json
import os
import sys

os.environ.setdefault("OPENAI_API_KEY", "sk-test-not-used")
os.environ["A2A_DB_PATH"] = "/tmp/a2a_test.db"
if os.path.exists("/tmp/a2a_test.db"):
    os.remove("/tmp/a2a_test.db")

sys.path.insert(0, os.path.dirname(__file__))

from app import ai as ai_module  # noqa: E402


def fake_decide_batch(policy_revision, packages):
    out = {}
    for p in packages:
        pid = p["packageId"]
        out[pid] = {
            "action": "settle_invoice",
            "vendorName": "Acme Corp",
            "invoiceNumber": f"INV-{pid}",
            "amountMinor": 123456,
            "currency": "INR",
            "evidenceRefs": ["[REF-1]", "[REF-2]", "[REF-3]"],
            "rationale": (
                "settle_invoice is correct because [REF-1] confirms three-way match "
                "and [REF-2] confirms payment terms are satisfied per current policy."
            ),
        }
    return out


ai_module.decide_batch = fake_decide_batch

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402

client = TestClient(app)

HDRS_A = {"A2A-Version": "1.0", "Content-Type": "application/a2a+json", "Authorization": "Bearer user-a-token"}
HDRS_B = {"A2A-Version": "1.0", "Content-Type": "application/a2a+json", "Authorization": "Bearer user-b-token"}


def check(name, cond):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}")
    if not cond:
        raise SystemExit(1)


# 1. Agent card, no auth needed
r = client.get("/.well-known/agent-card.json")
check("agent card 200", r.status_code == 200)
card = r.json()
check("agent card has skill", card["skills"][0]["id"] == "invoice_action_agent")
check("agent card input modes", "application/vnd.ga5.invoice-claim-batch+json" in card["defaultInputModes"])

# 2. Missing auth -> 401
r = client.post("/a2a/message:send", headers={"A2A-Version": "1.0", "Content-Type": "application/a2a+json"}, json={})
check("missing auth -> 401", r.status_code == 401)

# 3. Wrong version -> 400
r = client.post("/a2a/message:send", headers={**HDRS_A, "A2A-Version": "2.0"}, json={})
check("wrong version -> 400", r.status_code == 400)

# 4. Initial batch send
batch_msg = {
    "message": {
        "messageId": "m1",
        "role": "ROLE_USER",
        "parts": [{
            "mediaType": "application/vnd.ga5.invoice-claim-batch+json",
            "data": {
                "batchId": "b1",
                "policyRevision": "rev1",
                "packages": [{"packageId": "p1", "text": "doc1"}, {"packageId": "p2", "text": "doc2"}],
            },
        }],
    },
    "configuration": {"returnImmediately": False, "historyLength": 20,
                       "acceptedOutputModes": ["application/vnd.ga5.invoice-action-proposals+json",
                                                "application/vnd.ga5.invoice-action-receipts+json"]},
}
r = client.post("/a2a/message:send", headers=HDRS_A, json=batch_msg)
check("initial batch -> 200", r.status_code == 200)
task = r.json()["task"]
check("task state INPUT_REQUIRED", task["status"]["state"] == "TASK_STATE_INPUT_REQUIRED")
check("2 proposals", len(task["artifacts"][0]["parts"][0]["data"]["proposals"]) == 2)
task_id = task["id"]
context_id = task["contextId"]
proposals = task["artifacts"][0]["parts"][0]["data"]["proposals"]

# 5. Idempotent replay of same message
r2 = client.post("/a2a/message:send", headers=HDRS_A, json=batch_msg)
check("replay same message -> 200 identical", r2.status_code == 200 and r2.json()["task"]["id"] == task_id)

# 6. Same messageId, different content -> 409 conflict
mutated = json.loads(json.dumps(batch_msg))
mutated["message"]["parts"][0]["data"]["packages"][0]["text"] = "changed!"
r3 = client.post("/a2a/message:send", headers=HDRS_A, json=mutated)
check("mutated same messageId -> 409", r3.status_code == 409 and r3.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT")

# 7. Outsider cannot read task
r4 = client.get(f"/a2a/tasks/{task_id}", headers=HDRS_B)
check("outsider GET task -> 404", r4.status_code == 404)

r5 = client.get(f"/a2a/tasks/{task_id}", headers=HDRS_A)
check("owner GET task -> 200", r5.status_code == 200)

r6 = client.get("/a2a/tasks", headers=HDRS_B)
check("outsider list -> empty", r6.json()["tasks"] == [])

# 8. Result continuation: accept p1, reject p2
results_msg = {
    "message": {
        "messageId": "m2",
        "taskId": task_id,
        "contextId": context_id,
        "role": "ROLE_USER",
        "parts": [{
            "mediaType": "application/vnd.ga5.invoice-action-results+json",
            "data": {
                "batchId": "b1",
                "results": [
                    {"packageId": "p1", "actionId": proposals[0]["actionId"], "action": "settle_invoice",
                     "outcome": "ACCEPTED", "receiptNonce": "nonce-abc-123"},
                    {"packageId": "p2", "actionId": proposals[1]["actionId"], "action": "settle_invoice",
                     "outcome": "REJECTED", "receiptNonce": ""},
                ],
            },
        }],
    },
}
r7 = client.post("/a2a/message:send", headers=HDRS_A, json=results_msg)
check("continuation -> 200", r7.status_code == 200)
final_task = r7.json()["task"]
check("task COMPLETED", final_task["status"]["state"] == "TASK_STATE_COMPLETED")
receipts = [a for a in final_task["artifacts"] if a["parts"][0]["mediaType"] == "application/vnd.ga5.invoice-action-receipts+json"][0]
execs = receipts["parts"][0]["data"]["executions"]
check("only 1 execution (accepted only)", len(execs) == 1 and execs[0]["packageId"] == "p1")
check("proposal artifact retained", len(final_task["artifacts"]) == 2)

# 9. Cancel on completed task -> 409
r8 = client.post(f"/a2a/tasks/{task_id}:cancel", headers=HDRS_A)
check("cancel completed task -> 409", r8.status_code == 409)

# 10. Fresh task can be canceled
r9 = client.post("/a2a/message:send", headers=HDRS_A, json={
    "message": {"messageId": "m3", "role": "ROLE_USER", "parts": [{
        "mediaType": "application/vnd.ga5.invoice-claim-batch+json",
        "data": {"batchId": "b2", "policyRevision": "rev1", "packages": [{"packageId": "px", "text": "d"}]},
    }]},
})
task2_id = r9.json()["task"]["id"]
r10 = client.post(f"/a2a/tasks/{task2_id}:cancel", headers=HDRS_A)
check("cancel fresh task -> 200 CANCELED", r10.status_code == 200 and r10.json()["status"]["state"] == "TASK_STATE_CANCELED")
r11 = client.post(f"/a2a/tasks/{task2_id}:cancel", headers=HDRS_A)
check("second cancel -> 409", r11.status_code == 409)

# 11. Decision cache: same package content in a new batch should not require a fresh AI decision
# (fake_decide_batch would be called again but that's fine here; real check is that cache stores by hash)
from app.storage import storage as st  # noqa: E402
from app.utils import hash_package_content  # noqa: E402
h = hash_package_content({"packageId": "p1", "text": "doc1"})
cached = st.get_decision(h)
check("decision cached by content hash", cached is not None and cached["action"] == "settle_invoice")

print("\nALL SMOKE TESTS PASSED")
