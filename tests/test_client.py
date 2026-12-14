import base64
import io
import json
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path

import pytest

import einvoiceengine
from einvoiceengine import (
    APIConnectionError,
    AuthenticationError,
    EInvoicing,
    InvalidRequestError,
    QuotaExceededError,
    RateLimitError,
    ServerError,
    document_bytes,
)

XML = '<?xml version="1.0" encoding="UTF-8"?><Invoice xmlns="urn:oasis:names:specification:ubl:schema:xsd:Invoice-2"><ID>RE-1</ID></Invoice>'
PDF = b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\nfake"

VALID = {
    "id": "6f1d7c1e-0000-4000-8000-000000000001",
    "object": "validation",
    "status": "valid",
    "valid": True,
    "invoiceId": None,
    "stored": False,
    "livemode": False,
    "detected": {"format": "xrechnung", "syntax": "ubl"},
    "summary": {"errors": 0, "warnings": 0, "infos": 0},
    "findings": [],
}


class FakeResponse:
    def __init__(self, status, body, headers):
        self.status = status
        self._body = body
        self.headers = headers

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _headers(d):
    m = Message()
    for k, v in d.items():
        m[k] = v
    return m


class Server:
    """Queue of canned responses; records every request sent through urllib."""

    def __init__(self, monkeypatch):
        self.queue = []
        self.requests = []
        monkeypatch.setattr(urllib.request, "urlopen", self.urlopen)
        monkeypatch.setattr(EInvoicing, "_sleep", staticmethod(lambda s: self.sleeps.append(s)))
        self.sleeps = []

    def reply(self, status=200, body=None, headers=None, raw=None):
        h = {"Content-Type": "application/json", "X-Request-Id": "req_1"}
        h.update(headers or {})
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else b"")
        self.queue.append((status, data, h))
        return self

    def fail(self, exc):
        self.queue.append(exc)
        return self

    def urlopen(self, req, timeout=None):
        self.requests.append(req)
        item = self.queue.pop(0)
        if isinstance(item, Exception):
            raise item
        status, data, h = item
        if status >= 400:
            raise urllib.error.HTTPError(req.full_url, status, "error", _headers(h), io.BytesIO(data))
        return FakeResponse(status, data, _headers(h))

    @property
    def last(self):
        return self.requests[-1]


@pytest.fixture
def server(monkeypatch):
    return Server(monkeypatch)


@pytest.fixture
def client():
    return EInvoicing("einv_test_abc", lang="de")


def hdr(req, name):
    return {k.lower(): v for k, v in req.header_items()}.get(name.lower())


def test_requires_key(monkeypatch):
    monkeypatch.delenv("EINV_KEY", raising=False)
    with pytest.raises(ValueError):
        EInvoicing()


def test_key_from_env(monkeypatch):
    monkeypatch.setenv("EINV_KEY", "einv_test_env")
    assert EInvoicing().api_key == "einv_test_env"


def test_validate_xml_text(server, client):
    server.reply(body=VALID)
    r = client.validate(XML)
    assert r["valid"] is True
    req = server.last
    assert req.get_method() == "POST"
    assert req.full_url == "https://einvoiceengine.com/v1/invoices/validate?store=false"
    assert hdr(req, "Authorization") == "Bearer einv_test_abc"
    assert hdr(req, "Content-Type") == "application/xml"
    assert hdr(req, "Accept-Language") == "de"
    assert hdr(req, "Idempotency-Key")
    assert req.data == XML.encode()


def test_validate_pdf_path_and_rules(server, client, tmp_path):
    f = tmp_path / "invoice.pdf"
    f.write_bytes(PDF)
    server.reply(body=VALID)
    client.validate(f, rules="2026-12", store=True)
    assert hdr(server.last, "Content-Type") == "application/pdf"
    assert server.last.data == PDF
    assert "store=true" in server.last.full_url and "rules=2026-12" in server.last.full_url


