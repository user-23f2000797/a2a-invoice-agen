import os
import sys
import threading

os.environ.setdefault("OPENAI_API_KEY", "sk-test-not-used")
os.environ["A2A_DB_PATH"] = "/tmp/a2a_race.db"
if os.path.exists("/tmp/a2a_race.db"):
    os.remove("/tmp/a2a_race.db")

sys.path.insert(0, os.path.dirname(__file__))
from app import ai as ai_module  # noqa: E402


def fake_decide_batch(policy_revision, packages):
    return {
        p["packageId"]: {
            "action": "settle_invoice", "vendorName": "V", "invoiceNumber": "I",
            "amountMinor": 100, "currency": "INR",
            "evidenceRefs": ["[REF-1]", "[REF-2]", "[REF-3]"],
            "rationale": "settle_invoice because [REF-1] and [REF-2] confirm the match and terms are satisfied fully.",
        }
        for p in packages
    }


ai_module.decide_batch = fake_decide_batch

from fastapi.testclient import TestClient  # noqa: E402
from app.main import app  # noqa: E402

client = TestClient(app)
HDRS = {"A2A-Version": "1.0", "Content-Type": "application/a2a+json", "Authorization": "Bearer racer"}

r = client.post("/a2a/message:send", headers=HDRS, json={
    "message": {"messageId": "rm1", "role": "ROLE_USER", "parts": [{
        "mediaType": "application/vnd.ga5.invoice-claim-batch+json",
        "data": {"batchId": "rb1", "policyRevision": "r1", "packages": [{"packageId": "rp1", "text": "d"}]},
    }]},
})
task = r.json()["task"]
task_id, context_id = task["id"], task["contextId"]
action_id = task["artifacts"][0]["parts"][0]["data"]["proposals"][0]["actionId"]

results_msg = {
    "message": {
        "messageId": "rm2", "taskId": task_id, "contextId": context_id, "role": "ROLE_USER",
        "parts": [{
            "mediaType": "application/vnd.ga5.invoice-action-results+json",
            "data": {"batchId": "rb1", "results": [
                {"packageId": "rp1", "actionId": action_id, "action": "settle_invoice",
                 "outcome": "ACCEPTED", "receiptNonce": "n1"},
            ]},
        }],
    },
}

results = {}


def do_cancel():
    results["cancel"] = client.post(f"/a2a/tasks/{task_id}:cancel", headers=HDRS).status_code


def do_receipt():
    results["receipt"] = client.post("/a2a/message:send", headers=HDRS, json=results_msg).status_code


t1 = threading.Thread(target=do_cancel)
t2 = threading.Thread(target=do_receipt)
t1.start()
t2.start()
t1.join()
t2.join()

print(results)
codes = sorted(results.values())
assert codes == [200, 409], f"expected exactly one 200 and one 409, got {results}"

final = client.get(f"/a2a/tasks/{task_id}", headers=HDRS).json()
assert final["status"]["state"] in ("TASK_STATE_COMPLETED", "TASK_STATE_CANCELED")
print("final state:", final["status"]["state"])
print("RACE TEST PASSED")
