"""ACH operator surface: run a window, deliver reject notices, settle a window, read files.

Demo-driving routes (decision 7 in plan-ach-phase-4): the window and the settlement are run by an
operator or the demo, with `asOf` standing in for the clock, so a presenter's fast-forward is never
raced by a worker on real time. The same functions back the opt-in `ach_window_worker`.
"""

from __future__ import annotations

from datetime import timezone

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from api_models import (
    AchInboundReceiveRequest, AchInboundRetransmitRequest, AchInboundSettlementRunRequest,
    AchInboundSimulateRequest, AchNocRunRequest, AchRdfiReturnRequest, AchRejectNoticesRequest,
    AchReturnsRunRequest, AchSettlementRunRequest, AchWindowRunRequest,
)
from contexts.payment_rail.application import (
    ach_inbound_processing, ach_inbound_settlement, ach_inbound_simulation, ach_origination,
    ach_rdfi_returns, ach_rejects,
)
from contexts.payment_rail.application.ach_inbound_files import InboundFileError
from contexts.payment_rail.domain import ach_file_documents as files
from contexts.payment_settlement import ach_settlement
from routers._util import to_json_response

router = APIRouter(prefix="/PaymentRail/Ach", tags=["ach"])

_FILE_LIST_LIMIT = 50
_OPERATOR = "payments-operations"


def _service(request: Request):
    return request.app.state.payments_service


@router.post("/Window/Run")
def run_window(request: Request, body: AchWindowRunRequest) -> JSONResponse:
    try:
        as_of = body.asOf
        if as_of is not None and as_of.tzinfo is None:
            as_of = as_of.replace(tzinfo=timezone.utc)
        summary = ach_origination.run_window(
            _service(request), window=body.window, settlement_date=body.settlementDate,
            now=as_of, file_reject=body.fileReject)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return to_json_response(summary)


@router.post("/RejectNotices/Run")
def run_reject_notices(request: Request, body: AchRejectNoticesRequest) -> JSONResponse:
    try:
        summary = ach_rejects.deliver_reject_notices(_service(request), body.achFileId)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    return to_json_response(summary)


@router.post("/Settlement/Run")
def run_settlement(request: Request, body: AchSettlementRunRequest) -> JSONResponse:
    try:
        summary = ach_settlement.run_settlement(
            _service(request), window=body.window, settlement_date=body.settlementDate,
            direction=body.direction, outcome=body.outcome, short_by_cents=body.shortByCents)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return to_json_response(summary)


def _utc(value):
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


@router.post("/Returns/Run")
def run_returns(request: Request, body: AchReturnsRunRequest) -> JSONResponse:
    """The operator returns entries: builds the NACHA return file, stores it once, applies it."""
    try:
        summary = ach_inbound_processing.simulate_returns(
            _service(request), [i.model_dump() for i in body.items], as_of=_utc(body.asOf))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return to_json_response(summary)


@router.post("/Noc/Run")
def run_noc(request: Request, body: AchNocRunRequest) -> JSONResponse:
    """The operator notifies changes: builds the NOC file, stores it once, applies it."""
    try:
        summary = ach_inbound_processing.simulate_nocs(
            _service(request), [i.model_dump() for i in body.items], as_of=_utc(body.asOf))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return to_json_response(summary)


# --- inbound (Leafy as RDFI): the operator delivers files and settlement advice ---------------------

_ENTRY_FIELDS = {"originatorOdfiId": "originator_odfi_id", "companyName": "company_name",
                 "companyId": "company_id", "secCode": "sec_code",
                 "transactionCode": "transaction_code", "accountNumber": "account_number",
                 "amountCents": "amount_cents", "individualName": "individual_name",
                 "individualId": "individual_id", "description": "description",
                 "malformed": "malformed"}