def test_parse(server, client):
    server.reply(body={"object": "parsed_invoice", "invoice": {"id": "RE-1"}, "detected": {}, "warnings": []})
    r = client.parse(XML.encode())
    assert r["invoice"]["id"] == "RE-1"
    assert server.last.full_url.endswith("/v1/invoices/parse?store=false")


def test_convert_to_pdf_and_decode(server, client):
    server.reply(body={"object": "conversion", "document": base64.b64encode(PDF).decode(), "target": {"format": "zugferd-facturx", "mediaType": "application/pdf", "encoding": "base64"}, "validation": VALID})
    r = client.convert(XML, "zugferd-facturx", profile="XRECHNUNG")
    assert document_bytes(r) == PDF
    url = server.last.full_url
    assert "target=zugferd-facturx" in url and "profile=XRECHNUNG" in url and "allowDataLoss" not in url


def test_convert_xml_result(server, client):
    server.reply(body={"document": "<x/>", "target": {"format": "cii", "mediaType": "application/xml"}, "validation": VALID})
    r = client.convert(XML, "cii", allow_data_loss=True)
    assert document_bytes(r) == b"<x/>"
    assert "allowDataLoss=true" in server.last.full_url


def test_generate_sends_json(server, client):
    server.reply(body={"object": "generated_invoice", "document": "<Invoice/>", "target": {"format": "xrechnung-ubl", "mediaType": "application/xml"}, "validation": VALID})
    client.generate({"id": "RE-1", "currency": "EUR"}, "xrechnung-ubl")
    req = server.last
    assert hdr(req, "Content-Type") == "application/json"
    assert json.loads(req.data) == {"invoice": {"id": "RE-1", "currency": "EUR"}}
    assert "target=xrechnung-ubl" in req.full_url


def test_analyze_and_repair(server, client):
    server.reply(body={"proposals": [{"id": "p1", "ruleId": "BR-DE-15", "field": "buyerReference"}], "fixable": True})
    a = client.analyze(XML, "BR-DE-15 rejected")
    assert a["proposals"][0]["id"] == "p1"
    assert json.loads(server.last.data) == {"document": XML, "encoding": "utf8", "message": "BR-DE-15 rejected"}
    assert hdr(server.last, "Idempotency-Key") is None

    server.reply(body={"object": "fixed_invoice", "document": "<Invoice/>", "target": {"format": "xrechnung-ubl"}, "validation": VALID, "applied": []})
    client.repair(XML, changes=[{"field": "buyerReference", "value": "04011000-12345-34"}], accept=["p1"], confirm_amounts=True)
    body = json.loads(server.last.data)
    assert body["changes"] == [{"field": "buyerReference", "value": "04011000-12345-34"}]
    assert body["accept"] == ["p1"] and body["confirmAmounts"] is True and "applySafe" not in body
    assert server.last.full_url.endswith("/v1/invoices/fix?store=false")


def test_repair_pdf_is_base64(server, client):
    server.reply(body={"document": "x", "validation": VALID, "applied": []})
    client.fix(PDF, apply_safe=True)
    body = json.loads(server.last.data)
    assert body["encoding"] == "base64" and base64.b64decode(body["document"]) == PDF and body["applySafe"] is True


def test_compare(server, client):
    server.reply(body={"equal": True, "differences": []})
    assert client.compare(XML, XML)["equal"] is True
    assert json.loads(server.last.data)["a"]["encoding"] == "utf8"


def test_get_requests_escape_ids(server, client):
    server.reply(body={"ruleId": "BR-DE-15"})
    client.explain_rule("BR-DE-15")
    assert server.last.get_method() == "GET" and server.last.full_url.endswith("/v1/rules/BR-DE-15")
    server.reply(body={"id": "a/b", "object": "job", "status": "queued"})
    client.get_job("a/b")
    assert server.last.full_url.endswith("/v1/jobs/a%2Fb")


