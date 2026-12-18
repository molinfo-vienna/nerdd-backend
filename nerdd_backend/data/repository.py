from abc import ABC, abstractmethod
from asyncio import Queue, create_task, gather
from contextlib import aclosing
from datetime import datetime
from typing import Any, AsyncGenerator, List, Optional, Tuple

from ..models import (
    AnonymousUser,
    Challenge,
    JobInternal,
    JobStatus,
    JobUpdate,
    JobWithResults,
    ModuleInternal,
    OutboxStatus,
    Result,
    ResultCheckpoint,
    Source,
    User,
)
from ..util import CompressedSet

__all__ = ["Repository"]


class Repository(ABC):
    #
    # INITIALIZATION
    #
    @abstractmethod
    async def initialize(self) -> None:
        pass

    @abstractmethod
    async def validate_schema(self) -> None:
        pass

    @abstractmethod
    async def close(self) -> None:
        pass

    #
    # MODULES
    #
    @abstractmethod
    def get_module_changes(
        self,
    ) -> AsyncGenerator[Tuple[Optional[ModuleInternal], Optional[ModuleInternal]], None]:
        pass

    @abstractmethod
    async def get_all_modules(self) -> List[ModuleInternal]:
        pass

    @abstractmethod
    async def get_module_by_id(self, module_id: str) -> ModuleInternal:
        pass

    @abstractmethod
    async def create_module(self, module: ModuleInternal) -> ModuleInternal:
        pass

    @abstractmethod
    async def update_module(self, module: ModuleInternal) -> ModuleInternal:
        pass

    #
    # JOBS
    #
    async def get_job_with_result_changes(
        self, job_id: str
    ) -> AsyncGenerator[Tuple[Optional[JobWithResults], Optional[JobWithResults]], None]:
        # The main idea of this method is to yield the changes of the job state.
        job = await self.get_job_with_results(job_id)

        # return the initial state of the job (None indicates that this is the initial state)
        yield None, job

        if job.is_done():
            return

        # We create two tasks that listen to the changes of job and results and put the changes into
        # a queue.
        queue = Queue[Tuple[str, Any]]()

        async def _drain_iterator(aiter: AsyncGenerator[Any, None], event_type: str) -> None:
            async with aclosing(aiter):
                async for item in aiter:
                    await queue.put((event_type, item))

        drain_tasks = [
            create_task(_drain_iterator(self.get_job_changes(job_id), "job_change")),
            create_task(_drain_iterator(self.get_result_changes(job_id), "results_change")),
        ]

        try:
            while True:
                event_type, (_, new) = await queue.get()
                if event_type == "job_change":
                    if new is not None and new.status != "deleting":
                        new_job = JobWithResults(
                            **new.model_dump(),
                            entries_processed=job.entries_processed,
                        )
                        yield job, new_job
                        job = new_job

                        if job.is_done():
                            # job is completed, we can exit the loop
                            break
                    else:
                        # job was deleted -> exit the loop
                        break
                elif event_type == "results_change" and new is not None:
                    if new.mol_id in job.entries_processed:
                        # result already processed, skip
                        continue

                    old_job_obj = job.model_dump()
                    old_job_obj["entries_processed"] = CompressedSet(
                        old_job_obj["entries_processed"]
                    )
                    old_job_obj["entries_processed"].add(new.mol_id)

                    new_job = JobWithResults(**old_job_obj)

                    yield job, new_job
                    job = new_job

                    if job.is_done():
                        # job is completed, we can exit the loop
                        break
        finally:
            for task in drain_tasks:
                task.cancel()
            await gather(*drain_tasks, return_exceptions=True)

    @abstractmethod
    def get_job_changes(
        self, job_id: str
    ) -> AsyncGenerator[Tuple[Optional[JobInternal], Optional[JobInternal]], None]:
        pass

    @abstractmethod
    async def create_job(self, job: JobInternal) -> JobWithResults:
        pass

    @abstractmethod
    async def update_job(self, job_update: JobUpdate) -> JobInternal:
        pass

    @abstractmethod
    async def get_job_by_id(self, job_id: str) -> JobInternal:
        pass

    @abstractmethod
    async def get_job_with_results(self, job_id: str) -> JobWithResults:
        pass

    @abstractmethod
    async def delete_job_by_id(self, job_id: str) -> None:
        pass

    @abstractmethod
    async def try_acquire_job_lease(
        self, job_id: str, status: OutboxStatus, token: str, ttl_seconds: int
    ) -> bool:
        pass

    @abstractmethod
    async def release_job_lease(
        self, job_id: str, token: str, published: Optional[OutboxStatus] = None
    ) -> None:
        pass

    @abstractmethod
    def get_jobs_by_status(
        self,
        module_id: Optional[str],
        status: List[JobStatus] | JobStatus,
        deadline: Optional[datetime] = None,
    ) -> AsyncGenerator[JobInternal, None]:
        pass

    @abstractmethod
    def get_expired_jobs(
        self,
        now: datetime,
    ) -> AsyncGenerator[JobInternal, None]:
        pass

    #
    # SOURCES
    #
    @abstractmethod
    async def create_source(self, source: Source) -> Source:
        pass

    @abstractmethod
    async def get_source_by_id(self, source_id: str) -> Source:
        pass

    @abstractmethod
    async def delete_source_by_id(self, source_id: str) -> None:
        pass

    @abstractmethod
    def get_expired_sources(
        self,
        now: datetime,
    ) -> AsyncGenerator[Source, None]:
        pass

    #
    # RESULTS
    #
    @abstractmethod
    async def get_results_by_job_id(
        self,
        job_id: str,
        start_mol_id: Optional[int] = None,
        end_mol_id: Optional[int] = None,
    ) -> List[Result]:
        pass

    @abstractmethod
    async def upsert_results(self, result: List[Result]) -> None:
        pass

    @abstractmethod
    def get_result_changes(
        self,
        job_id: str,
        start_mol_id: Optional[int] = None,
        end_mol_id: Optional[int] = None,
    ) -> AsyncGenerator[Tuple[Optional[Result], Optional[Result]], None]:
        pass

    @abstractmethod
    async def delete_results_by_job_id(self, job_id: str) -> None:
        pass

    #
    # CHECKPOINTS
    #
    @abstractmethod
    async def create_result_checkpoint(self, checkpoint: ResultCheckpoint) -> ResultCheckpoint:
        pass

    @abstractmethod
    async def update_result_checkpoint(self, checkpoint: ResultCheckpoint) -> ResultCheckpoint:
        pass

    @abstractmethod
    async def get_result_checkpoints_by_job_id(self, job_id: str) -> List[ResultCheckpoint]:
        pass

    @abstractmethod
    async def get_result_checkpoints_by_module_id(self, module_id: str) -> List[ResultCheckpoint]:
        pass

    @abstractmethod
    async def delete_result_checkpoints_by_job_id(self, job_id: str) -> None:
        pass

    #
    # USERS
    #
    @abstractmethod
    async def get_user_by_ip_address(self, ip_address: str) -> AnonymousUser:
        pass

    @abstractmethod
    async def create_user(self, user: User) -> User:
        pass

    @abstractmethod
    async def get_recent_jobs_by_user(self, user: User, num_seconds: int) -> List[JobInternal]:
        pass

    #
    # CHALLENGES (CAPTCHAS)
    #
    @abstractmethod
    async def get_challenge_by_salt(self, salt: str) -> Challenge:
        pass

    @abstractmethod
    async def create_challenge(self, challenge: Challenge) -> Challenge:
        pass

    @abstractmethod
    async def delete_challenge_by_id(self, id: str) -> None:
        pass

    @abstractmethod
    async def delete_expired_challenges(self, deadline: datetime) -> None:
        pass
