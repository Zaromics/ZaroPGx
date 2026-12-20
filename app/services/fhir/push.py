"""Send a job's FHIR bundle to a FHIR server as one transaction.

The report generator writes each job's bundle to its report directory as a
``collection``: a standalone document. A FHIR server's base endpoint takes
``transaction`` bundles, so :func:`to_transaction` turns the collection into one,
and :func:`push_bundle` posts it to ``FHIR_SERVER_URL`` (the bundled HAPI server
by default).

Pushing a job twice must not leave two copies of its report, so every entry is
conditional on the resource's business identifier:

- the Patient is a conditional create (``ifNoneExist``): an existing Patient with
  the same ZaroPGx patient id is reused as it is, so later reports of one person
  land on one Patient and a push does not overwrite what the server holds;
- the DiagnosticReport and its observations, recommendations and study are
  conditional updates (``PUT Observation?identifier=...``): created the first
  time, replaced in place after. The export gives each of them an identifier
  derived from what it is (app.services.fhir_export_service), so a regenerated
  bundle matches the same resources. A bundle written before those identifiers
  existed gets one from its entry's ``fullUrl``, which is fixed in that file.

A re-push must not leave behind what the job's bundle no longer holds either: a
regenerated report with fewer recommendations would otherwise keep the old ones
on the server (a Task still "requested"), and a bundle written before the
identifiers, followed by a regenerated one, would leave two sets. So every
resource pushed for a job, the Patient aside, carries the tag
``urn:zaropgx:job-id|<job>``; before posting, the push lists the job's tagged
resources on the server, and the same transaction deletes those whose
identifier the new bundle does not have. One transaction: the server applies
all of it or none.

A push happens when someone asks for it (POST /fhir/push/workflow/{job_id}), or,
with ``FHIR_AUTO_PUSH=true`` (off unless set), when a job completes
(:func:`auto_push_enabled`; upload_router calls it). A server that is down or refuses the bundle is an
error for that request only; the job and its files are untouched. One that was
sent the transaction and gave no answer may have stored it all the same; because
every entry is conditional, pushing the job again once the server has finished
updates what it stored instead of adding a copy.
"""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote, unquote, urlsplit, urlunsplit

import httpx

from app.api.utils.path_jail import resolve_under
from app.services.fhir import terminology
from app.utils.env import env_flag

# HAPI takes a few seconds for a 500-entry transaction the first time (every
# conditional update searches first); a slow server is not a down one.
PUSH_TIMEOUT = httpx.Timeout(300.0, connect=10.0)

FHIR_JSON = "application/fhir+json"

# What the export writes for a job besides the Patient, which jobs share.
JOB_RESOURCE_TYPES = ("DiagnosticReport", "Observation", "Task", "Procedure")

# The bundled HAPI server caps a search page at 50 (compose.yml max_page_size).
SEARCH_PAGE_SIZE = 50


class FHIRPushError(Exception):
    """The push failed.

    ``reachable`` is False when nothing was pushed because the server could not
    be reached (down, wrong URL) or did not answer before the transaction was
    sent; True when it answered with an error, or was sent the transaction and
    gave no answer. In that last case ``outcome_unknown`` is True: the server
    may have stored the bundle, or may still be storing it.
    """

    def __init__(self, message: str, reachable: bool, outcome_unknown: bool = False):
        super().__init__(message)
        self.reachable = reachable
        self.outcome_unknown = outcome_unknown


def fhir_server_url() -> str:
    """FHIR_SERVER_URL (by default the bundled HAPI server, as compose.yml names
    it), without a trailing slash. It may hold credentials (user:password@):
    show it only through :func:`split_server_url`."""
    return (
        os.getenv("FHIR_SERVER_URL", "http://fhir-server:8080/fhir").strip().rstrip("/")
    )