def test_error_mapping(server, client):
    server.reply(401, {"error": {"code": "invalid_api_key", "message": "Unknown key", "status": 401, "requestId": "req_9", "docs": "https://einvoiceengine.com/docs/errors#invalid_api_key"}})
    with pytest.raises(AuthenticationError) as e:
        client.validate(XML)
    assert e.value.code == "invalid_api_key" and e.value.request_id == "req_9" and e.value.status == 401
    assert "invalid_api_key" in str(e.value)

    server.reply(402, {"error": {"code": "quota_exceeded", "message": "Allowance used", "status": 402, "requestId": "r", "docs": ""}})
    with pytest.raises(QuotaExceededError):
        client.validate(XML)

    details = {"findings": [{"ruleId": "BR-DE-15", "fields": ["buyerReference"]}]}
    server.reply(422, {"error": {"code": "generated_document_invalid", "message": "Missing data", "status": 422, "details": details, "requestId": "r", "docs": ""}})
    with pytest.raises(InvalidRequestError) as e:
        client.generate({}, "xrechnung-ubl")
    assert e.value.details == details


def test_non_json_error(server, client):
    server.reply(400, raw=b"bad gateway text", headers={"Content-Type": "text/plain"})
    with pytest.raises(InvalidRequestError) as e:
        client.formats()
    assert e.value.code == "http_error" and e.value.request_id == "req_1"


def test_retries_429_with_retry_after_then_succeeds(server, client):
    server.reply(429, {"error": {"code": "rate_limited", "message": "slow", "status": 429, "requestId": "r", "docs": ""}}, headers={"Retry-After": "2"})
    server.reply(503, {"error": {"code": "unavailable", "message": "x", "status": 503, "requestId": "r", "docs": ""}})
    server.reply(body=VALID)
    assert client.validate(XML)["valid"]
    assert len(server.requests) == 3
    assert server.sleeps[0] == 2.0
    keys = {hdr(r, "Idempotency-Key") for r in server.requests}
    assert len(keys) == 1, "retries must reuse the idempotency key"


def test_gives_up_after_retries(server):
    c = EInvoicing("einv_test_abc", retries=1)
    for _ in range(2):
        server.reply(500, {"error": {"code": "internal", "message": "boom", "status": 500, "requestId": "r", "docs": ""}})
    with pytest.raises(ServerError):
        c.usage()
    server.reply(429, {"error": {"code": "rate_limited", "message": "x", "status": 429, "requestId": "r", "docs": ""}})
    server.reply(429, {"error": {"code": "rate_limited", "message": "x", "status": 429, "requestId": "r", "docs": ""}})
    with pytest.raises(RateLimitError):
        c.usage()


def test_connection_error(server):
    c = EInvoicing("einv_test_abc", retries=1, base_url="https://self-hosted.example/")
    server.fail(urllib.error.URLError("refused")).fail(urllib.error.URLError("refused"))
    with pytest.raises(APIConnectionError) as e:
        c.formats()
    assert "self-hosted.example/v1/formats" in str(e.value)
    assert len(server.requests) == 2


def test_204_returns_none(server, client):
    server.reply(204, raw=b"")
    assert client.request("DELETE", "/v1/invoices/x") is None


def test_bad_document_type(client):
    with pytest.raises(TypeError):
        client.validate(123)  # type: ignore[arg-type]


def test_version():
    assert einvoiceengine.__version__ == "0.1.1"


# ARC-006: background jobs (HTTP 202) and safe retries

JOB = {"id": "job_1", "object": "job", "type": "validate", "status": "queued", "createdAt": "2026-01-01T00:00:00Z", "statusUrl": "/v1/jobs/job_1"}


