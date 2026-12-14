# Changelog

## 0.1.1 (2026-12-14)

- `validate`, `parse` and `convert` handle HTTP 202 background jobs (documents above the synchronous size limit): the client polls `GET /v1/jobs/{id}` and returns the same result as the synchronous call. Before, the job dict was returned in place of the result. `validate(..., async_=True)` still returns the job. Timeout: `job_timeout` (client or per call, default 300 s); a timeout raises `JobTimeoutError` with `job_id`, a failed job raises `EInvoicingError` with the job's error code.
- New `wait_for_job(job_id, timeout=None, interval=1.0)`.
- Safe retries: after a 5xx or a connection error only GET/PUT/DELETE, side-effect-free calls (compare, analyze, testdata) and calls with an `Idempotency-Key` are repeated. A POST sent through `request()` without a key is no longer repeated, so it cannot create duplicates. 429 is still retried. `request()` accepts `idempotency_key` and `safe`.
- A 409 `idempotency_in_progress` (first attempt still running) is retried with backoff.
- New options: `validate(receipt=, revocation_check=)`, `parse(async_=)`, `convert(async_=, peppol=, facturae=, ksef=)` (target data is sent as a JSON body), `generate(rules=)`, `compare(policy=)`.
- Incoming invoices: `check_inbound` (`POST /v1/invoices/inbound`), `list_inbound_checks`, `get_inbound_check`, `delete_inbound_check`, `supplier_report`.
- Integrity and approvals: `fingerprint`, `receipt`, `evidence`, `release_check`, `verify_approval`, `revoke_approval`, `signing_keys`, `verify_record`.
- Test sets: `list_test_sets`, `create_test_set`, `get_test_set`, `delete_test_set`, `add_test_set_documents`, `generate_test_set_documents`, `remove_test_set_document`, `set_test_set_expectation`, `accept_test_set_results`, `run_test_set`, `list_test_set_runs`, `get_test_set_run`, `test_set_run_markdown`.
- Purchase orders: `list_purchase_orders`, `create_purchase_order`, `import_purchase_orders`, `get_purchase_order`, `delete_purchase_order`.
- Also new: `create_batch` (`POST /v1/batches`), `retry_job`, `list_invoices`, `get_invoice`, `monitoring`.

## 0.1.0

- First release.