def split_server_url(url: str) -> Tuple[str, Optional[Tuple[str, str]]]:
    """The URL without its user:password@ part, and those credentials.

    Everything shown or logged -- /fhir/status, the push's answer, its errors --
    uses the first; requests send the second as HTTP Basic auth.
    """
    parts = urlsplit(url)
    if parts.username is None and parts.password is None:
        return url, None
    host = parts.hostname or ""
    if ":" in host:  # an IPv6 literal
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    plain = urlunsplit((parts.scheme, netloc, parts.path, parts.query, parts.fragment))
    return plain, (unquote(parts.username or ""), unquote(parts.password or ""))


class _Bearer(httpx.Auth):
    """``Authorization: Bearer <token>`` on every request to the server."""

    def __init__(self, token: str) -> None:
        self._token = token

    def auth_flow(self, request):
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request

    def __repr__(self) -> str:  # never the token, in a log or a traceback
        return "_Bearer(<token>)"


def server_auth(url_auth: Optional[Tuple[str, str]]):
    """How requests to the FHIR server authenticate: HTTP Basic from the URL's
    user:password@, or the bearer token in FHIR_SERVER_TOKEN (an outside EHR's
    or PHR's FHIR API), or nothing (the bundled HAPI server). Both at once is a
    configuration error, refused rather than guessed between."""
    token = os.getenv("FHIR_SERVER_TOKEN", "").strip()
    if token and url_auth:
        raise FHIRPushError(
            "FHIR_SERVER_URL carries a user:password@ and FHIR_SERVER_TOKEN is set; "
            "set one of them.",
            reachable=False,
        )
    if token:
        return _Bearer(token)
    return url_auth


_USERINFO = re.compile(r"(//)[^/@\s]+@")


def _scrub(text: str) -> str:
    """Any user:password@ in a URL inside the text, removed."""
    return _USERINFO.sub(r"\1", text)


def auto_push_enabled() -> bool:
    """FHIR_AUTO_PUSH: send each job's bundle to the FHIR server when the job
    completes. **Off unless set** to true (1/true/yes/on): a push sends a report to
    another system, which an operator turns on, not a default. It also needs
    FHIR_EXPORT_ENABLED (which writes the bundle) and HAPI_FHIR_ENABLED (this
    install has a server to send it to); ``auto_push_blocked_by`` names whichever
    is off."""
    return env_flag("FHIR_AUTO_PUSH", False)


def auto_push_blocked_by() -> Optional[str]:
    """Which setting stops an automatic push FHIR_AUTO_PUSH asked for ("X is off"),
    or None. Phrased, not the bare name: tests/test_fhir_export_flag.py holds the
    quoted export flag name to its one env lookup.

    Read with the same defaults the rest of the app gives them: both on unless
    set otherwise."""
    from app.services.fhir_export_service import fhir_export_enabled

    if not fhir_export_enabled():
        return "FHIR_EXPORT_ENABLED is off"
    if not env_flag("HAPI_FHIR_ENABLED", True):
        return "HAPI_FHIR_ENABLED is off"
    return None


def push_job(
    report_dir: Path, job_id: str, patient_id: Optional[str]
) -> Dict[str, Any]:
    """Push the bundle a completed job's report wrote, as POST
    /fhir/push/workflow/{job_id} does; FHIRPushError if there is none or the
    server does not take it."""
    path = job_bundle_path(report_dir, job_id, patient_id)
    if path is None:
        raise FHIRPushError(
            f"Job {job_id} has no FHIR bundle: its report did not write one.",
            reachable=False,
        )
    with open(path, "r", encoding="utf-8") as fh:
        bundle = json.load(fh)
    return push_bundle(bundle, job_id)


def job_bundle_path(
    report_dir: Path, job_id: str, patient_id: Optional[str]
) -> Optional[Path]:
    """The JSON bundle the report generator wrote for the job, if there is one.

    It is ``<patient>/<job>/<job>_pgx_fhir_report.json`` (save_fhir_export); a job
    with no patient keeps its reports in ``<job>/``.
    """
    candidates = []
    if patient_id:
        candidates.append((str(patient_id), job_id, f"{job_id}_pgx_fhir_report.json"))
    candidates.append((job_id, f"{job_id}_pgx_fhir_report.json"))
    candidates.append((job_id, "pgx_fhir_report.json"))
    for parts in candidates:
        try:
            path = resolve_under(report_dir, *parts)
        except PermissionError:
            continue
        if path.is_file():
            return path
    return None