def test_validate_waits_for_a_background_job(server, client):
    server.reply(202, JOB)
    server.reply(body={**JOB, "status": "running"})
    server.reply(body={**JOB, "status": "succeeded", "result": VALID})
    r = client.validate(XML)
    assert r["valid"] is True and r["object"] == "validation"
    assert [q.full_url.split("/v1/")[1] for q in server.requests] == ["invoices/validate?store=false", "jobs/job_1", "jobs/job_1"]


def test_async_flag_returns_the_job(server, client):
    server.reply(202, JOB)
    assert client.validate(XML, async_=True)["object"] == "job"
    assert len(server.requests) == 1


def test_failed_job_raises_with_its_code(server, client):
    server.reply(202, {**JOB, "type": "convert"})
    server.reply(body={**JOB, "status": "failed", "error": "source_invalid", "result": {"error": {"code": "source_invalid", "message": "fix it"}}})
    with pytest.raises(einvoiceengine.EInvoicingError) as e:
        client.convert(XML, "cii")
    assert e.value.code == "source_invalid" and e.value.message == "fix it"


def test_job_timeout(server, client, monkeypatch):
    clock = iter(range(0, 1000, 10))
    monkeypatch.setattr(einvoiceengine.client.time, "monotonic", lambda: float(next(clock)))
    server.reply(202, JOB)
    for _ in range(5):
        server.reply(body=JOB)
    with pytest.raises(einvoiceengine.JobTimeoutError) as e:
        client.parse(XML, job_timeout=25)
    assert e.value.job_id == "job_1" and e.value.code == "job_timeout"


def test_post_without_key_is_not_repeated_after_5xx(server, client):
    server.reply(502, {"error": {"code": "bad_gateway", "message": "x"}})
    with pytest.raises(ServerError):
        client.request("POST", "/v1/test-sets", json_body={"name": "a"})
    assert len(server.requests) == 1
    server.fail(urllib.error.URLError("reset"))
    with pytest.raises(APIConnectionError):
        client.request("POST", "/v1/test-sets", json_body={"name": "a"})
    assert len(server.requests) == 2


def test_post_with_key_or_safe_is_repeated(server, client):
    server.reply(502, {"error": {"code": "bad_gateway", "message": "x"}})
    server.reply(body={"id": "ts_1"})
    client.request("POST", "/v1/test-sets", json_body={"name": "a"}, idempotency_key="k-1")
    assert [hdr(r, "Idempotency-Key") for r in server.requests] == ["k-1", "k-1"]
    server.fail(urllib.error.URLError("reset")).reply(body={"equal": True})
    assert client.compare(XML, XML)["equal"] is True
    server.reply(409, {"error": {"code": "idempotency_in_progress", "message": "busy"}}).reply(body=VALID)
    assert client.validate(XML)["valid"]


# 0.1.1: options and endpoints added after the SDK audit

ID = "6f1d7c1e-0000-4000-8000-000000000001"


def path(req):
    return req.full_url.split("einvoiceengine.com", 1)[1]


def test_validate_receipt_and_revocation_check(server, client):
    server.reply(body={**VALID, "receipt": {"object": "validation_receipt"}})
    r = client.validate(XML, receipt=True, revocation_check=False)
    assert r["receipt"]["object"] == "validation_receipt"
    assert path(server.last) == "/v1/invoices/validate?store=false&receipt=true&revocationCheck=false"


def test_parse_and_convert_async_return_the_job(server, client):
    server.reply(202, JOB).reply(202, JOB)
    assert client.parse(XML, async_=True)["object"] == "job"
    assert path(server.last) == "/v1/invoices/parse?store=false&async=true"
    assert client.convert(XML, "cii", async_=True)["object"] == "job"
    assert "async=true" in server.last.full_url and len(server.requests) == 2


