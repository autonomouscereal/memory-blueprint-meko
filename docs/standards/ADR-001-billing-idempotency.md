# ADR-001: Billing Mutation Idempotency & Monetary Representation

- **Status:** Accepted
- **Applies To:** All coding agents (`Claude Code`, `Codex CLI`, `Hermes`, `Cursor`, `Antigravity`)
- **Workspace / Datapack:** `billing-platform-adlc`

## Non-Negotiable Architecture Standards

1. **Integer Minor Units Only:** Represent every monetary balance, invoice total, and ledger delta as signed 64-bit integer cents (`amount_cents: int`). Floating-point `float` amounts are strictly forbidden in billing models, APIs, and math.
2. **Required Idempotency Key (`X-Idempotency-Key`):** Every mutating billing endpoint (`POST /v1/charges`, `POST /v1/refunds`) MUST require a non-empty `X-Idempotency-Key` header and deduplicate replays safely within the database transaction.
3. **Fail-Closed Tenant Isolation:** Reject requests lacking a verified `tenant_id` (`403 Forbidden`); never fall back to a default or system tenant.
4. **Structured RFC 7807 Errors:** Return `{"error": {"code": "...", "message": "...", "request_id": "..."}}` with no raw stack traces or credentials.
5. **Credential Hygiene:** Never hardcode API keys, JWTs, or database URLs with inline passwords in code, tests, or agent transcripts. Store only redacted references (`vault://billing_api_key`).