def _identifier_token(identifier: Dict[str, Any]) -> str:
    system = quote(identifier.get("system", ""), safe=":/")
    value = quote(identifier["value"], safe=":/")
    return f"{system}|{value}"


def _identifier_key(identifier: Dict[str, Any]) -> Tuple[str, str]:
    return (identifier.get("system", ""), identifier.get("value", ""))


def to_transaction(
    bundle: Dict[str, Any], job_id: Optional[str] = None
) -> Dict[str, Any]:
    """A transaction bundle that creates or updates the collection's resources,
    every one but the Patient tagged with the job when one is given."""
    if bundle.get("resourceType") != "Bundle":
        raise ValueError("not a FHIR Bundle")
    entries: List[Dict[str, Any]] = []
    for entry in bundle.get("entry", []):
        resource = copy.deepcopy(entry["resource"])
        resource_type = resource["resourceType"]
        full_url = entry.get("fullUrl") or f"urn:uuid:{resource.get('id')}"
        # The server assigns ids; references between entries go by fullUrl.
        resource.pop("id", None)
        identifiers = resource.get("identifier") or []
        if not identifiers:
            identifiers = [{"system": terminology.URI_IDENTIFIER, "value": full_url}]
            resource["identifier"] = identifiers
        token = _identifier_token(identifiers[0])
        if job_id and resource_type != "Patient":
            meta = resource.setdefault("meta", {})
            tags = [
                tag
                for tag in meta.get("tag", [])
                if tag.get("system") != terminology.ZAROPGX_JOB_TAG
            ]
            tags.append({"system": terminology.ZAROPGX_JOB_TAG, "code": str(job_id)})
            meta["tag"] = tags
        if resource_type == "Patient":
            request = {
                "method": "POST",
                "url": "Patient",
                "ifNoneExist": f"identifier={token}",
            }
        else:
            request = {"method": "PUT", "url": f"{resource_type}?identifier={token}"}
        entries.append({"fullUrl": full_url, "resource": resource, "request": request})
    transaction: Dict[str, Any] = {"resourceType": "Bundle", "type": "transaction"}
    if bundle.get("timestamp"):
        transaction["timestamp"] = bundle["timestamp"]
    transaction["entry"] = entries
    return transaction