def test_convert_peppol_sends_json(server, client):
    server.reply(body={"document": "<x/>", "target": {"format": "peppol-bis-billing"}, "validation": VALID})
    peppol = {"buyerEndpoint": {"scheme": "0088", "value": "4000001000005"}}
    client.convert(XML, "peppol-bis-billing", peppol=peppol)
    req = server.last
    assert hdr(req, "Content-Type") == "application/json" and hdr(req, "Idempotency-Key")
    assert json.loads(req.data) == {"document": XML, "encoding": "utf8", "peppol": peppol}
    assert path(req) == "/v1/invoices/convert?target=peppol-bis-billing&store=false"


def test_generate_rules(server, client):
    server.reply(body={"document": "<Invoice/>", "target": {}, "validation": VALID})
    client.generate({"id": "RE-1"}, "xrechnung-ubl", rules="2026-12")
    assert path(server.last) == "/v1/invoices/generate?target=xrechnung-ubl&rules=2026-12&store=false"


def test_compare_policy(server, client):
    server.reply(body={"equal": False, "reapproval": {"required": True}})
    client.compare(XML, XML, policy={"mode": "risk", "minimumRisk": "HIGH"})
    assert json.loads(server.last.data)["policy"] == {"mode": "risk", "minimumRisk": "HIGH"}
    server.reply(body={"equal": True})
    client.compare(XML, XML)
    assert "policy" not in json.loads(server.last.data)


def test_check_inbound_raw_and_json(server, client):
    server.reply(body={"object": "inbound_check", "checks": []})
    assert client.check_inbound(XML, remember=False)["object"] == "inbound_check"
    req = server.last
    assert path(req) == "/v1/invoices/inbound?remember=false"
    assert req.data == XML.encode() and hdr(req, "Content-Type") == "application/xml" and hdr(req, "Idempotency-Key")

    server.reply(body={"object": "inbound_check"})
    client.check_inbound(PDF, store=True, tolerance={"percent": "2"}, supplier_report={"lang": "de", "share": True})
    body = json.loads(server.last.data)
    assert body["encoding"] == "base64" and base64.b64decode(body["document"]) == PDF
    assert body["tolerance"] == {"percent": "2"} and body["supplierReport"] == {"lang": "de", "share": True}
    assert path(server.last) == "/v1/invoices/inbound?store=true"


def test_inbound_checks_read_delete_report(server, client):
    server.reply(body={"object": "list", "data": []}).reply(body={"id": ID, "result": None}).reply(204, raw=b"").reply(body={"text": "..."})
    client.list_inbound_checks(limit=5)
    assert path(server.last) == "/v1/inbound-checks?limit=5"
    assert client.get_inbound_check(ID)["result"] is None
    assert server.last.get_method() == "GET" and path(server.last) == f"/v1/inbound-checks/{ID}"
    assert client.delete_inbound_check(ID) is None
    assert server.last.get_method() == "DELETE"
    client.supplier_report(ID, lang="fr", share=True)
    assert path(server.last) == f"/v1/inbound-checks/{ID}/supplier-report"
    assert json.loads(server.last.data) == {"lang": "fr", "share": True}


def test_fingerprint(server, client):
    server.reply(body={"object": "invoice_fingerprint", "integrity": {"documentMatches": True}})
    r = client.fingerprint(XML, expected_sha256="ab" * 32)
    assert r["integrity"]["documentMatches"] is True
    assert path(server.last) == "/v1/invoices/fingerprint"
    assert json.loads(server.last.data) == {"document": XML, "encoding": "utf8", "expectedSha256": "ab" * 32}
    assert hdr(server.last, "Idempotency-Key") is None


def test_receipt_evidence_and_public_records(server, client):
    for _ in range(4):
        server.reply(body={"ok": True})
    client.receipt(ID)
    assert path(server.last) == f"/v1/invoices/{ID}/receipt"
    client.evidence(ID)
    assert path(server.last) == f"/v1/invoices/{ID}/evidence"
    client.signing_keys()
    assert server.last.get_method() == "GET" and path(server.last) == "/public/signing-keys"
    assert hdr(server.last, "Authorization") is None
    record = {"object": "validation_receipt", "signature": {"value": "x"}}
    client.verify_record(record)
    assert path(server.last) == "/public/evidence/verify" and json.loads(server.last.data) == record
    assert hdr(server.last, "Authorization") is None


