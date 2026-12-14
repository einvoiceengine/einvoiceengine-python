"""Client for EInvoiceEngine (https://einvoiceengine.com). Standard library only.

    from einvoiceengine import EInvoicing

    einv = EInvoicing(api_key=os.environ["EINV_KEY"])
    result = einv.validate(Path("invoice.xml"))
    if not result["valid"]:
        for f in result["findings"]:
            print(f["ruleId"], f["explanation"])

429 responses are retried with backoff (honouring Retry-After). After a 5xx or a connection
error a request is repeated only when that is safe: reads, side-effect-free calls, and calls with
an Idempotency-Key (generated once per call for the billable endpoints), so a retried request is
replayed by the API and never billed or created twice.

Large documents are processed as background jobs (HTTP 202). validate, parse and convert wait for
the job and return the same result as a synchronous call; see :meth:`EInvoicing.wait_for_job`.
"""

from __future__ import annotations

import base64
import json
import os
import random
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union, cast

from . import __version__
from .errors import APIConnectionError, EInvoicingError, JobTimeoutError, error_for
from .types import Analysis, Change, Conversion, FixedInvoice, GeneratedInvoice, Job, ParsedInvoice, Validation

DEFAULT_BASE_URL = "https://einvoiceengine.com"

#: A document: XML text (``str``), raw bytes (XML or PDF), or a path to a file (``os.PathLike``).
Document = Union[str, bytes, bytearray, "os.PathLike[str]"]

_RETRY_STATUS = {429, 500, 502, 503, 504}
#: methods whose repetition has no additional effect
_REPEATABLE_METHODS = {"GET", "HEAD", "PUT", "DELETE", "OPTIONS"}


def _read(doc: Document) -> bytes:
    if isinstance(doc, (bytes, bytearray)):
        return bytes(doc)
    if isinstance(doc, str):
        return doc.encode("utf-8")
    if isinstance(doc, os.PathLike):
        with open(os.fspath(doc), "rb") as fh:
            return fh.read()
    raise TypeError("document must be str (XML text), bytes, or a path (pathlib.Path)")


def _is_pdf(data: bytes) -> bool:
    return data[:4] == b"%PDF"


def _media_type(data: bytes) -> str:
    return "application/pdf" if _is_pdf(data) else "application/xml"


def _json_doc(doc: Document) -> Dict[str, str]:
    data = _read(doc)
    if _is_pdf(data):
        return {"document": base64.b64encode(data).decode("ascii"), "encoding": "base64"}
    try:
        return {"document": data.decode("utf-8"), "encoding": "utf8"}
    except UnicodeDecodeError:
        return {"document": base64.b64encode(data).decode("ascii"), "encoding": "base64"}


def document_bytes(result: Mapping[str, Any]) -> bytes:
    """Bytes of the ``document`` in a convert, generate or fix result (decodes base64 PDFs)."""
    doc = result["document"]
    target = result.get("target") or {}
    if target.get("encoding") == "base64":
        return base64.b64decode(doc)
    return str(doc).encode("utf-8")


def _clean(query: Mapping[str, Any]) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for k, v in query.items():
        if v is None:
            continue
        out[k] = ("true" if v else "false") if isinstance(v, bool) else str(v)
    return out


def _id(value: str) -> str:
    return urllib.parse.quote(str(value), safe="")


def _put(body: Dict[str, Any], **fields: Any) -> Dict[str, Any]:
    """Add the fields that were given (not None) to a JSON body."""
    for k, v in fields.items():
        if v is not None:
            body[k] = v
    return body