def _outcome_text(response: httpx.Response) -> str:
    """The server's own words: an OperationOutcome's diagnostics, or the body."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:500]
    if isinstance(body, dict) and body.get("resourceType") == "OperationOutcome":
        texts = [
            issue.get("diagnostics") or issue.get("details", {}).get("text", "")
            for issue in body.get("issue", [])
        ]
        return "; ".join(t for t in texts if t)[:1000]
    return json.dumps(body)[:500]


def job_resources_on_server(
    http: httpx.Client, base: str, auth, job_id: str
) -> List[Tuple[str, str, List[Tuple[str, str]]]]:
    """(type, server id, identifiers) of every resource the server holds tagged
    with the job."""
    found = []
    for resource_type in JOB_RESOURCE_TYPES:
        url: Optional[str] = f"{base}/{resource_type}"
        params: Optional[Dict[str, str]] = {
            "_tag": f"{terminology.ZAROPGX_JOB_TAG}|{job_id}",
            "_elements": "identifier",
            "_count": str(SEARCH_PAGE_SIZE),
        }
        pages = 0
        while url:
            pages += 1
            if pages > 1000:
                raise FHIRPushError(
                    f"The FHIR server at {base} kept paging the job's "
                    f"{resource_type} resources; the push did not happen.",
                    reachable=True,
                )
            response = _send(
                http,
                "GET",
                url,
                base,
                auth,
                params=params,
                # HAPI reuses a search's results for a while (compose.yml:
                # reuse_cached_search_results_millis); a push needs today's.
                headers={"Accept": FHIR_JSON, "Cache-Control": "no-cache"},
            )
            if response.status_code >= 400:
                raise FHIRPushError(
                    f"The FHIR server at {base} would not list the job's "
                    f"{resource_type} resources (HTTP {response.status_code}): "
                    f"{_scrub(_outcome_text(response))}; the push did not happen.",
                    reachable=True,
                )
            try:
                page = response.json()
            except ValueError as exc:
                raise FHIRPushError(
                    f"The FHIR server at {base} listed the job's {resource_type} "
                    "resources in something that is not FHIR JSON.",
                    reachable=True,
                ) from exc
            for entry in page.get("entry", []):
                resource = entry.get("resource") or {}
                if resource.get("resourceType") == resource_type and resource.get("id"):
                    found.append(
                        (
                            resource_type,
                            resource["id"],
                            [
                                _identifier_key(i)
                                for i in resource.get("identifier", [])
                            ],
                        )
                    )
            url = next(
                (
                    link.get("url")
                    for link in page.get("link", [])
                    if link.get("relation") == "next"
                ),
                None,
            )
            params = None
    return found


def add_deletions(
    transaction: Dict[str, Any],
    on_server: List[Tuple[str, str, List[Tuple[str, str]]]],
) -> None:
    """Append a DELETE for each of the job's resources on the server that the
    transaction does not carry (by identifier, within its type)."""
    kept: Dict[str, set] = {}
    for entry in transaction["entry"]:
        resource = entry["resource"]
        kept.setdefault(resource["resourceType"], set()).update(
            _identifier_key(i) for i in resource.get("identifier", [])
        )
    for resource_type, server_id, identifiers in on_server:
        if not kept.get(resource_type, set()) & set(identifiers):
            transaction["entry"].append(
                {"request": {"method": "DELETE", "url": f"{resource_type}/{server_id}"}}
            )


def check_response(
    transaction: Dict[str, Any], body: Any, base: str, status_code: int
) -> None:
    """Raise FHIRPushError unless the server answered what a transaction gets:
    a transaction-response Bundle with one 2xx entry per entry sent."""
    sent = len(transaction["entry"])
    where = f"The FHIR server at {base} answered HTTP {status_code}"
    if not isinstance(body, dict) or body.get("resourceType") != "Bundle":
        what = body.get("resourceType") if isinstance(body, dict) else type(body)
        raise FHIRPushError(
            f"{where} with {what}, not a transaction-response Bundle; "
            "the push did not happen.",
            reachable=True,
        )
    if body.get("type") != "transaction-response":
        raise FHIRPushError(
            f"{where} with a {body.get('type')!r} Bundle, not a "
            "transaction-response; the push did not happen.",
            reachable=True,
        )
    entries = body.get("entry") or []
    if len(entries) != sent:
        raise FHIRPushError(
            f"{where} with {len(entries)} entries for the {sent} sent.",
            reachable=True,
        )
    failed = [
        (n, str((entry.get("response") or {}).get("status", "")))
        for n, entry in enumerate(entries)
        if not str((entry.get("response") or {}).get("status", "")).startswith("2")
    ]
    if failed:
        n, status = failed[0]
        raise FHIRPushError(
            f"{where} but {len(failed)} of the {sent} entries were not stored "
            f"(entry {n}: {status or 'no status'}).",
            reachable=True,
        )


def summarize_response(
    transaction: Dict[str, Any], response_bundle: Dict[str, Any]
) -> Dict[str, Any]:
    """Per resource type: how many entries the server created, how many it
    found already there (updated, or reused for the Patient), and how many of
    the job's resources it deleted. The response's entries are in the
    transaction's order."""
    resources: Dict[str, Dict[str, int]] = {}
    report_location = None
    patient_location = None
    for sent, got in zip(transaction["entry"], response_bundle.get("entry", [])):
        request = sent["request"]
        if request["method"] == "DELETE":
            resource_type = request["url"].split("/", 1)[0]
            outcome = "deleted"
        else:
            resource_type = sent["resource"]["resourceType"]
            status = str((got.get("response") or {}).get("status", ""))
            outcome = "created" if status.startswith("201") else "existing"
        counts = resources.setdefault(
            resource_type, {"created": 0, "existing": 0, "deleted": 0}
        )
        counts[outcome] += 1
        if request["method"] == "DELETE":
            continue
        response = got.get("response", {})
        location = response.get("location")
        if resource_type == "DiagnosticReport":
            report_location = location
        elif resource_type == "Patient":
            patient_location = location
    return {
        "resources": resources,
        "diagnostic_report": report_location,
        "patient": patient_location,
    }


