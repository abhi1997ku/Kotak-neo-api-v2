import asyncio
from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

from fastapi import APIRouter, HTTPException

from backend.batch_orders import BatchRequest, get_batch_manager
from backend.kotak_client import KotakClientError
from backend.managed_broker import ManagedBroker
from backend.session_manager import get_session_manager

router = APIRouter(prefix="/orders/batch", tags=["batch-orders"])
batch_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="broker-batch")


def client_or_error():
    client = get_session_manager().get_client()
    if not client:
        raise HTTPException(status_code=401, detail="Kotak session is not active. Please login first.")
    return client


def submit(request, client):
    try:
        return get_batch_manager().submit(request, client)
    except (ValueError, KotakClientError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("")
async def submit_batch(request: BatchRequest):
    client = client_or_error()
    return await asyncio.get_running_loop().run_in_executor(batch_executor, submit, request, client)


@router.get("/{request_id}")
def get_batch(request_id: UUID):
    client = client_or_error()
    try:
        result = get_batch_manager().get(ManagedBroker(client).account, str(request_id), client)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail="No batch found for this request ID and account. Do not resend an uncertain submission automatically.")
    return result