class EInvoicing:
    """API client. One instance is safe to reuse; it keeps no connection state.

    :param api_key: ``einv_test_…`` (sandbox) or ``einv_live_…``. Defaults to ``$EINV_KEY``.
    :param base_url: API address (default ``https://einvoiceengine.com``; self-hosted: your host).
    :param lang: language of explanations and suggestions in findings.
    :param retries: retries for 429 and 5xx responses and connection errors (default 3).
    :param timeout: seconds per request (default 60).
    :param job_timeout: seconds validate/parse/convert wait for a background job (default 300).
    """

    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        lang: Optional[str] = None,
        retries: int = 3,
        timeout: float = 60.0,
        job_timeout: float = 300.0,
    ) -> None:
        key = api_key or os.environ.get("EINV_KEY")
        if not key:
            raise ValueError("api_key is required (or set EINV_KEY)")
        self.api_key = key
        self.base_url = (base_url or os.environ.get("EINV_BASE") or DEFAULT_BASE_URL).rstrip("/")
        self.lang = lang
        self.retries = max(0, retries)
        self.timeout = timeout
        self.job_timeout = job_timeout

    # ------------------------------------------------------------------ transport

    def request(
        self,
        method: str,
        path: str,
        *,
        query: Optional[Mapping[str, Any]] = None,
        json_body: Any = None,
        body: Optional[bytes] = None,
        content_type: Optional[str] = None,
        idempotent: bool = False,
        idempotency_key: Optional[str] = None,
        safe: bool = False,
        anonymous: bool = False,
    ) -> Any:
        """Low-level call; returns decoded JSON (or text for non-JSON responses, None for 204).

        ``idempotent`` sends a generated Idempotency-Key (only for endpoints that honour it),
        ``idempotency_key`` sends the given one, ``safe`` marks a POST without side effects.
        After a 5xx or a connection error only GET/PUT/DELETE, ``safe`` calls and calls with a key
        are repeated; 429 is always retried. ``anonymous`` sends no API key (the ``/public`` endpoints).
        """
        q = _clean(query or {})
        url = f"{self.base_url}{path}" + (f"?{urllib.parse.urlencode(q)}" if q else "")
        headers = {
            "User-Agent": f"einvoiceengine-python/{__version__}",
            "Accept": "application/json",
        }
        if not anonymous:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if self.lang:
            headers["Accept-Language"] = self.lang
        data: Optional[bytes] = None
        if json_body is not None:
            data = json.dumps(json_body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif body is not None:
            data = body
            headers["Content-Type"] = content_type or _media_type(body)
        key = idempotency_key or (str(uuid.uuid4()) if idempotent else None)
        if key:
            headers["Idempotency-Key"] = key  # one key per call, reused by every retry
        repeatable = bool(key) or safe or method.upper() in _REPEATABLE_METHODS

        attempt = 0
        while True:
            try:
                status, resp_headers, raw = self._send(method, url, headers, data)
            except APIConnectionError:
                if not repeatable or attempt >= self.retries:
                    raise
                self._sleep(self._delay(attempt, None))
                attempt += 1
                continue
            again = status == 429 or (status in _RETRY_STATUS and repeatable) or (status == 409 and bool(key) and b"idempotency_in_progress" in raw)
            if again and attempt < self.retries:
                self._sleep(self._delay(attempt, resp_headers.get("retry-after")))
                attempt += 1
                continue
            return self._decode(status, resp_headers, raw)

    # ------------------------------------------------------------------ background jobs

    def wait_for_job(self, job_id: str, *, timeout: Optional[float] = None, interval: float = 1.0) -> Any:
        """Poll a background job until it finished and return its result.

        A failed job raises :class:`EInvoicingError` (``code`` from the job's error); after
        ``timeout`` seconds (default: ``job_timeout`` of the client) :class:`JobTimeoutError` is
        raised with ``job_id``, so the job can be polled later with :meth:`get_job`.
        """
        limit = self.job_timeout if timeout is None else timeout
        deadline = time.monotonic() + limit
        delay = interval
        while True:
            job = self.get_job(job_id)
            status = job.get("status")
            if status == "succeeded":
                return job.get("result")
            if status == "failed":
                result = job.get("result")
                err = result.get("error") if isinstance(result, dict) and isinstance(result.get("error"), dict) else {}
                raise EInvoicingError(
                    err.get("message") or f"Job {job_id} failed.",
                    status=422,
                    code=err.get("code") or cast(Optional[str], job.get("error")) or "job_failed",
                    details={"jobId": job_id, "details": err.get("details")},
                )
            left = deadline - time.monotonic()
            if left <= 0:
                raise JobTimeoutError(job_id, limit)
            self._sleep(min(delay, left))
            delay = min(delay * 2, 5.0)

    def _settle(self, result: Any, wait: bool, timeout: Optional[float]) -> Any:
        """A 202 answer is a job: wait for it unless the caller asked for the job itself."""
        if wait and isinstance(result, dict) and result.get("object") == "job" and isinstance(result.get("id"), str):
            return self.wait_for_job(result["id"], timeout=timeout)
        return result

    def _send(self, method: str, url: str, headers: Dict[str, str], data: Optional[bytes]) -> Tuple[int, Dict[str, str], bytes]:
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as e:
            hdrs = {k.lower(): v for k, v in (e.headers.items() if e.headers else [])}
            return e.code, hdrs, e.read() or b""
        except (urllib.error.URLError, socket.timeout, ConnectionError, TimeoutError) as e:
            raise APIConnectionError(f"Could not reach {url.split('?')[0]}: {getattr(e, 'reason', e)}") from e

    @staticmethod
    def _delay(attempt: int, retry_after: Optional[str]) -> float:
        try:
            seconds = float(retry_after) if retry_after is not None else 0.0
        except ValueError:
            seconds = 0.0
        if seconds > 0:
            return min(seconds, 60.0)
        return min(0.5 * (2**attempt), 8.0) + random.uniform(0, 0.25)

    @staticmethod
    def _sleep(seconds: float) -> None:
        time.sleep(seconds)

    @staticmethod
    def _decode(status: int, headers: Mapping[str, str], raw: bytes) -> Any:
        ctype = headers.get("content-type", "")
        payload: Any
        if status == 204 or not raw:
            payload = None
        elif "json" in ctype:
            try:
                payload = json.loads(raw.decode("utf-8"))
            except ValueError:
                payload = raw.decode("utf-8", "replace")
        else:
            payload = raw.decode("utf-8", "replace")
        if 200 <= status < 300:
            return payload
        err = payload.get("error") if isinstance(payload, dict) and isinstance(payload.get("error"), dict) else {}
        cls = error_for(status)
        raise cls(
            err.get("message") or f"HTTP {status}",
            status=status,
            code=err.get("code") or "http_error",
            details=err.get("details"),
            request_id=err.get("requestId") or headers.get("x-request-id"),
            docs=err.get("docs"),
        )

    # ------------------------------------------------------------------ operations

    def validate(
        self,
        document: Document,
        *,
        store: bool = False,
        rules: Optional[str] = None,
        receipt: Optional[bool] = None,
        revocation_check: Optional[bool] = None,
        async_: Optional[bool] = None,
        job_timeout: Optional[float] = None,
    ) -> Validation:
        """Validate with the official rules of the detected format (XML or ZUGFeRD / Factur-X PDF).

        Documents above the synchronous limit (2 MB) are processed as a background job; the
        client waits for it (``job_timeout`` seconds) and returns the validation. With
        ``async_=True`` the :class:`Job` (``object == "job"``) is returned instead; poll it with
        :meth:`get_job` or :meth:`wait_for_job`.

        ``rules`` pins the rule-set bundle (e.g. ``"2026-12"``). ``receipt=True`` adds a signed
        validation receipt (``result["receipt"]``, synchronous validations only).
        ``revocation_check=False`` skips the OCSP / CRL request for signed Facturae files.
        """
        data = _read(document)
        query = {"store": store, "rules": rules, "receipt": receipt, "revocationCheck": revocation_check, "async": async_}
        r = self.request("POST", "/v1/invoices/validate", body=data, query=query, idempotent=True)
        return cast(Validation, self._settle(r, async_ is not True, job_timeout))

    def parse(self, document: Document, *, store: bool = False, async_: Optional[bool] = None, job_timeout: Optional[float] = None) -> ParsedInvoice:
        """Parse into the canonical EN 16931 JSON model (``result["invoice"]``).

        With ``async_=True`` the :class:`Job` is returned instead of the result.
        """
        data = _read(document)
        r = self.request("POST", "/v1/invoices/parse", body=data, query={"store": store, "async": async_}, idempotent=True)
        return cast(ParsedInvoice, self._settle(r, async_ is not True, job_timeout))

    def convert(
        self,
        document: Document,
        target: str,
        *,
        allow_data_loss: bool = False,
        profile: Optional[str] = None,
        peppol: Optional[Mapping[str, Any]] = None,
        facturae: Optional[Mapping[str, Any]] = None,
        ksef: Optional[Mapping[str, Any]] = None,
        store: bool = False,
        async_: Optional[bool] = None,
        job_timeout: Optional[float] = None,
    ) -> Conversion:
        """Convert, e.g. ``target="cii"``, ``"ubl"``, ``"peppol-bis-billing"``, ``"zugferd-facturx"``.

        The converted document is validated and round-trip checked. Use :func:`document_bytes` to get
        the file (PDF targets come back base64-encoded).

        Target data EN 16931 does not carry is passed as a dict: ``peppol`` (``sellerEndpoint`` /
        ``buyerEndpoint``, each ``{"scheme", "value"}``) for ``peppol-bis-billing``, ``facturae`` for
        ``facturae`` and ``ksef`` for ``ksef``. With ``async_=True`` the :class:`Job` is returned.
        """
        data = _read(document)
        query = {"target": target, "allowDataLoss": allow_data_loss or None, "profile": profile, "store": store, "async": async_}
        extra = _put({}, peppol=peppol, facturae=facturae, ksef=ksef)
        if extra:  # objects cannot travel in the query: send the document as JSON
            body = {**_json_doc(data), **{k: dict(v) for k, v in extra.items()}}
            r = self.request("POST", "/v1/invoices/convert", json_body=body, query=query, idempotent=True)
        else:
            r = self.request("POST", "/v1/invoices/convert", body=data, query=query, idempotent=True)
        return cast(Conversion, self._settle(r, async_ is not True, job_timeout))

    def generate(self, invoice: Mapping[str, Any], target: str, *, profile: Optional[str] = None, rules: Optional[str] = None, store: bool = False) -> GeneratedInvoice:
        """Create XRechnung, EN 16931, Peppol BIS or a ZUGFeRD / Factur-X PDF from canonical JSON.

        The result is validated before it is returned; missing data raises
        :class:`InvalidRequestError` with the findings in ``details``. ``rules`` names a rule-set
        bundle (e.g. ``"2026-12"``); an unknown one is refused.
        """
        query = {"target": target, "profile": profile, "rules": rules, "store": store}
        return cast(GeneratedInvoice, self.request("POST", "/v1/invoices/generate", json_body={"invoice": dict(invoice)}, query=query, idempotent=True))

    def analyze(self, document: Document, rejection_message: Optional[str] = None) -> Analysis:
        """Explain a rejection: findings, rule ids from a pasted message, and repair proposals."""
        body: Dict[str, Any] = _json_doc(document)
        if rejection_message:
            body["message"] = rejection_message
        return cast(Analysis, self.request("POST", "/v1/invoices/fix/analyze", json_body=body, safe=True))

    def repair(
        self,
        document: Document,
        *,
        changes: Optional[Iterable[Union[Change, Mapping[str, Any]]]] = None,
        accept: Optional[Sequence[str]] = None,
        apply_safe: bool = False,
        confirm_amounts: bool = False,
        allow_data_loss: bool = False,
        store: bool = False,
    ) -> FixedInvoice:
        """Apply field changes or accepted proposals and return the same format, validated.

        Amounts, tax data and bank or party identifiers are only changed with
        ``confirm_amounts=True``, after a person confirmed the new values.
        """
        body: Dict[str, Any] = _json_doc(document)
        if changes is not None:
            body["changes"] = [dict(c) for c in changes]
        if accept:
            body["accept"] = list(accept)
        if apply_safe:
            body["applySafe"] = True
        if confirm_amounts:
            body["confirmAmounts"] = True
        if allow_data_loss:
            body["allowDataLoss"] = True
        return cast(FixedInvoice, self.request("POST", "/v1/invoices/fix", json_body=body, query={"store": store}, idempotent=True))

    #: Alias matching the endpoint name.
    fix = repair

    def compare(self, a: Document, b: Document, *, policy: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
        """Business-level comparison of two invoices (not billed).

        ``policy`` is the re-approval policy: ``{"mode": "exact-bytes"}`` (default: any change of
        the file needs a new approval) or ``{"mode": "risk", "minimumRisk": "HIGH"}``.
        """
        body: Dict[str, Any] = {"a": _json_doc(a), "b": _json_doc(b)}
        if policy is not None:
            body["policy"] = dict(policy)
        return cast(Dict[str, Any], self.request("POST", "/v1/invoices/compare", json_body=body, safe=True))

    def get_job(self, job_id: str) -> Job:
        """Status and result of a background job."""
        return cast(Job, self.request("GET", f"/v1/jobs/{_id(job_id)}"))

    def retry_job(self, job_id: str) -> Job:
        """Queue a failed background job again (scope ``keys:write``)."""
        return cast(Job, self.request("POST", f"/v1/jobs/{_id(job_id)}/retry"))

    def create_batch(self, documents: Sequence[Union[Document, Mapping[str, Any]]]) -> Job:
        """Validate up to 50 documents in one background job (Growth plan).

        Each item is a document or ``{"document": <document>, "filename": "a.xml"}``. Returns the
        :class:`Job`; ``wait_for_job(job["id"])`` returns the results.
        """
        docs: List[Dict[str, Any]] = []
        for d in documents:
            if isinstance(d, Mapping):
                docs.append(_put(dict(_json_doc(d["document"])), filename=d.get("filename")))
            else:
                docs.append(dict(_json_doc(d)))
        return cast(Job, self.request("POST", "/v1/batches", json_body={"operation": "validate", "documents": docs}, idempotent=True))

    def explain_rule(self, rule_id: str) -> Dict[str, Any]:
        """Explanation and suggested fix for a rule id, e.g. ``BR-DE-15``."""
        return cast(Dict[str, Any], self.request("GET", f"/v1/rules/{_id(rule_id)}"))

    def formats(self) -> Dict[str, Any]:
        """Supported formats, versions and limitations."""
        return cast(Dict[str, Any], self.request("GET", "/v1/formats"))

    def usage(self) -> Dict[str, Any]:
        """Documents used and remaining in the current period."""
        return cast(Dict[str, Any], self.request("GET", "/v1/usage"))

    def testdata(self, target: str, cases: Optional[List[str]] = None) -> Dict[str, Any]:
        """Synthetic test invoices with their expected validation result (not billed)."""
        body: Dict[str, Any] = {"target": target}
        if cases:
            body["cases"] = cases
        return cast(Dict[str, Any], self.request("POST", "/v1/testdata", json_body=body, safe=True))

    # ------------------------------------------------------------------ stored invoices, monitoring

    def list_invoices(self, *, limit: Optional[int] = None, cursor: Optional[str] = None, status: Optional[str] = None) -> Dict[str, Any]:
        """Stored invoices of the key's mode (``status``: valid, invalid, parsed or converted)."""
        return cast(Dict[str, Any], self.request("GET", "/v1/invoices", query={"limit": limit, "cursor": cursor, "status": status}))

    def get_invoice(self, invoice_id: str) -> Dict[str, Any]:
        """A stored invoice with its versions and canonical JSON."""
        return cast(Dict[str, Any], self.request("GET", f"/v1/invoices/{_id(invoice_id)}"))

    def monitoring(self, days: int = 30) -> Dict[str, Any]:
        """Validation quality report: failure rate by day, format, API key and rule (1-180 days)."""
        return cast(Dict[str, Any], self.request("GET", "/v1/monitoring", query={"days": days}))

    # ------------------------------------------------------------------ integrity and approvals

    def fingerprint(
        self,
        document: Document,
        *,
        expected_sha256: Optional[str] = None,
        expected_semantic_fingerprint: Optional[str] = None,
    ) -> Dict[str, Any]:
        """SHA-256 of the exact bytes and a semantic fingerprint of the business content (not billed).

        With expected values the result has ``integrity`` (``documentMatches``, ``semanticMatches``).
        """
        body = _put(dict(_json_doc(document)), expectedSha256=expected_sha256, expectedSemanticFingerprint=expected_semantic_fingerprint)
        return cast(Dict[str, Any], self.request("POST", "/v1/invoices/fingerprint", json_body=body, safe=True))

    def receipt(self, invoice_id: str) -> Dict[str, Any]:
        """Ed25519-signed receipt of the latest stored validation of an invoice."""
        return cast(Dict[str, Any], self.request("GET", f"/v1/invoices/{_id(invoice_id)}/receipt"))

    def evidence(self, invoice_id: str) -> Dict[str, Any]:
        """Signed evidence record (HMAC-SHA256) of the latest stored validation of an invoice."""
        return cast(Dict[str, Any], self.request("GET", f"/v1/invoices/{_id(invoice_id)}/evidence"))

    def release_check(
        self,
        document: Document,
        *,
        approval: Optional[str] = None,
        action: Optional[str] = None,
        destination: Optional[str] = None,
        consume: bool = False,
        store: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """Check that this exact document is valid and approved for release (billed like a validation).

        ``approval`` is the token signed by your approval provider (compact JWS). ``ready`` is true
        only when the document is valid and the decision is APPROVED. ``consume=True`` makes the
        approval single-use. The sender must enforce the result.
        """
        body = _put(dict(_json_doc(document)), approval=approval, action=action, destination=destination, consume=consume or None, store=store)
        return cast(Dict[str, Any], self.request("POST", "/v1/invoices/release-check", json_body=body, idempotent=True))

    def verify_approval(
        self,
        approval: Optional[str],
        document: Optional[Document] = None,
        *,
        document_sha256: Optional[str] = None,
        action: Optional[str] = None,
        destination: Optional[str] = None,
        consume: bool = False,
    ) -> Dict[str, Any]:
        """Verify that an approval applies to an exact document (not billed).

        Send the ``document`` (its hash is computed by the API) or, less safely,
        ``document_sha256``. The signed decision is in ``result["decision"]`` (APPROVED,
        DOCUMENT_MODIFIED, APPROVAL_EXPIRED, ...); ``result["allowed"]`` is true only for APPROVED.
        """
        if document is None and document_sha256 is None:
            raise ValueError("document or document_sha256 is required")
        body: Dict[str, Any] = dict(_json_doc(document)) if document is not None else {"documentSha256": document_sha256}
        _put(body, approval=approval, action=action, destination=destination, consume=consume or None)
        return cast(Dict[str, Any], self.request("POST", "/v1/approvals/verify", json_body=body, idempotent=True))

    def revoke_approval(self, provider_id: str, ref: str, *, reason: Optional[str] = None) -> Dict[str, Any]:
        """Revoke an approval; later checks answer APPROVAL_REVOKED (scope ``approvals:admin``)."""
        body = _put({"providerId": provider_id, "ref": ref}, reason=reason)
        return cast(Dict[str, Any], self.request("POST", "/v1/approvals/revoke", json_body=body))

    def signing_keys(self) -> Dict[str, Any]:
        """Public Ed25519 key (JWK) of validation receipts and approval decisions."""
        return cast(Dict[str, Any], self.request("GET", "/public/signing-keys", anonymous=True))

    def verify_record(self, record: Mapping[str, Any]) -> Dict[str, Any]:
        """Check a validation receipt, approval decision or evidence record, exactly as returned."""
        return cast(Dict[str, Any], self.request("POST", "/public/evidence/verify", json_body=dict(record), safe=True, anonymous=True))

    # ------------------------------------------------------------------ incoming invoices

    def check_inbound(
        self,
        document: Document,
        *,
        store: Optional[bool] = None,
        remember: Optional[bool] = None,
        tolerance: Optional[Mapping[str, Any]] = None,
        supplier_report: Union[None, bool, str, Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Check an incoming invoice: official validation plus duplicate and purchase-order checks.

        Billed as one validated document. Business checks are in ``result["checks"]`` and never
        change ``result["validation"]["status"]``. ``remember=False`` keeps no hashes for later
        duplicate checks; ``tolerance`` is ``{"percent": ..., "amount": ...}`` for order amounts;
        ``supplier_report`` is ``True``, a language code or ``{"lang": ..., "share": ...}``.
        """
        data = _read(document)
        query = {"store": store, "remember": remember}
        if tolerance is None and supplier_report is None:
            return cast(Dict[str, Any], self.request("POST", "/v1/invoices/inbound", body=data, query=query, idempotent=True))
        body: Dict[str, Any] = dict(_json_doc(data))
        if tolerance is not None:
            body["tolerance"] = dict(tolerance)
        if supplier_report is not None:
            body["supplierReport"] = dict(supplier_report) if isinstance(supplier_report, Mapping) else supplier_report
        return cast(Dict[str, Any], self.request("POST", "/v1/invoices/inbound", json_body=body, query=query, idempotent=True))

    def list_inbound_checks(self, *, limit: Optional[int] = None) -> Dict[str, Any]:
        """Recent inbound checks of the key's mode (scope ``invoices:read``)."""
        return cast(Dict[str, Any], self.request("GET", "/v1/inbound-checks", query={"limit": limit}))

    def get_inbound_check(self, check_id: str) -> Dict[str, Any]:
        """Summary of an inbound check; ``result`` is set only when the document was stored."""
        return cast(Dict[str, Any], self.request("GET", f"/v1/inbound-checks/{_id(check_id)}"))

    def delete_inbound_check(self, check_id: str) -> None:
        """Forget a check: its duplicate hashes, order amounts and shared reports."""
        self.request("DELETE", f"/v1/inbound-checks/{_id(check_id)}")

    def supplier_report(self, check_id: str, *, lang: Optional[str] = None, share: Optional[bool] = None) -> Dict[str, Any]:
        """What the supplier must change, in the supplier's language (needs a stored check result).

        ``share=True`` adds a link that works without a login.
        """
        body = _put({}, lang=lang, share=share)
        return cast(Dict[str, Any], self.request("POST", f"/v1/inbound-checks/{_id(check_id)}/supplier-report", json_body=body))

    # ------------------------------------------------------------------ purchase orders

    def list_purchase_orders(self, *, q: Optional[str] = None, status: Optional[str] = None, limit: Optional[int] = None) -> Dict[str, Any]:
        """Purchase orders (``status``: open or closed; ``q`` searches)."""
        return cast(Dict[str, Any], self.request("GET", "/v1/purchase-orders", query={"q": q, "status": status, "limit": limit}))

    def create_purchase_order(self, order: Mapping[str, Any], *, replace: bool = False) -> Dict[str, Any]:
        """Create a purchase order (``orderNumber``, ``currency``, amounts, ``lines``, ...).

        Inbound checks match it by the invoice's order reference. ``replace=True`` overwrites an
        order with the same number; otherwise a duplicate raises :class:`ConflictError`.
        """
        body = _put(dict(order), replace=replace or None)
        return cast(Dict[str, Any], self.request("POST", "/v1/purchase-orders", json_body=body, idempotent=True))

    def import_purchase_orders(self, csv: str) -> Dict[str, Any]:
        """Import purchase orders from CSV text (upsert by order number)."""
        return cast(Dict[str, Any], self.request("POST", "/v1/purchase-orders/import", json_body={"csv": csv}))

    def get_purchase_order(self, order_id: str) -> Dict[str, Any]:
        """A purchase order with the amounts invoiced so far."""
        return cast(Dict[str, Any], self.request("GET", f"/v1/purchase-orders/{_id(order_id)}"))

    def delete_purchase_order(self, order_id: str) -> None:
        """Delete a purchase order."""
        self.request("DELETE", f"/v1/purchase-orders/{_id(order_id)}")

    # ------------------------------------------------------------------ test sets

    def list_test_sets(self) -> Dict[str, Any]:
        """Stored test sets with their document count and last run."""
        return cast(Dict[str, Any], self.request("GET", "/v1/test-sets"))

    def create_test_set(self, name: str, description: Optional[str] = None) -> Dict[str, Any]:
        """Create a test set."""
        return cast(Dict[str, Any], self.request("POST", "/v1/test-sets", json_body=_put({"name": name}, description=description)))

    def get_test_set(self, test_set_id: str) -> Dict[str, Any]:
        """A test set with its documents."""
        return cast(Dict[str, Any], self.request("GET", f"/v1/test-sets/{_id(test_set_id)}"))

    def delete_test_set(self, test_set_id: str) -> None:
        """Delete a test set, its documents and runs (scope ``invoices:delete``)."""
        self.request("DELETE", f"/v1/test-sets/{_id(test_set_id)}")

    def add_test_set_documents(self, test_set_id: str, documents: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        """Upload up to 50 documents: ``{"filename": ..., "document": <document>, "expected": ...}``.

        ``expected`` is ``"valid"``, ``"unsupported"``, a list of rule ids expected to fail,
        ``{"status", "rules"}`` or ``None`` (no expectation).
        """
        docs: List[Dict[str, Any]] = []
        for d in documents:
            item: Dict[str, Any] = {k: v for k, v in d.items() if k not in ("document", "encoding")}
            item.update(_json_doc(d["document"]))
            docs.append(item)
        return cast(Dict[str, Any], self.request("POST", f"/v1/test-sets/{_id(test_set_id)}/documents", json_body={"documents": docs}))

    def generate_test_set_documents(self, test_set_id: str, target: str, cases: Optional[List[str]] = None) -> Dict[str, Any]:
        """Add synthetic invoices; their expectation is the official result at generation."""
        body = {"generate": _put({"target": target}, cases=cases)}
        return cast(Dict[str, Any], self.request("POST", f"/v1/test-sets/{_id(test_set_id)}/documents", json_body=body))

    def remove_test_set_document(self, test_set_id: str, document_id: str) -> None:
        """Remove a document from a test set (scope ``invoices:delete``)."""
        self.request("DELETE", f"/v1/test-sets/{_id(test_set_id)}/documents/{_id(document_id)}")

    def set_test_set_expectation(self, test_set_id: str, document_id: str, expected: Any) -> Dict[str, Any]:
        """Set the expected result of a test-set document (see :meth:`add_test_set_documents`)."""
        return cast(Dict[str, Any], self.request("PATCH", f"/v1/test-sets/{_id(test_set_id)}/documents/{_id(document_id)}", json_body={"expected": expected}))

    def accept_test_set_results(self, test_set_id: str, *, run_id: Optional[str] = None, document_ids: Optional[Sequence[str]] = None) -> Dict[str, Any]:
        """Take the expectations from a run's results (default: the latest run)."""
        body = _put({}, runId=run_id, documentIds=list(document_ids) if document_ids is not None else None)
        return cast(Dict[str, Any], self.request("POST", f"/v1/test-sets/{_id(test_set_id)}/expectations/accept", json_body=body))

    def run_test_set(self, test_set_id: str, *, rules: Optional[str] = None, compare_rules: Optional[str] = None) -> Dict[str, Any]:
        """Validate every document and compare with its expectation and with the previous run.

        Billed like validating the documents one by one (twice with ``compare_rules``).
        ``result["passed"]`` tells whether every expectation was met.
        """
        body = _put({}, rules=rules, compareRules=compare_rules)
        return cast(Dict[str, Any], self.request("POST", f"/v1/test-sets/{_id(test_set_id)}/runs", json_body=body, idempotent=True))

    def list_test_set_runs(self, test_set_id: str, *, limit: Optional[int] = None) -> Dict[str, Any]:
        """Runs of a test set without per-document results, newest first."""
        return cast(Dict[str, Any], self.request("GET", f"/v1/test-sets/{_id(test_set_id)}/runs", query={"limit": limit}))

    def get_test_set_run(self, test_set_id: str, run_id: str) -> Dict[str, Any]:
        """A run with its per-document results."""
        return cast(Dict[str, Any], self.request("GET", f"/v1/test-sets/{_id(test_set_id)}/runs/{_id(run_id)}"))

    def test_set_run_markdown(self, test_set_id: str, run_id: str) -> str:
        """Markdown summary of a run, for CI job pages and pull-request comments."""
        return cast(str, self.request("GET", f"/v1/test-sets/{_id(test_set_id)}/runs/{_id(run_id)}", query={"format": "markdown"}))