def push_bundle(
    bundle: Dict[str, Any],
    job_id: Optional[str] = None,
    server_url: Optional[str] = None,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """POST the bundle to the FHIR server as a transaction; raise FHIRPushError
    if the server cannot be reached, rejects it, or answers anything but a
    transaction-response for every entry.

    With a job_id, the resources are tagged with the job and the transaction
    also deletes the job's resources on the server that the bundle no longer
    has (see the module docstring)."""
    base, url_auth = split_server_url((server_url or fhir_server_url()).rstrip("/"))
    if not base:
        raise FHIRPushError("FHIR_SERVER_URL is empty.", reachable=False)
    auth = server_auth(url_auth)
    transaction = to_transaction(bundle, job_id)
    own_client = client is None
    http = client or httpx.Client(timeout=PUSH_TIMEOUT)
    try:
        if job_id:
            add_deletions(
                transaction, job_resources_on_server(http, base, auth, str(job_id))
            )
        response = _send(
            http,
            "POST",
            base,
            base,
            auth,
            transaction=True,
            content=json.dumps(transaction),
            headers={"Content-Type": FHIR_JSON, "Accept": FHIR_JSON},
        )
    finally:
        if own_client:
            http.close()
    if response.status_code >= 400:
        raise FHIRPushError(
            f"The FHIR server at {base} refused the bundle "
            f"(HTTP {response.status_code}): {_scrub(_outcome_text(response))}",
            reachable=True,
        )
    try:
        response_bundle = response.json()
    except ValueError as exc:
        raise FHIRPushError(
            f"The FHIR server at {base} answered HTTP {response.status_code} "
            "with something that is not FHIR JSON.",
            reachable=True,
        ) from exc
    check_response(transaction, response_bundle, base, response.status_code)
    summary = summarize_response(transaction, response_bundle)
    summary["server_url"] = base
    summary["entries"] = len(transaction["entry"])
    return summary


# Failures before a request leaves for the server: no connection to it was made.
_NOT_SENT = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
)


def _send(
    http: httpx.Client,
    method: str,
    url: str,
    base: str,
    auth,
    transaction: bool = False,
    **kwargs,
):
    """One request to the server; a transport failure becomes FHIRPushError
    naming the server without its credentials.

    ``transaction`` marks the POST that writes. Once it has left, a missing
    answer does not mean nothing was stored: HAPI commits a transaction it has
    received whether or not the answer reaches us (tests/test_fhir_push_hapi.py),
    and a big one can take longer than the read timeout."""
    if auth:
        kwargs["auth"] = auth
    try:
        return http.request(method, url, **kwargs)
    except _NOT_SENT as exc:
        raise FHIRPushError(
            f"The FHIR server at {base} could not be reached ({_scrub(repr(exc))}). "
            "Check that it is running and that FHIR_SERVER_URL points at it.",
            reachable=False,
        ) from exc
    except httpx.HTTPError as exc:
        if transaction:
            raise FHIRPushError(
                f"The FHIR server at {base} was sent the bundle but gave no answer "
                f"({_scrub(repr(exc))}). It may have stored it, or may still be "
                "storing it. Pushing the job again once the server has finished is "
                "safe: a push updates the job's resources in place instead of "
                "adding copies.",
                reachable=True,
                outcome_unknown=True,
            ) from exc
        if isinstance(exc, httpx.TimeoutException):
            raise FHIRPushError(
                f"The FHIR server at {base} did not answer in time "
                f"({_scrub(repr(exc))}); nothing was pushed.",
                reachable=False,
            ) from exc
        raise FHIRPushError(
            f"The FHIR server at {base} could not be reached ({_scrub(repr(exc))}). "
            "Check that it is running and that FHIR_SERVER_URL points at it.",
            reachable=False,
        ) from exc
