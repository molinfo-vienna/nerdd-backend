import logging

from fastapi import FastAPI
from nerdd_link import LogMessage, ResultCheckpointMessage

from ..data import RecordAlreadyExistsError, RecordNotFoundError
from ..models import JobUpdate, ResultCheckpoint
from .action_with_context import ActionWithContext

__all__ = ["SaveResultCheckpointToDb"]

logger = logging.getLogger(__name__)


class SaveResultCheckpointToDb(ActionWithContext[ResultCheckpointMessage]):
    def __init__(self, app: FastAPI) -> None:
        super().__init__(app, app.state.channel.result_checkpoints_topic())

    async def _process_message(self, message: ResultCheckpointMessage) -> None:
        job_id = message.job_id
        checkpoint_id = message.checkpoint_id
        logger.info(f"Received result checkpoint {checkpoint_id} for job {job_id}")

        try:
            job = await self.repository.get_job_by_id(job_id)
        except RecordNotFoundError:
            # the job might not exist anymore, e.g., if it was deleted
            logger.warning(f"Job {job_id} not found, skipping checkpoint processing")
            return

        # only update the status if it is in a state before "processing"
        # (status should never be "dispatching" here, but we allow it for robustness)
        if job.status in ("dispatching", "created"):
            # update job status
            job = await self.repository.update_job(JobUpdate(id=job_id, status="processing"))

        # create result checkpoint
        try:
            await self.repository.create_result_checkpoint(
                ResultCheckpoint(
                    id=f"{job_id}-{checkpoint_id}", job_type=job.job_type, **message.model_dump()
                )
            )
        except RecordAlreadyExistsError:
            logger.warning(
                f"Result checkpoint {checkpoint_id} for job {job_id} already exists, skipping"
            )

        if job.status == "processing":
            job = await self.repository.update_job(
                JobUpdate(id=job_id, new_checkpoint_processed=checkpoint_id)
            )

        #
        # check if all checkpoints have been processed
        # TODO: this completion check is duplicated in UpdateJobSize
        #

        # do a fresh read of the job
        job = await self.repository.get_job_by_id(job_id)
        checkpoints = await self.repository.get_result_checkpoints_by_job_id(job_id)

        if (
            job.status == "processing"
            and job.num_checkpoints_total is not None
            and len(checkpoints) == job.num_checkpoints_total
        ):
            await self.channel.logs_topic().send(
                LogMessage(job_id=job_id, message_type="all_checkpoints_processed")
            )

    def _get_group_name(self) -> str:
        return "save-result-checkpoint-to-db"