def test_release_check(server, client):
    server.reply(body={"object": "release_readiness", "ready": True})
    assert client.release_check(XML, approval="a.b.c", destination="peppol", consume=True)["ready"] is True
    req = server.last
    assert path(req) == "/v1/invoices/release-check" and hdr(req, "Idempotency-Key")
    assert json.loads(req.data) == {"document": XML, "encoding": "utf8", "approval": "a.b.c", "destination": "peppol", "consume": True}


def test_verify_and_revoke_approval(server, client):
    server.reply(body={"object": "approval_decision", "decision": "APPROVED", "allowed": True})
    assert client.verify_approval("a.b.c", XML, action="release")["allowed"] is True
    assert path(server.last) == "/v1/approvals/verify" and hdr(server.last, "Idempotency-Key")
    assert json.loads(server.last.data) == {"document": XML, "encoding": "utf8", "approval": "a.b.c", "action": "release"}

    server.reply(body={"decision": "DOCUMENT_MODIFIED", "allowed": False})
    client.verify_approval("a.b.c", document_sha256="cd" * 32)
    assert json.loads(server.last.data) == {"documentSha256": "cd" * 32, "approval": "a.b.c"}
    with pytest.raises(ValueError):
        client.verify_approval("a.b.c")

    server.reply(body={"revoked": True})
    client.revoke_approval(ID, "PO-7", reason="withdrawn")
    assert path(server.last) == "/v1/approvals/revoke"
    assert json.loads(server.last.data) == {"providerId": ID, "ref": "PO-7", "reason": "withdrawn"}
    assert hdr(server.last, "Idempotency-Key") is None


def test_invoices_monitoring_and_job_retry(server, client):
    for _ in range(4):
        server.reply(body={"object": "x"})
    client.list_invoices(limit=10, status="invalid")
    assert path(server.last) == "/v1/invoices?limit=10&status=invalid"
    client.get_invoice(ID)
    assert path(server.last) == f"/v1/invoices/{ID}"
    client.monitoring(7)
    assert path(server.last) == "/v1/monitoring?days=7"
    client.retry_job("job/1")
    assert server.last.get_method() == "POST" and path(server.last) == "/v1/jobs/job%2F1/retry"
    assert server.last.data is None and hdr(server.last, "Idempotency-Key") is None


def test_create_batch(server, client):
    server.reply(202, {**JOB, "type": "batch"})
    job = client.create_batch([XML, {"document": PDF, "filename": "b.pdf"}])
    assert job["object"] == "job" and len(server.requests) == 1
    body = json.loads(server.last.data)
    assert path(server.last) == "/v1/batches" and hdr(server.last, "Idempotency-Key")
    assert body["operation"] == "validate"
    assert body["documents"][0] == {"document": XML, "encoding": "utf8"}
    assert body["documents"][1]["encoding"] == "base64" and body["documents"][1]["filename"] == "b.pdf"


def test_purchase_orders(server, client):
    order = {"orderNumber": "PO-1", "currency": "EUR", "netAmount": "100.00", "lines": []}
    server.reply(201, {**order, "created": True})
    assert client.create_purchase_order(order, replace=True)["created"] is True
    assert path(server.last) == "/v1/purchase-orders" and hdr(server.last, "Idempotency-Key")
    assert json.loads(server.last.data) == {**order, "replace": True}
    assert "replace" not in order

    server.reply(body={"object": "list", "data": [], "total": 0}).reply(body={"imported": 2}).reply(body=order).reply(204, raw=b"")
    client.list_purchase_orders(q="PO", status="open", limit=5)
    assert path(server.last) == "/v1/purchase-orders?q=PO&status=open&limit=5"
    client.import_purchase_orders("orderNumber,currency\nPO-2,EUR\n")
    assert path(server.last) == "/v1/purchase-orders/import" and json.loads(server.last.data)["csv"].startswith("orderNumber")
    client.get_purchase_order(ID)
    assert path(server.last) == f"/v1/purchase-orders/{ID}"
    assert client.delete_purchase_order(ID) is None and server.last.get_method() == "DELETE"


