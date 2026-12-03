from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, computed_field

from ..util import CompressedSet

__all__ = [
    "Job",
    "JobCreate",
    "JobInternal",
    "JobPublic",
    "JobStatus",
    "JobUpdate",
    "JobWithResults",
    "OutboxStatus",
    "OutputFile",
]

# Purpose of the different Job models:
# * JobCreate: Contains all fields required to create a new job (used in the jobs router).
# * Job: The base model containing essential fields for JobInternal, JobWithResults and JobPublic.
# * JobInternal: Contains all fields that should be stored in the database.
# * JobWithResults: Extends JobInternal with fields associated with job results.
# * JobPublic: Contains all fields that should be visible to the user.
# * JobUpdate: Specifies possible modifications to change a job record.


class OutputFile(BaseModel):
    format: str
    url: str


OutboxStatus = Literal["dispatching", "deleting"]
JobStatus = Literal[
    "dispatching", "deleting", "created", "processing", "serializing", "completed", "failed"
]


class Job(BaseModel):
    id: str
    job_type: str
    source_id: str
    params: dict
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    page_size: int = 10
    status: JobStatus = "created"
    num_entries_total: Optional[int] = None


class JobInternal(Job):
    user_id: Optional[str] = None
    referer: Optional[str] = None
    max_num_molecules: int = 10000
    checkpoint_size: int = 100
    num_checkpoints_total: Optional[int] = None
    output_formats: List[str] = []
    checkpoints_processed: List[int] = []
    # for atommic job access (locking):
    lease_token: Optional[str] = None
    lease_until: Optional[datetime] = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def num_checkpoints_processed(self) -> int:
        return len(self.checkpoints_processed)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def num_estimated_entries_processed(self) -> int:
        return self.estimated_entries_processed.count()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def estimated_entries_processed(self) -> CompressedSet:
        intervals = []
        for cp_id in sorted(set(self.checkpoints_processed)):
            start = cp_id * self.checkpoint_size
            if self.num_entries_total is not None and self.num_checkpoints_total is not None:
                if cp_id == self.num_checkpoints_total - 1:
                    end = self.num_entries_total
                else:
                    end = (cp_id + 1) * self.checkpoint_size
            else:
                end = (cp_id + 1) * self.checkpoint_size
            if end > start:
                intervals.append((start, end))
        return CompressedSet(intervals)


class JobWithResults(JobInternal):
    entries_processed: CompressedSet = CompressedSet()

    @computed_field  # type: ignore[prop-decorator]
    @property
    def num_entries_processed(self) -> int:
        return self.entries_processed.count()

    def is_done(self) -> bool:
        return self.status == "completed" and self.num_entries_processed == self.num_entries_total


class JobCreate(BaseModel):
    job_type: str
    source_id: str
    params: Dict[str, Any]


class JobPublic(Job):
    entries_processed: CompressedSet = CompressedSet()
    num_pages_total: Optional[int]
    num_pages_processed: int
    output_files: List[OutputFile]
    job_url: str
    results_url: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def num_entries_processed(self) -> int:
        return self.entries_processed.count()


class JobUpdate(BaseModel):
    id: str
    status: Optional[JobStatus] = None
    num_entries_total: Optional[int] = None
    num_checkpoints_total: Optional[int] = None
    # output formats update
    new_output_formats: Optional[List[str]] = None
    # checkpoint processed update
    new_checkpoint_processed: Optional[int] = None
