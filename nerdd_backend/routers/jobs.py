import math
from typing import Annotated, Optional
from uuid import uuid4

from fastapi import APIRouter, Body, Header, HTTPException, Request, WebSocket
from fastapi.responses import StreamingResponse
from nerdd_link import Storage

from ..config import AppConfig
from ..data import RecordNotFoundError, Repository
from ..models import (
    BaseSuccessResponse,
    JobCreate,
    JobInternal,
    JobPublic,
    JobUpdate,
    JobWithResults,
    OutputFile,
    QueueStats,
)
from ..util import AsyncStorageWrapper
from .queue import get_queue_stats
from .users import check_quota, get_user

__all__ = ["jobs_router"]

jobs_router = APIRouter(prefix="/jobs")


def augment_job(request: Request | WebSocket, job: JobWithResults) -> JobPublic:
    # The number of processed pages is only valid if the computation has not finished yet. We adapt
    # this number in the if statement below.
    num_pages_processed = job.num_entries_processed // job.page_size
    if job.num_entries_total is not None:
        num_pages_total = math.ceil(job.num_entries_total / job.page_size)

        if job.num_entries_total == job.num_entries_processed:
            num_pages_processed = num_pages_total
    else:
        num_pages_total = None

    def _get_output_file_url(output_format: str) -> str:
        url = request.url_for("get_output_file", job_id=job.id, format=output_format)

        # When using a reverse proxy, websocket requests might have the scheme "ws" (instead of
        # "wss"), but the request headers contain X-FORWARDED-PROTO="wss" indicating a secure
        # connection. For http/https routes, fastapi resolves the scheme correctly, but for
        # websocket objects, `request.url_for` returns the wrong protocol ("http"). For that
        # reason, we replace the scheme manually.
        if request.url.scheme == "ws" and request.headers.get("x-forwarded-proto") == "wss":
            url = url.replace(scheme="https")
        return str(url)

    # get output files
    output_files = [
        OutputFile(
            format=output_format,
            url=_get_output_file_url(output_format),
        )
        for output_format in job.output_formats
    ]

    return JobPublic(
        **job.model_dump(),
        job_url=str(request.url_for("get_job", job_id=job.id)),
        results_url=str(request.url_for("get_results", job_id=job.id)),
        num_pages_processed=num_pages_processed,
        num_pages_total=num_pages_total,
        output_files=output_files,
    )


@jobs_router.post("")
async def create_job(
    request: Request,
    job: Annotated[JobCreate, Body()],
    referer: Annotated[Optional[str], Header(include_in_schema=False)] = None,
) -> JobPublic:
    app = request.app
    repository: Repository = app.state.repository
    config: AppConfig = app.state.config

    # create a job id
    job_id = uuid4()

    # get user from request and check quota
    user = await get_user(request)
    await check_quota(user, request)

    # check if module exists
    try:
        module = await repository.get_module_by_id(job.job_type)
    except RecordNotFoundError as e:
        all_modules = await repository.get_all_modules()
        valid_options = [module.id for module in all_modules]
        raise HTTPException(
            status_code=404,
            detail=(
                f"Module {job.job_type} not found. Valid options are: {', '.join(valid_options)}"
            ),
        ) from e

    # check module parameters
    try:
        module.validate_job_parameters(job.params)
    except ValueError as e:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid parameters for module {job.job_type}: {e!s}",
        ) from e

    # add default values for optional parameters
    for job_parameter in module.job_parameters:
        if job_parameter.name not in job.params and job_parameter.default is not None:
            job.params[job_parameter.name] = job_parameter.default

    # get page size (depending on module task)
    task = module.task
    if task == "atom_property_prediction":
        page_size = config.page_size_atom_property_prediction
    elif task == "derivative_property_prediction":
        page_size = config.page_size_derivative_property_prediction
    else:
        # task == "molecular_property_prediction" or unknown task
        page_size = config.page_size_molecular_property_prediction

    # check if source exists
    try:
        await repository.get_source_by_id(job.source_id)
    except RecordNotFoundError as e:
        raise HTTPException(status_code=404, detail="Source not found") from e

    job_new = JobInternal(
        id=str(job_id),
        user_id=user.id,
        referer=referer,
        job_type=job.job_type,
        source_id=job.source_id,
        params=job.params,
        page_size=page_size,
        max_num_molecules=module.max_num_molecules(
            config.max_job_duration_minutes,
            config.max_num_molecules_per_job,
        ),
        checkpoint_size=module.checkpoint_size(
            config.max_job_duration_minutes,
            config.max_checkpoint_duration_minutes,
            config.max_num_molecules_per_job,
        ),
        status="dispatching",
    )

    # Create the job in the database. Sending the actual job creation message to the message broker
    # is expensive. For that reason, we use the "outbox" mechanism: The job is created in the
    # database (fast) and JobOutboxLifespan will push the message to the broker in the background.
    job_with_results = await repository.create_job(job_new)

    # return the response
    return augment_job(request, job_with_results)


@jobs_router.delete("/{job_id}")
async def delete_job(request: Request, job_id: str) -> BaseSuccessResponse:
    app = request.app
    repository: Repository = app.state.repository

    try:
        # Initiate job deletion by setting the status to "deleting". Since sending messages to the
        # message broker is expensive, we use the "outbox" mechanism: JobOutboxLifespan will push
        # the message to the broker and delete the record from the database in the background.
        await repository.update_job(JobUpdate(id=job_id, status="deleting"))
    except RecordNotFoundError as e:
        raise HTTPException(status_code=404, detail="Job not found") from e

    return BaseSuccessResponse(message="Job deleted successfully")


@jobs_router.get("/{job_id}/output.{format}")
async def get_output_file(request: Request, job_id: str, format: str) -> StreamingResponse:
    app = request.app
    repository = app.state.repository
    config: AppConfig = app.state.config
    storage: Storage = app.state.storage

    try:
        job = await repository.get_job_by_id(job_id)
    except RecordNotFoundError as e:
        raise HTTPException(status_code=404, detail="Job not found") from e

    if format not in config.output_formats:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Format {format} not supported. "
                f"Valid options are: {', '.join(config.output_formats)}"
            ),
        )

    if format not in job.output_formats:
        raise HTTPException(
            status_code=202,
            detail=(
                "Output format not available yet. Please wait until the computation is finished."
            ),
        )

    async_storage = AsyncStorageWrapper(storage)
    if not await async_storage.output_file_exists(job_id, format):
        raise HTTPException(status_code=404, detail="Output file not found")

    return StreamingResponse(
        async_storage.iter_output_file_chunks(job_id, format, "rb"),
        media_type="application/octet-stream",
        headers={
            "Content-Disposition": f"attachment; filename={job.job_type}-{job_id}.{format}",
            "Content-Type": "application/octet-stream",
        },
    )


@jobs_router.get("/{job_id}")
async def get_job(request: Request, job_id: str) -> JobPublic:
    app = request.app
    repository = app.state.repository

    try:
        job = await repository.get_job_with_results(job_id)
    except RecordNotFoundError as e:
        raise HTTPException(status_code=404, detail="Job not found") from e

    return augment_job(request, job)


@jobs_router.get("/{job_id}/queue")
async def get_job_queue(request: Request, job_id: str) -> QueueStats:
    app = request.app
    repository: Repository = app.state.repository

    try:
        job = await repository.get_job_by_id(job_id)
    except RecordNotFoundError as e:
        raise HTTPException(status_code=404, detail="Job not found") from e

    return await get_queue_stats(request, job.job_type, deadline=job.created_at)