def test_test_sets(server, client):
    server.reply(body={"data": []}).reply(201, {"id": ID, "name": "Regression"}).reply(body={"id": ID, "documents": []}).reply(204, raw=b"")
    client.list_test_sets()
    assert server.last.get_method() == "GET" and path(server.last) == "/v1/test-sets"
    client.create_test_set("Regression", "nightly")
    assert json.loads(server.last.data) == {"name": "Regression", "description": "nightly"}
    assert hdr(server.last, "Idempotency-Key") is None
    client.get_test_set(ID)
    assert path(server.last) == f"/v1/test-sets/{ID}"
    client.delete_test_set(ID)
    assert server.last.get_method() == "DELETE"

    server.reply(201, {"added": 2}).reply(201, {"added": 3})
    client.add_test_set_documents(ID, [{"filename": "a.xml", "document": XML, "expected": "valid"}, {"filename": "b.pdf", "document": PDF, "expected": ["BR-DE-15"]}])
    docs = json.loads(server.last.data)["documents"]
    assert docs[0] == {"filename": "a.xml", "expected": "valid", "document": XML, "encoding": "utf8"}
    assert docs[1]["encoding"] == "base64" and docs[1]["expected"] == ["BR-DE-15"]
    client.generate_test_set_documents(ID, "xrechnung-ubl", ["valid-minimal"])
    assert json.loads(server.last.data) == {"generate": {"target": "xrechnung-ubl", "cases": ["valid-minimal"]}}
    assert path(server.last) == f"/v1/test-sets/{ID}/documents"

    server.reply(body={"id": "d1"}).reply(204, raw=b"").reply(body={"updated": 1})
    client.set_test_set_expectation(ID, "d1", None)
    assert server.last.get_method() == "PATCH" and json.loads(server.last.data) == {"expected": None}
    assert path(server.last) == f"/v1/test-sets/{ID}/documents/d1"
    client.remove_test_set_document(ID, "d1")
    assert server.last.get_method() == "DELETE"
    client.accept_test_set_results(ID, run_id="r1", document_ids=["d1"])
    assert path(server.last) == f"/v1/test-sets/{ID}/expectations/accept"
    assert json.loads(server.last.data) == {"runId": "r1", "documentIds": ["d1"]}


def test_test_set_runs(server, client):
    server.reply(201, {"id": "r1", "passed": True})
    assert client.run_test_set(ID, rules="2026-12", compare_rules="2027-02")["passed"] is True
    assert path(server.last) == f"/v1/test-sets/{ID}/runs" and hdr(server.last, "Idempotency-Key")
    assert json.loads(server.last.data) == {"rules": "2026-12", "compareRules": "2027-02"}

    server.reply(201, {"id": "r2", "passed": False})
    client.run_test_set(ID)
    assert json.loads(server.last.data) == {} and hdr(server.last, "Content-Type") == "application/json"

    server.reply(body={"data": []}).reply(body={"id": "r1", "results": []})
    client.list_test_set_runs(ID, limit=3)
    assert path(server.last) == f"/v1/test-sets/{ID}/runs?limit=3"
    client.get_test_set_run(ID, "r1")
    assert path(server.last) == f"/v1/test-sets/{ID}/runs/r1"
    server.reply(raw=b"# Run r1\n", headers={"Content-Type": "text/markdown; charset=utf-8"})
    assert client.test_set_run_markdown(ID, "r1") == "# Run r1\n"
    assert path(server.last) == f"/v1/test-sets/{ID}/runs/r1?format=markdown"
