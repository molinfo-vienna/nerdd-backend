import asyncio
from collections.abc import Coroutine
from contextlib import aclosing
from typing import Any

from fastapi import APIRouter, Query, WebSocketException, status
from fastapi.encoders import jsonable_encoder
from fastapi.websockets import WebSocket, WebSocketDisconnect, WebSocketState
from websockets.exceptions import ConnectionClosed

from ..data import RecordNotFoundError, Repository
from .jobs import augment_job

__all__ = ["get_job_ws", "get_results_ws", "websockets_router"]

websockets_router = APIRouter(prefix="/websocket")


async def _run_with_disconnect_watch(
    websocket: WebSocket,
    coro: Coroutine[Any, Any, None],
) -> None:
    # this function aims to run the given coroutine while also listening for a disconnect event
    # from the websocket

    # define the coroutine for watching the websocket for disconnect events
    async def _watch_disconnect() -> None:
        try:
            # When the client disconnects, we get a disconnect event via websocket.receive(). We
            # check if it was a "disconnect" event by checking the websocket state in the loop
            # condition.
            while websocket.client_state != WebSocketState.DISCONNECTED:
                await websocket.receive()
        except (WebSocketDisconnect, ConnectionClosed):
            return

    # run both coroutines in parallel
    send_task = asyncio.create_task(coro)
    disconnect_task = asyncio.create_task(_watch_disconnect())
    try:
        # wait for either task to complete
        done, pending = await asyncio.wait(
            {send_task, disconnect_task},
            return_when=asyncio.FIRST_COMPLETED,
        )

        # cancel any pending task(s)
        for task in pending:
            task.cancel()

        # wait for cleanup and re-raise exceptions
        # (CancelledError is expected after task.cancel())
        for task in (*pending, *done):
            try:
                await task
            except asyncio.CancelledError:
                pass
    except BaseException:
        for task in (send_task, disconnect_task):
            if not task.done():
                task.cancel()

        # suppress exceptions, because we want to raise the original exception
        await asyncio.gather(send_task, disconnect_task, return_exceptions=True)

        raise


# Note: we need the slash-less and slash version of the routes, because fastapi does not redirect
# from the slash-less version to the slash version (as in normal routes).
@websockets_router.websocket("/jobs/{job_id}")
@websockets_router.websocket("/jobs/{job_id}/")
async def get_job_ws(websocket: WebSocket, job_id: str) -> None:
    app = websocket.app
    repository: Repository = app.state.repository

    try:
        await websocket.accept()

        async def _send_job_changes() -> None:
            async with aclosing(repository.get_job_with_result_changes(job_id)) as job_changes:
                async for _, internal_job in job_changes:
                    if internal_job is None:
                        break

                    job = augment_job(websocket, internal_job)
                    await websocket.send_json(jsonable_encoder(job))

        await _run_with_disconnect_watch(websocket, _send_job_changes())

        if (
            websocket.client_state != WebSocketState.DISCONNECTED
            and websocket.application_state != WebSocketState.DISCONNECTED
        ):
            await websocket.close(code=status.WS_1000_NORMAL_CLOSURE)
    except RecordNotFoundError as e:
        raise WebSocketException(
            code=status.WS_1008_POLICY_VIOLATION, reason="Job not found"
        ) from e
    except (WebSocketDisconnect, ConnectionClosed):
        # client disconnected, no action needed
        pass


# Note: we need the slash-less and slash version of the routes, because fastapi does not redirect
# from the slash-less version to the slash version (as in normal routes).
@websockets_router.websocket("/jobs/{job_id}/results")
@websockets_router.websocket("/jobs/{job_id}/results/")
async def get_results_ws(websocket: WebSocket, job_id: str, page: int = Query()) -> None:
    app = websocket.app
    repository: Repository = app.state.repository

    try:
        await websocket.accept()

        try:
            job = await repository.get_job_by_id(job_id)
        except RecordNotFoundError as e:
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION, reason="Job not found"
            ) from e

        page_size = job.page_size

        # num_entries might not be available, yet
        # we assume it to be positive infinity in that case
        if job.num_entries_total is None:
            num_entries = float("inf")
        else:
            num_entries = job.num_entries_total

        page_zero_based = page - 1

        # check if page is clearly out of range
        if page_zero_based < 0 or page_zero_based * page_size >= num_entries:
            raise WebSocketException(
                code=status.WS_1008_POLICY_VIOLATION, reason="Page out of range"
            )

        first_mol_id = page_zero_based * page_size
        last_mol_id = int(min(first_mol_id + page_size, num_entries) - 1)

        async def _send_result_changes() -> None:
            async with aclosing(
                repository.get_result_changes(job_id, first_mol_id, last_mol_id)
            ) as result_changes:
                async for _, new in result_changes:
                    if new is not None:
                        await websocket.send_json(jsonable_encoder(new))

        await _run_with_disconnect_watch(websocket, _send_result_changes())

        if (
            websocket.client_state != WebSocketState.DISCONNECTED
            and websocket.application_state != WebSocketState.DISCONNECTED
        ):
            await websocket.close(code=status.WS_1000_NORMAL_CLOSURE)
    except (WebSocketDisconnect, ConnectionClosed):
        # client disconnected, no action needed
        pass