@router.post("/Inbound/Simulate")
def simulate_inbound(request: Request, body: AchInboundSimulateRequest) -> JSONResponse:
    """The operator builds a payment file (a named scenario or the entries given) and delivers it."""
    entries = body.entries and [
        {snake: getattr(e, camel) for camel, snake in _ENTRY_FIELDS.items()} for e in body.entries]
    try:
        summary = ach_inbound_simulation.simulate(
            _service(request), window=body.window, settlement_date=body.settlementDate.isoformat(),
            scenario=body.scenario, entries=entries, originator_odfi_id=body.originatorOdfiId,
            as_of=_utc(body.asOf))
    except ValueError as exc:                       # includes InboundFileError and a missing operator
        raise HTTPException(status_code=422, detail=str(exc))
    return to_json_response(summary)


@router.post("/Inbound/Receive")
def receive_inbound(request: Request, body: AchInboundReceiveRequest) -> JSONResponse:
    """The operator uploads a raw NACHA file with its window and settlement date."""
    try:
        summary = ach_inbound_simulation.receive_raw(
            _service(request), body.text, window=body.window,
            settlement_date=body.settlementDate.isoformat(), as_of=_utc(body.asOf))
    except InboundFileError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return to_json_response(summary)


@router.post("/Inbound/Settlement/Run")
def run_inbound_settlement(request: Request, body: AchInboundSettlementRunRequest) -> JSONResponse:
    """The operator's settlement advice for an inbound window: posts the entries Leafy queued."""
    try:
        summary = ach_inbound_settlement.run_settlement(
            _service(request), window=body.window, settlement_date=body.settlementDate,
            direction=body.direction, outcome=body.outcome, short_by_cents=body.shortByCents,
            now=_utc(body.asOf))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return to_json_response(summary)


@router.post("/Inbound/Retransmit")
def retransmit_inbound(request: Request, body: AchInboundRetransmitRequest) -> JSONResponse:
    """The operator re-sends the complete file for an incomplete inbound file (A-R3)."""
    try:
        summary = ach_inbound_simulation.retransmit(
            _service(request), body.achFileId, as_of=_utc(body.asOf))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ach_inbound_simulation.RetransmitConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return to_json_response(summary)


@router.post("/Inbound/Entries/{payment_id}/Return")
def return_inbound_entry(request: Request, payment_id: str,
                         body: AchRdfiReturnRequest) -> JSONResponse:
    """The operator approves returning an entry Leafy received as RDFI: held before posting, or
    posted (the posting is reversed in the same transaction)."""
    try:
        summary = ach_rdfi_returns.send_return(
            _service(request), payment_id, body.code, actor=_OPERATOR, now=_utc(body.asOf),
            reason=body.reason)
    except ach_rdfi_returns.ReturnNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except ach_rdfi_returns.ReturnNotAllowed as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    except ach_rdfi_returns.PastDeadline as exc:
        raise HTTPException(status_code=409, detail={"message": str(exc), "deadline": exc.deadline})
    except ach_rdfi_returns.ReturnConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return to_json_response(summary)


@router.get("/Files")
def list_files(request: Request) -> JSONResponse:
    docs = _service(request).db[files.ACH_FILES].find({}, {"_id": 0})
    ordered = sorted(docs, key=lambda d: d.get("createdAt"), reverse=True)
    return to_json_response({"items": ordered[:_FILE_LIST_LIMIT]})


@router.get("/Files/{ach_file_id}")
def get_file(request: Request, ach_file_id: str) -> JSONResponse:
    db = _service(request).db
    doc = db[files.ACH_FILES].find_one({"achFileId": ach_file_id}, {"_id": 0})
    if doc is None:
        raise HTTPException(status_code=404, detail=f"ACH file {ach_file_id} not found")
    raw = db["canonicalJsonStorage"].find_one(
        {"achFileId": ach_file_id,
         "purpose": {"$in": [files.ACH_FILE_PURPOSE, files.ACH_RETURN_FILE_OUT_PURPOSE,
                             files.ACH_NOC_FILE_OUT_PURPOSE]}},
        {"_id": 0})
    return to_json_response({**doc, "rawText": (raw or {}).get("rawText"),
                             "parsed": (raw or {}).get("parsed")})
