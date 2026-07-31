A2A_VERSION = "1.0"
A2A_CONTENT_TYPE = "application/a2a+json"

# Task states (ProtoJSON strings, per A2A 1.0)
TASK_STATE_SUBMITTED = "TASK_STATE_SUBMITTED"
TASK_STATE_WORKING = "TASK_STATE_WORKING"
TASK_STATE_INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
TASK_STATE_COMPLETED = "TASK_STATE_COMPLETED"
TASK_STATE_CANCELED = "TASK_STATE_CANCELED"
TASK_STATE_FAILED = "TASK_STATE_FAILED"

TERMINAL_STATES = {TASK_STATE_COMPLETED, TASK_STATE_CANCELED, TASK_STATE_FAILED}

ROLE_USER = "ROLE_USER"
ROLE_AGENT = "ROLE_AGENT"

MEDIA_BATCH = "application/vnd.ga5.invoice-claim-batch+json"
MEDIA_PROPOSALS = "application/vnd.ga5.invoice-action-proposals+json"
MEDIA_RESULTS = "application/vnd.ga5.invoice-action-results+json"
MEDIA_RECEIPTS = "application/vnd.ga5.invoice-action-receipts+json"

ACTIONS = {
    "settle_invoice",
    "request_approval",
    "hold_invoice",
    "reject_duplicate",
    "open_exception",
}

MAX_RESPONSE_BYTES = 512 * 1024
