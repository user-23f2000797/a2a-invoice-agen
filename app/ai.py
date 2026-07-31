"""AI decision layer -- deliberately isolated from protocol/storage code.

Given a list of *uncached* packages, makes exactly one OpenAI call that
returns one typed decision per package. Never called for packages whose
canonical content hash is already in the decision cache, and never called
for polls/replays/cancellations/continuations.
"""
import json
import os

from openai import OpenAI

from .constants import ACTIONS

MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")

_client: OpenAI | None = None


def _get_client() -> OpenAI:
    global _client
    if _client is None:
        _client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])
    return _client


SYSTEM_PROMPT = """You are an invoice-processing decision engine for an accounts-payable \
automation agent. For EACH invoice package given, choose exactly ONE action:

- settle_invoice: valid, reconciled, and within autonomous authority.
- request_approval: commercially valid, but outside delegated authority \
(e.g. exceeds an autonomous spend limit, or policy requires approval).
- hold_invoice: payment must pause until a stated verification/condition completes.
- reject_duplicate: the same commercial invoice was already paid \
(a genuine duplicate, not merely a similar-looking one).
- open_exception: material records conflict (amounts/quantities/vendor/PO mismatch \
that cannot be resolved by hold or approval alone) and need an exception workflow.

Each package's documents mix decisive facts with irrelevant noise: old/archived \
examples, negated statements ("no longer applies", "superseded"), cover-sheet \
boilerplate, and action words used in a non-operative context (e.g. quoted from a \
policy manual, or describing what did NOT happen). Do not be fooled by these -- \
find the paragraph(s) that actually and currently determine the correct action for \
THIS invoice, under the given policy revision.

For each package return:
- packageId: copied exactly from the input.
- action: exactly one of the five action strings above.
- vendorName, invoiceNumber, amountMinor (integer, smallest currency unit), currency \
(ISO code): the decisive commercial facts for this package.
- evidenceRefs: EXACTLY the three decisive bracketed reference tags (e.g. "[REF-4]") \
from the source documents that most directly determine the action. Never include a \
cover-sheet reference, an archived/example reference, or a training-decoy reference \
unless it is genuinely one of the three decisive ones. If the documents contain \
bracketed reference tags, copy them verbatim; do not invent tags that are not present.
- rationale: 60-1500 characters. Name the chosen action explicitly and cite at least \
two of the evidenceRefs verbatim inside the text.

Return strictly valid JSON matching the provided schema. Do not add commentary."""


RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {
        "decisions": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "packageId": {"type": "string"},
                    "action": {
                        "type": "string",
                        "enum": [
                            "settle_invoice",
                            "request_approval",
                            "hold_invoice",
                            "reject_duplicate",
                            "open_exception",
                        ],
                    },
                    "vendorName": {"type": "string"},
                    "invoiceNumber": {"type": "string"},
                    "amountMinor": {"type": "integer"},
                    "currency": {"type": "string"},
                    "evidenceRefs": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 3,
                        "maxItems": 3,
                    },
                    "rationale": {"type": "string"},
                },
                "required": [
                    "packageId",
                    "action",
                    "vendorName",
                    "invoiceNumber",
                    "amountMinor",
                    "currency",
                    "evidenceRefs",
                    "rationale",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["decisions"],
    "additionalProperties": False,
}


class AIDecisionError(Exception):
    pass


def decide_batch(policy_revision: str, packages: list[dict]) -> dict[str, dict]:
    """Returns {packageId: decision_dict} for every package passed in.
    Raises AIDecisionError if the model output can't be made to validate
    even after one repair attempt.
    """
    if not packages:
        return {}

    client = _get_client()
    user_payload = {
        "policyRevision": policy_revision,
        "packages": packages,
    }

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {
            "role": "user",
            "content": (
                "Policy revision and packages follow as JSON. Produce one decision "
                "per package, in the same order.\n\n" + json.dumps(user_payload)
            ),
        },
    ]

    for attempt in range(2):
        completion = client.chat.completions.create(
            model=MODEL,
            messages=messages,
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "invoice_decisions",
                    "schema": RESPONSE_SCHEMA,
                    "strict": True,
                },
            },
            temperature=0,
        )
        raw = completion.choices[0].message.content
        try:
            parsed = json.loads(raw)
            decisions = {d["packageId"]: d for d in parsed["decisions"]}
            _validate(packages, decisions)
            return decisions
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            if attempt == 0:
                messages.append({"role": "assistant", "content": raw})
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            "That output was invalid: "
                            f"{exc}. Re-emit strictly valid JSON matching the schema, "
                            "with exactly one decision per packageId given, exactly 3 "
                            "evidenceRefs each, and a rationale 60-1500 characters long "
                            "that names the action and cites at least two evidenceRefs."
                        ),
                    }
                )
                continue
            raise AIDecisionError(f"model output failed validation: {exc}") from exc

    raise AIDecisionError("unreachable")


def _validate(packages: list[dict], decisions: dict[str, dict]) -> None:
    package_ids = {p["packageId"] for p in packages}
    missing = package_ids - decisions.keys()
    if missing:
        raise ValueError(f"missing decisions for packages: {missing}")
    for pid, d in decisions.items():
        if pid not in package_ids:
            raise ValueError(f"unknown packageId in response: {pid}")
        if d["action"] not in ACTIONS:
            raise ValueError(f"invalid action for {pid}: {d['action']}")
        refs = d.get("evidenceRefs") or []
        if len(refs) != 3:
            raise ValueError(f"evidenceRefs must have exactly 3 items for {pid}")
        rationale = d.get("rationale") or ""
        if not (60 <= len(rationale) <= 1500):
            raise ValueError(f"rationale length out of bounds for {pid}")
        cited = sum(1 for r in refs if r in rationale)
        if cited < 2:
            raise ValueError(f"rationale must cite >=2 evidenceRefs for {pid}")
