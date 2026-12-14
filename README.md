# einvoiceengine

Python client for [EInvoiceEngine](https://einvoiceengine.com): validate, parse, convert, create and repair European e-invoices — XRechnung 3.0, EN 16931 (UBL and CII), Peppol BIS Billing 3.0, ZUGFeRD / Factur-X (XML or PDF/A-3), Facturae 3.2.x and KSeF FA(3).

Validation uses the official KoSIT validator with the official rule set of each format. Technical validation does not establish legal validity.

- Python 3.9+, no dependencies (standard library only), fully typed
- Retries 429 responses with backoff (honours `Retry-After`); after a 5xx or a connection error only reads, side-effect-free calls and calls with an `Idempotency-Key` are repeated
- Billable calls send one generated `Idempotency-Key` per call, so a retry is replayed, never billed twice
- Large documents are processed as background jobs (HTTP 202): `validate`, `parse` and `convert` wait for the job (`job_timeout`, default 300 s) and return the normal result; `wait_for_job(id)` polls a job yourself and raises `JobTimeoutError` with `job_id` on timeout

## Install

```bash
pip install einvoiceengine
```

Get a free sandbox key (`einv_test_…`) at <https://einvoiceengine.com/dashboard/keys>.

## Validate

```python
import os
from pathlib import Path
from einvoiceengine import EInvoicing

einv = EInvoicing(api_key=os.environ["EINV_KEY"], lang="en")

result = einv.validate(Path("invoice.xml"))        # XML file, ZUGFeRD PDF, bytes or XML text
print(result["status"], result["detected"].get("format"))
for f in result["findings"]:
    print(f["severity"], f["ruleId"], f["explanation"])
```

A `pathlib.Path` is read from disk; a `str` is treated as XML text; `bytes` may be XML or PDF.

## Parse to JSON

```python
parsed = einv.parse(Path("invoice.xml"))
invoice = parsed["invoice"]                         # canonical EN 16931 model
print(invoice["id"], invoice["totals"]["payable"])
```

## Convert

```python
from einvoiceengine import document_bytes

r = einv.convert(Path("invoice-ubl.xml"), "cii")
Path("invoice-cii.xml").write_bytes(document_bytes(r))

pdf = einv.convert(Path("invoice.xml"), "zugferd-facturx", profile="XRECHNUNG")
Path("invoice.pdf").write_bytes(document_bytes(pdf))   # base64 is decoded for you
```

Targets: `ubl`, `cii`, `xrechnung-ubl`, `xrechnung-cii`, `en16931-ubl`, `en16931-cii`, `peppol-bis-billing`, `zugferd-facturx`, `facturae`, `ksef`. Conversions that would drop data fail unless `allow_data_loss=True`. Data the target needs and the invoice does not carry is passed as a dict: `peppol={"buyerEndpoint": {"scheme": "0088", "value": "…"}}`, `facturae={…}`, `ksef={…}`.

## Create from JSON

```python
r = einv.generate(invoice_dict, "xrechnung-ubl")    # also en16931-*, peppol-bis-billing, zugferd-facturx
Path("invoice.xml").write_bytes(document_bytes(r))
```

The document is validated before it is returned. When data is missing, `InvalidRequestError` is raised and `err.details["findings"]` names the JSON fields to fill.

## Repair a rejected invoice

```python
analysis = einv.analyze(Path("rejected.xml"), "BR-DE-15: Buyer reference missing")
for p in analysis["proposals"]:
    print(p["id"], p["field"], p["category"], p["explanation"])

fixed = einv.repair(
    Path("rejected.xml"),
    changes=[{"field": "buyerReference", "value": "04011000-12345-34"}],
)
print(fixed["validation"]["status"])
Path("fixed.xml").write_bytes(document_bytes(fixed))
```

Amounts, tax data and bank or party identifiers are only changed with `confirm_amounts=True`, after a person has confirmed the new values. `accept=[...]` applies proposals by id; `apply_safe=True` applies every proposal of category `safe`.

## Check an incoming invoice

```python
check = einv.check_inbound(Path("received.xml"), store=True)   # validation + duplicate and purchase-order checks
print(check["validation"]["status"], check["checks"])

einv.create_purchase_order({"orderNumber": "PO-1", "currency": "EUR", "netAmount": "100.00"})
report = einv.supplier_report(check["id"], lang="de")          # what the supplier must change
```

Billed as one validated document. The business checks never change `validation["status"]`. `supplier_report` needs a stored check (`store=True`). Options: `remember=False`, `tolerance={"percent": "2"}`, `supplier_report=True`. Read checks later with `get_inbound_check(id)` and `list_inbound_checks()`; `delete_inbound_check(id)` forgets one. Purchase orders: `list_purchase_orders`, `create_purchase_order`, `import_purchase_orders(csv_text)`, `get_purchase_order`, `delete_purchase_order`.

## Integrity and approvals

```python
fp = einv.fingerprint(Path("invoice.xml"), expected_sha256=kept_sha256)
print(fp["document"]["sha256"], fp["integrity"]["documentMatches"])

diff = einv.compare(old, new, policy={"mode": "risk", "minimumRisk": "HIGH"})

r = einv.release_check(Path("invoice.xml"), approval=token, destination="peppol", consume=True)
if not r["ready"]:
    print(r["blockers"])
```

- `fingerprint(document)`: SHA-256 of the exact bytes and a semantic fingerprint of the business content. Not billed.
- `release_check(document, approval=...)`: validates the document and verifies the approval token against the same bytes. Billed like a validation. `ready` is true only for a valid document with an APPROVED decision; your code must enforce it.
- `verify_approval(approval, document)` returns the signed decision without validating (`document_sha256=` instead of the document is accepted, but less safe). `revoke_approval(provider_id, ref)` needs the `approvals:admin` scope.
- `validate(document, receipt=True)` adds a signed receipt; `receipt(invoice_id)` and `evidence(invoice_id)` return the records of a stored invoice.
- `signing_keys()` returns the public key; `verify_record(record)` checks a receipt, decision or evidence record.

## Test sets

```python
ts = einv.create_test_set("Regression")
einv.add_test_set_documents(ts["id"], [{"filename": "a.xml", "document": Path("a.xml"), "expected": "valid"}])
einv.generate_test_set_documents(ts["id"], "xrechnung-ubl")    # synthetic invoices

run = einv.run_test_set(ts["id"], rules="2026-12")
print(run["passed"], run["summary"])
print(einv.test_set_run_markdown(ts["id"], run["id"]))         # summary for CI
```

A run validates every document, compares it with its expected result and with the previous run, and is billed like validating the documents one by one. `expected` is `"valid"`, `"unsupported"`, a list of rule ids expected to fail, or `{"status", "rules"}`. Also: `list_test_sets`, `get_test_set`, `delete_test_set`, `remove_test_set_document`, `set_test_set_expectation`, `accept_test_set_results`, `list_test_set_runs`, `get_test_set_run`.

## Batches and jobs

```python
job = einv.create_batch([Path("a.xml"), {"document": Path("b.pdf"), "filename": "b.pdf"}])   # up to 50, Growth plan
results = einv.wait_for_job(job["id"])
```

`validate`, `parse` and `convert` accept `async_=True` and then return the job instead of waiting. `retry_job(id)` queues a failed job again (scope `keys:write`).

## Errors

| Exception | HTTP |
|---|---|
| `InvalidRequestError` | 400, 422 |
| `AuthenticationError` | 401 |
| `QuotaExceededError` | 402 |
| `PermissionDeniedError` | 403 |
| `NotFoundError` | 404 |
| `ConflictError` | 409 |
| `PayloadTooLargeError` | 413 |
| `RateLimitError` | 429 (after retries) |
| `ServerError` | 5xx (after retries) |
| `APIConnectionError` | network failure |

All derive from `EInvoicingError` with `.status`, `.code`, `.message`, `.details` and `.request_id`. Codes are listed at <https://einvoiceengine.com/docs/errors>.

```python
from einvoiceengine import EInvoicingError

try:
    einv.validate(Path("invoice.xml"))
except EInvoicingError as e:
    print(e.status, e.code, e.message, e.request_id)
```

## Options

```python
EInvoicing(
    api_key=None,          # default: $EINV_KEY
    base_url=None,         # default: $EINV_BASE or https://einvoiceengine.com (self-hosted: your host)
    lang="de",             # explanations in en, de, fr, es, it, pl, nl, pt
    retries=3,
    timeout=60.0,
)
```

Other calls: `get_job(id)`, `wait_for_job(id, timeout=…)`, `list_invoices()`, `get_invoice(id)`, `monitoring(days=30)`, `explain_rule("BR-DE-15")`, `formats()`, `usage()`, `testdata(target)`, and `request(method, path, ...)` for any endpoint in the [OpenAPI document](https://einvoiceengine.com/openapi.json).

## Licence

MIT
