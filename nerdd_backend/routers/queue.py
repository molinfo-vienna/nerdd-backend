import math
from contextlib import aclosing
from datetime import datetime

from fastapi import HTTPException, Request

from ..config import AppConfig
from ..data import RecordNotFoundError, Repository
from ..models import QueueStats


async def get_queue_stats(
    request: Request, module_id: str, deadline: datetime | None = None
) -> QueueStats:
    """Summarize active jobs created strictly before the optional deadline."""
    app = request.app
    repository: Repository = app.state.repository
    config: AppConfig = app.state.config

    try:
        module = await repository.get_module_by_id(module_id)
    except RecordNotFoundError as e:
        raise HTTPException(status_code=404, detail="Module not found") from e

    #
    # Compute estimated waiting time
    #

    # Fetch all jobs of this module (but use a limit to keep this route responsive)
    horizon = 100
    job_sizes = []
    num_active_checkpoints = 0
    estimate = "upper_bound"
    async with aclosing(
        repository.get_jobs_by_status(
            module_id, ["dispatching", "created", "processing"], deadline=deadline
        )
    ) as jobs:
        async for job in jobs:
            if job.num_checkpoints_total is None:
                num_active_checkpoints += 1
            else:
                num_active_checkpoints += max(
                    job.num_checkpoints_total - job.num_checkpoints_processed, 0
                )

            job_sizes.append(
                max(job.num_entries_total - job.num_estimated_entries_processed, 0)
                if job.num_entries_total is not None
                else 10
            )

            if len(job_sizes) >= horizon:
                estimate = "lower_bound"
                break

    # the waiting time is still an approximation, because it doesn't consider the number of
    # available workers
    waiting_time_per_job = [
        job_size * module.seconds_per_molecule
        + math.ceil(job_size / module.batch_size) * module.startup_time_seconds
        for job_size in job_sizes
    ]
    waiting_time_seconds = sum(waiting_time_per_job)
    waiting_time_minutes = math.ceil(waiting_time_seconds / 60)

    #
    # Get remaining QueueStats parameters from the module configuration
    #
    max_num_molecules = module.max_num_molecules(
        config.max_job_duration_minutes,
        config.max_num_molecules_per_job,
    )
    checkpoint_size = module.checkpoint_size(
        config.max_job_duration_minutes,
        config.max_checkpoint_duration_minutes,
        config.max_num_molecules_per_job,
    )

    return QueueStats(
        module_id=module.id,
        num_active_jobs=len(job_sizes),
        num_active_checkpoints=num_active_checkpoints,
        waiting_time_minutes=waiting_time_minutes,
        estimate=estimate,
        seconds_per_molecule=module.seconds_per_molecule,
        startup_time_seconds=module.startup_time_seconds,
        max_num_molecules=max_num_molecules,
        checkpoint_size=checkpoint_size,
    )
