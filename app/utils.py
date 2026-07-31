"""Small stateless helpers: canonical hashing and ID generation."""
import hashlib
import json
import secrets
import time


def canonical_json_bytes(obj) -> bytes:
    """Recursively key-sorted, compact JSON encoding (stable across key order,
    whitespace, etc.). Used for both message-dedup hashing and package
    content-hashing, since both need "same semantic content -> same hash"."""
    return json.dumps(
        obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def hash_message_for_dedup(message: dict) -> str:
    """Hash the message only (ignore configuration/top-level siblings)."""
    return sha256_hex(canonical_json_bytes(message))


def hash_package_content(package: dict) -> str:
    """Canonical content hash of a single invoice package, used to cache
    AI decisions across batches/messages/tasks that reuse the same
    underlying document content (e.g. Check vs Save re-deliveries)."""
    return sha256_hex(canonical_json_bytes(package))


def new_id(prefix: str) -> str:
    """Durable unique id, at least 12 chars after the prefix requirement
    for actionId is satisfied naturally since token_hex(8) -> 16 hex chars."""
    return f"{prefix}_{secrets.token_hex(8)}{int(time.time() * 1000) % 100000}"


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
