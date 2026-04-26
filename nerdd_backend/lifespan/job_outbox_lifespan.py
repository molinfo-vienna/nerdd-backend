import asyncio
import logging
from contextlib import aclosing
from time import monotonic
from uuid import uuid4

from fastapi import FastAPI
from nerdd_link import Channel, JobMessage, Tombstone

from ..data import Repository
from .abstract_lifespan import AbstractLifespan

__all__ = ["JobOutboxLifespan"]

logger = logging.getLogger(__name__)


class JobOutboxLifespan(AbstractLifespan):
    """Publish pending job creations and deletions from the job table."""

    lease_seconds = 60
    publish_timeout_seconds = 30
    poll_interval_seconds = 1

    async def start(self, app: FastAPI) -> None:
        self.repository: Repository = app.state.repository
        self.channel: Channel = app.state.channel

    async def run(self) -> None:
        jobs_topic = self.channel.jobs_topic()

        async def send_and_flush(message: JobMessage | Tombstone[JobMessage]) -> None:
            await jobs_topic.send(message)
            await self.channel.flush()

        while True:
            async with aclosing(
                self.repository.get_jobs_by_status(None, ["deleting", "dispatching"])
            ) as jobs:
                async for job in jobs:
                    status = job.status

                    if status != "deleting" and status != "dispatching":
                        continue

                    # try to aquire a lease (lock) for this job
                    token = str(uuid4())
                    deadline = monotonic() + self.publish_timeout_seconds
                    if not await self.repository.try_acquire_job_lease(
                        job.id, status, token, self.lease_seconds
                    ):
                        continue

                    message: JobMessage | Tombstone[JobMessage]
                    if status == "dispatching":
                        message = JobMessage(
                            id=job.id,
                            job_type=job.job_type,
                            source_id=job.source_id,
                            params=job.params,
                            max_num_molecules=job.max_num_molecules,
                            checkpoint_size=job.checkpoint_size,
                        )
                    else:  # status == "deleting"
                        message = Tombstone(JobMessage, id=job.id, job_type=job.job_type)

                    # send the message to the broker
                    try:
                        await asyncio.wait_for(send_and_flush(message), deadline - monotonic())
                    except Exception:
                        # Delivery is uncertain. Leave the lease in place until it expires.
                        logger.exception("Failed to publish job %s (%s)", job.id, status)
                        continue

                    # release the lease
                    await self.repository.release_job_lease(job.id, token, published=status)

            # since sending failed, we should back off a bit
            await asyncio.sleep(self.poll_interval_seconds)
