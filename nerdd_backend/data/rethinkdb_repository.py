import asyncio
import copy
import logging
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncGenerator, List, Optional, Tuple

from rethinkdb import RethinkDB
from rethinkdb.errors import ReqlDriverError, ReqlOpFailedError

from ..models import (
    AnonymousUser,
    Challenge,
    Job,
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
    UserType,
)
from ..util import CompressedSet
from .exceptions import RecordAlreadyExistsError, RecordNotFoundError
from .repository import Repository

__all__ = ["RethinkDbRepository"]

logger = logging.getLogger(__name__)


class RethinkDbRepository(Repository):
    def __init__(self, host: str, port: int, database_name: str) -> None:
        self.r = RethinkDB()
        self.r.set_loop_type("asyncio")

        self.host = host
        self.port = port
        self.database_name = database_name
        self._connection = None
        self._connection_lock = asyncio.Lock()

    @asynccontextmanager
    async def _get_connection(self, use_database: bool = True) -> AsyncGenerator:
        connection = await self.r.connect(self.host, self.port)
        if use_database:
            connection.use(self.database_name)

        try:
            yield connection
        finally:
            await connection.close()

    async def _run(self, query: Any) -> Any:
        """
        Run a RethinkDB query on a shared connection. If the connection is closed, it will be
        re-established automatically.
        """

        # rethinkdb might close the shared connection -> try a second attempt with a new connection
        for attempt in range(2):
            async with self._connection_lock:
                # establish the shared connection if it doesn't exist yet or is closed
                if self._connection is None or not self._connection.is_open():
                    self._connection = await self.r.connect(self.host, self.port)
                    assert self._connection is not None
                    self._connection.use(self.database_name)

                connection = self._connection

            try:
                return await query.run(connection)
            except ReqlDriverError:
                # If the connection is closed and this was the first attempt, try again with a new
                # connection. Otherwise, re-raise the exception.
                if attempt == 1 or connection.is_open():
                    raise

                # In the meantime, the connection might have been re-opened by another coroutine.
                # -> check if the connection is still the same as the one we used for the query
                # -> if yes: set it to None and create a new one in the next attempt
                # -> if no: use the connection created by the other coroutine in the next attempt
                async with self._connection_lock:
                    if self._connection is connection:
                        self._connection = None

    async def close(self) -> None:
        async with self._connection_lock:
            if self._connection is not None:
                await self._connection.close()
                self._connection = None

    #
    # INITIALIZATION
    #
    async def initialize(self) -> None:
        async with self._get_connection(use_database=False) as connection:
            dbs = await self.r.db_list().run(connection)

            if self.database_name in dbs:
                logger.info(f"Using existing RethinkDB database '{self.database_name}'")
            else:
                # create database
                try:
                    await self.r.db_create(self.database_name).run(connection)
                except ReqlOpFailedError as e:
                    if not str(e).startswith("Database `nerdd` already exists"):
                        logger.exception("Failed to create database", exc_info=e)

            # use the same database for all table and index queries below
            connection.use(self.database_name)

            # create tables
            try:
                await self.r.table_create("modules", primary_key="id").run(connection)
            except ReqlOpFailedError:
                pass

            try:
                await self.r.table_create("sources", primary_key="id").run(connection)
            except ReqlOpFailedError:
                pass

            try:
                await self.r.table_create("jobs", primary_key="id").run(connection)
            except ReqlOpFailedError:
                pass

            try:
                await self.r.table_create("results", primary_key="id").run(connection)
            except ReqlOpFailedError:
                pass

            try:
                await self.r.table_create("checkpoints", primary_key="id").run(connection)
            except ReqlOpFailedError:
                pass

            try:
                await self.r.table_create("users", primary_key="id").run(connection)
            except ReqlOpFailedError:
                pass

            try:
                await self.r.table_create("challenges", primary_key="id").run(connection)
            except ReqlOpFailedError:
                pass

            # create an index on status in jobs table
            try:
                await self.r.table("jobs").index_create("status").run(connection)
                # wait for index to be ready
                await self.r.table("jobs").index_wait("status").run(connection)
            except ReqlOpFailedError as e:
                if not str(e).startswith("Index `status` already exists"):
                    logger.exception("Failed to create index", exc_info=e)

            # create an index on job_id in results table
            try:
                await self.r.table("results").index_create("job_id").run(connection)

                # wait for index to be ready
                await self.r.table("results").index_wait("job_id").run(connection)
            except ReqlOpFailedError as e:
                if not str(e).startswith("Index `job_id` already exists"):
                    logger.exception("Failed to create index", exc_info=e)

            # create an index on job_id in checkpoints table
            try:
                await self.r.table("checkpoints").index_create("job_id").run(connection)

                # wait for index to be ready
                await self.r.table("checkpoints").index_wait("job_id").run(connection)
            except ReqlOpFailedError as e:
                if not str(e).startswith("Index `job_id` already exists"):
                    logger.exception("Failed to create index", exc_info=e)

            # create an index on ip_address in anonymous_users table
            try:
                await self.r.table("users").index_create("ip_address").run(connection)

                # wait for index to be ready
                await self.r.table("users").index_wait("ip_address").run(connection)
            except ReqlOpFailedError as e:
                if not str(e).startswith("Index `ip_address` already exists"):
                    logger.exception("Failed to create index", exc_info=e)

            # create an index on created_at in sources table
            try:
                await self.r.table("sources").index_create("created_at").run(connection)
            except ReqlOpFailedError as e:
                if not str(e).startswith("Index `created_at` already exists"):
                    logger.exception("Failed to create index", exc_info=e)
                    raise

            # wait even when another backend instance created the index
            await self.r.table("sources").index_wait("created_at").run(connection)

    #
    # MODULES
    #
    async def get_module_changes(
        self,
    ) -> AsyncGenerator[Tuple[Optional[ModuleInternal], Optional[ModuleInternal]], None]:
        async with self._get_connection() as connection:
            cursor = await self.r.table("modules").changes(include_initial=True).run(connection)

            try:
                async for change in cursor:
                    if "old_val" not in change or change["old_val"] is None:
                        old_module = None
                    else:
                        old_module = ModuleInternal(**change["old_val"])

                    if "new_val" not in change or change["new_val"] is None:
                        new_module = None
                    else:
                        new_module = ModuleInternal(**change["new_val"])

                    yield old_module, new_module
            finally:
                await cursor.close()

    async def get_all_modules(self) -> List[ModuleInternal]:
        cursor = await self._run(self.r.table("modules"))
        return [ModuleInternal(**item) async for item in cursor]

    async def get_module_by_id(self, module_id: str) -> ModuleInternal:
        result = await self._run(self.r.table("modules").get(module_id))

        if result is None:
            raise RecordNotFoundError(ModuleInternal, module_id)

        return ModuleInternal(**result)

    async def create_module_table(self) -> None:
        try:
            await self._run(self.r.table_create("modules", primary_key="id"))
        except ReqlOpFailedError:
            pass

    async def create_module(self, module: ModuleInternal) -> ModuleInternal:
        result = await self._run(
            self.r.table("modules").insert(
                module.model_dump(), conflict="error", return_changes=True
            )
        )

        if result["errors"] > 0:
            first_error = result.get("first_error", "")
            if first_error.startswith("Duplicate primary key "):
                raise RecordAlreadyExistsError(ModuleInternal, module.id)

            raise Exception(f"Failed to create module: {first_error}")

        return ModuleInternal(**result["changes"][0]["new_val"])

    async def update_module(self, module: ModuleInternal) -> ModuleInternal:
        result = await self._run(
            self.r
            .table("modules")
            .get(module.id)
            .update(module.model_dump(), return_changes="always")
        )

        if result["changes"] is None or len(result["changes"]) == 0:
            raise RecordNotFoundError(ModuleInternal, module.id)

        return ModuleInternal(**result["changes"][0]["new_val"])

    #
    # JOBS
    #
    async def get_job_with_result_changes(
        self, job_id: str
    ) -> AsyncGenerator[Tuple[Optional[JobWithResults], Optional[JobWithResults]], None]:
        async with self._get_connection() as connection:
            cursor = (
                await self.r
                .table("jobs")
                .get(job_id)
                .changes(include_initial=False)
                .union(
                    self.r
                    .table("results")
                    .get_all(job_id, index="job_id")
                    .pluck("mol_id")
                    .changes(include_initial=False)
                )
                .run(connection)
            )

            try:
                job: Optional[JobWithResults] = await self.get_job_with_results(job_id)

                yield None, job

                async for change in cursor:
                    assert job is not None

                    if "new_val" not in change or change["new_val"] is None:
                        new_job = None
                    elif "mol_id" in change["new_val"]:
                        # result entries change
                        entries_processed = copy.deepcopy(job.entries_processed)
                        entries_processed.add(change["new_val"]["mol_id"])
                        new_job = JobWithResults(**{
                            **job.model_dump(),
                            "entries_processed": entries_processed,
                        })
                    else:
                        # job change (status, num_entries_total, etc.)
                        new_job = JobWithResults(
                            **change["new_val"], entries_processed=job.entries_processed
                        )

                    yield job, new_job
                    job = new_job

                    if job is None or job.is_done():
                        break
            finally:
                await cursor.close()

    async def get_job_changes(
        self, job_id: str
    ) -> AsyncGenerator[Tuple[Optional[JobInternal], Optional[JobInternal]], None]:
        async with self._get_connection() as connection:
            cursor = (
                await self.r
                .table("jobs")
                .get(job_id)
                .changes(include_initial=False)
                .run(connection)
            )

            try:
                async for change in cursor:
                    if change["old_val"] is None:
                        old_job = None
                    else:
                        old_job = JobInternal(**change["old_val"])

                    if change["new_val"] is None:
                        new_job = None
                    else:
                        new_job = JobInternal(**change["new_val"])

                    yield old_job, new_job

                    if new_job is None:
                        break
            finally:
                await cursor.close()

    async def create_jobs_table(self) -> None:
        try:
            await self._run(self.r.table_create("jobs", primary_key="id"))
        except ReqlOpFailedError:
            pass

    async def create_job(self, job: JobInternal) -> JobWithResults:
        result = await self._run(
            self.r.table("jobs").insert(job.model_dump(), conflict="error", return_changes=False)
        )

        if result["errors"] > 0:
            first_error = result.get("first_error", "")
            if first_error.startswith("Duplicate primary key "):
                raise RecordAlreadyExistsError(JobInternal, job.id)

            raise Exception(f"Failed to create job: {first_error}")

        # JobWithResults adds the entries_processed field, which is not part of JobInternal.
        return JobWithResults(**job.model_dump())

    async def update_job(self, job_update: JobUpdate) -> JobInternal:
        # all fields can be updated in a single query
        # --> prepare an object with all fields that should be updated
        update_set: dict[str, Any] = {}
        if job_update.status is not None:
            update_set["status"] = job_update.status
        if job_update.num_entries_total is not None:
            update_set["num_entries_total"] = job_update.num_entries_total
        if job_update.num_checkpoints_total is not None:
            update_set["num_checkpoints_total"] = job_update.num_checkpoints_total
        if job_update.new_output_formats is not None:
            update_set["output_formats"] = self.r.row["output_formats"].set_union(
                job_update.new_output_formats
            )
        if job_update.new_checkpoint_processed is not None:
            update_set["checkpoints_processed"] = (
                self.r
                .row["checkpoints_processed"]
                .default([])
                .set_insert(job_update.new_checkpoint_processed)
            )

        # update the job in the database
        changes = await self._run(
            self.r
            .table("jobs")
            .get(job_update.id)
            .update(
                self.r.branch(self.r.row["status"] == "deleting", {}, update_set),
                return_changes="always",
            )
        )

        if changes["errors"] > 0:
            raise RuntimeError(changes["first_error"])

        updated_job = changes["changes"][0]["new_val"] if len(changes["changes"]) > 0 else None

        if updated_job is None or changes["changes"][0]["old_val"]["status"] == "deleting":
            raise RecordNotFoundError(Job, job_update.id)

        return JobInternal(**updated_job)

    async def get_job_by_id(self, job_id: str) -> JobInternal:
        result = await self._run(self.r.table("jobs").get(job_id))

        if result is None or result["status"] == "deleting":
            raise RecordNotFoundError(Job, job_id)

        return JobInternal(**result)

    async def get_job_with_results(self, job_id: str) -> JobWithResults:
        job = await self.get_job_by_id(job_id)
        if job.status == "completed" and job.num_entries_total is not None:
            return JobWithResults(
                **job.model_dump(),
                entries_processed=CompressedSet([(0, job.num_entries_total)]),
            )

        result = await self._run(
            self.r
            .table("jobs")
            .get(job_id)
            .do(
                lambda job: self.r.branch(
                    job.eq(None),  # check if job exists
                    None,
                    job.merge({
                        "entries_processed": self.r
                        .table("results")
                        .get_all(job["id"], index="job_id")
                        .pluck("mol_id")
                        .map(lambda row: row["mol_id"])
                        .distinct()
                        .coerce_to("array")
                    }),
                )
            )
        )

        if result is None or result["status"] == "deleting":
            raise RecordNotFoundError(Job, job_id)

        return JobWithResults(**result)

    async def delete_job_by_id(self, job_id: str) -> None:
        await self._run(self.r.table("jobs").get(job_id).delete())

    async def try_acquire_job_lease(
        self, job_id: str, status: OutboxStatus, token: str, ttl_seconds: int
    ) -> bool:
        now = self.r.now()
        result = await self._run(
            self.r
            .table("jobs")
            .get(job_id)
            .update(
                lambda job: self.r.branch(
                    (job["status"] == status) & (job["lease_until"].default(now) <= now),
                    {"lease_token": token, "lease_until": now.add(ttl_seconds)},
                    {},
                )
            )
        )
        if result["errors"] > 0:
            raise RuntimeError(result["first_error"])
        return result["replaced"] == 1

    async def release_job_lease(
        self, job_id: str, token: str, published: Optional[OutboxStatus] = None
    ) -> None:
        result = await self._run(
            self.r
            .table("jobs")
            .get(job_id)
            .replace(
                lambda job: self.r.branch(
                    job["lease_token"].default(None) != token,
                    job,
                    (job["status"] == "deleting") & (published == "deleting"),
                    None,
                    job.merge({
                        "lease_token": None,
                        "lease_until": None,
                        "status": self.r.branch(
                            (job["status"] == "dispatching") & (published == "dispatching"),
                            "created",
                            job["status"],
                        ),
                    }),
                )
            )
        )
        if result["errors"] > 0:
            raise RuntimeError(result["first_error"])

    async def get_jobs_by_status(
        self,
        module_id: Optional[str],
        status: List[JobStatus] | JobStatus,
        deadline: Optional[datetime] = None,
    ) -> AsyncGenerator[JobInternal, None]:
        if isinstance(status, str):
            status = [status]

        cursor = await self._run(
            self.r
            .table("jobs")
            .get_all(*status, index="status")
            .filter((self.r.row["job_type"] == module_id) if module_id is not None else True)
            .filter((self.r.row["created_at"] < deadline) if deadline is not None else True)
        )

        try:
            async for item in cursor:
                yield JobInternal(**item)
        finally:
            await cursor.close()

    async def get_expired_jobs(self, deadline: datetime) -> AsyncGenerator[JobInternal, None]:
        cursor = await self._run(
            self.r.table("jobs").filter(
                lambda job: (job["created_at"] < deadline) & (job["status"] != "deleting")
            )
        )

        try:
            async for item in cursor:
                yield JobInternal(**item)
        finally:
            await cursor.close()

    #
    # SOURCES
    #
    async def create_sources_table(self) -> None:
        try:
            await self._run(self.r.table_create("sources", primary_key="id"))
        except ReqlOpFailedError:
            pass

    async def create_source(self, source: Source) -> Source:
        result = await self._run(
            self.r.table("sources").insert(
                source.model_dump(), conflict="error", return_changes=True
            )
        )

        if result["errors"] > 0:
            first_error = result.get("first_error", "")
            if first_error.startswith("Duplicate primary key "):
                raise RecordAlreadyExistsError(Source, source.id)

            raise Exception(f"Failed to create source: {first_error}")

        return Source(**result["changes"][0]["new_val"])

    async def get_source_by_id(self, source_id: str) -> Source:
        result = await self._run(self.r.table("sources").get(source_id))

        if result is None:
            raise RecordNotFoundError(Source, source_id)

        return Source(**result)

    async def delete_source_by_id(self, source_id: str) -> None:
        await self._run(self.r.table("sources").get(source_id).delete())

    async def get_expired_sources(self, deadline: datetime) -> AsyncGenerator[Source, None]:
        cursor = await self._run(
            self.r.table("sources").between(self.r.minval, deadline, index="created_at")
        )

        try:
            async for item in cursor:
                yield Source(**item)
        finally:
            await cursor.close()

    #
    # RESULTS
    #
    async def create_results_table(self) -> None:
        try:
            await self._run(self.r.table_create("results", primary_key="id"))
        except ReqlOpFailedError:
            pass

    async def get_all_results_by_job_id(self, job_id: str) -> List[Result]:
        cursor = await self._run(self.r.table("results").get_all(job_id, index="job_id"))
        return [Result(**item) async for item in cursor]

    async def get_results_by_job_id(
        self,
        job_id: str,
        start_mol_id: Optional[int] = None,
        end_mol_id: Optional[int] = None,
    ) -> List[Result]:
        start_condition = (
            (self.r.row["mol_id"] >= start_mol_id) if start_mol_id is not None else True
        )
        end_condition = (self.r.row["mol_id"] <= end_mol_id) if end_mol_id is not None else True

        cursor = await self._run(
            self.r
            .table("results")
            .get_all(job_id, index="job_id")
            .filter(start_condition & end_condition)
            .order_by("mol_id")
        )

        if cursor is None:
            raise RecordNotFoundError(Result, job_id)

        return [Result(**item) for item in cursor]

    async def upsert_results(self, results: List[Result]) -> None:
        changes = await self._run(
            self.r.table("results").insert(
                [result.model_dump() for result in results],
                conflict="replace",
                return_changes=False,
            )
        )

        if changes["errors"] > 0:
            raise Exception(f"Failed to upsert results: {changes['first_error']}")

    async def get_result_changes(
        self,
        job_id: str,
        start_mol_id: Optional[int] = None,
        end_mol_id: Optional[int] = None,
    ) -> AsyncGenerator[Tuple[Optional[Result], Optional[Result]], None]:
        start_condition = (
            (self.r.row["mol_id"] >= start_mol_id) if start_mol_id is not None else True
        )
        end_condition = (self.r.row["mol_id"] <= end_mol_id) if end_mol_id is not None else True

        async with self._get_connection() as connection:
            cursor = (
                await self.r
                .table("results")
                .get_all(job_id, index="job_id")
                .filter(start_condition & end_condition)
                .changes(include_initial=True)
                .run(connection)
            )

            try:
                async for change in cursor:
                    if "old_val" not in change or change["old_val"] is None:
                        old_result = None
                    else:
                        old_result = Result(**change["old_val"])

                    if "new_val" not in change or change["new_val"] is None:
                        new_result = None
                    else:
                        new_result = Result(**change["new_val"])

                    yield old_result, new_result
            finally:
                await cursor.close()

    async def delete_results_by_job_id(self, job_id: str) -> None:
        await self._run(self.r.table("results").get_all(job_id, index="job_id").delete())

    #
    # CHECKPOINTS
    #
    async def create_result_checkpoints_table(self) -> None:
        try:
            await self._run(self.r.table_create("checkpoints", primary_key="id"))
        except ReqlOpFailedError:
            pass

    async def create_result_checkpoint(self, checkpoint: ResultCheckpoint) -> ResultCheckpoint:
        result = await self._run(
            self.r.table("checkpoints").insert(
                checkpoint.model_dump(), conflict="error", return_changes=True
            )
        )

        if result["errors"] > 0:
            first_error = result.get("first_error", "")
            if first_error.startswith("Duplicate primary key "):
                raise RecordAlreadyExistsError(ResultCheckpoint, checkpoint.id)

            raise Exception(f"Failed to create result checkpoint: {first_error}")

        return ResultCheckpoint(**result["changes"][0]["new_val"])

    async def update_result_checkpoint(self, checkpoint: ResultCheckpoint) -> ResultCheckpoint:
        result = await self._run(
            self.r
            .table("checkpoints")
            .get(checkpoint.id)
            .update(checkpoint.model_dump(), return_changes="always")
        )

        if result["changes"] is None or len(result["changes"]) == 0:
            raise RecordNotFoundError(ResultCheckpoint, checkpoint.id)

        return ResultCheckpoint(**result["changes"][0]["new_val"])

    async def get_result_checkpoints_by_job_id(self, job_id: str) -> List[ResultCheckpoint]:
        cursor = await self._run(self.r.table("checkpoints").get_all(job_id, index="job_id"))
        return [ResultCheckpoint(**item) async for item in cursor]

    async def get_result_checkpoints_by_module_id(self, module_id: str) -> List[ResultCheckpoint]:
        cursor = await self._run(
            self.r.table("checkpoints").filter(self.r.row["job_type"] == module_id)
        )
        return [ResultCheckpoint(**item) async for item in cursor]

    async def delete_result_checkpoints_by_job_id(self, job_id: str) -> None:
        await self._run(self.r.table("checkpoints").get_all(job_id, index="job_id").delete())

    #
    # USERS
    #
    async def create_users_table(self) -> None:
        try:
            await self._run(self.r.table_create("users", primary_key="id"))
        except ReqlOpFailedError:
            pass

    async def get_user_by_ip_address(self, ip_address: str) -> AnonymousUser:
        result = await self._run(self.r.table("users").get_all(ip_address, index="ip_address"))

        if result is None:
            raise RecordNotFoundError(AnonymousUser, ip_address)

        users = [AnonymousUser(**item) async for item in result]
        if len(users) == 0:
            raise RecordNotFoundError(AnonymousUser, ip_address)

        return users[0]

    async def get_user_by_id(self, user_id: str) -> User:
        result = await self._run(self.r.table("users").get(user_id))

        if result is None:
            raise RecordNotFoundError(User, user_id)

        if result["user_type"] == UserType.ANONYMOUS:
            return AnonymousUser(**result)
        else:
            raise ValueError(f"Unknown user type: {result['user_type']}")

    async def create_user(self, user: User) -> User:
        result = await self._run(
            self.r.table("users").insert(user.model_dump(), conflict="error", return_changes=True)
        )

        if result["errors"] > 0:
            first_error = result.get("first_error", "")
            if first_error.startswith("Duplicate primary key "):
                raise RecordAlreadyExistsError(User, user.id)

            raise Exception(f"Failed to create user: {first_error}")

        return user

    async def get_recent_jobs_by_user(self, user: User, num_seconds: int) -> List[JobInternal]:
        cursor = await self._run(
            self.r.table("jobs").filter(
                (self.r.row["user_id"] == user.id)
                & (self.r.row["status"] != "deleting")
                & (self.r.row["created_at"] > self.r.now().sub(num_seconds))
            )
        )

        return [JobInternal(**item) async for item in cursor]

    #
    # CHALLENGES
    #
    async def create_challenges_table(self) -> None:
        try:
            await self._run(self.r.table_create("challenges", primary_key="id"))
        except ReqlOpFailedError:
            pass

    async def create_challenge(self, challenge: Challenge) -> Challenge:
        result = await self._run(
            self.r.table("challenges").insert(
                challenge.model_dump(), conflict="error", return_changes=True
            )
        )

        if result["errors"] > 0:
            first_error = result.get("first_error", "")
            if first_error.startswith("Duplicate primary key "):
                raise RecordAlreadyExistsError(Challenge, challenge.id)

            raise Exception(f"Failed to create challenge: {first_error}")

        return Challenge(**result["changes"][0]["new_val"])

    async def get_challenge_by_salt(self, salt: str) -> Challenge:
        result = await self._run(
            self.r.table("challenges").filter(lambda challenge: challenge["salt"] == salt)
        )

        if result is None:
            raise RecordNotFoundError(Challenge, salt)

        challenges = [Challenge(**item) async for item in result]
        if len(challenges) == 0:
            raise RecordNotFoundError(Challenge, salt)

        return challenges[0]

    async def delete_challenge_by_id(self, id: str) -> None:
        result = await self._run(self.r.table("challenges").get(id).delete())

        if result["deleted"] == 0:
            raise RecordNotFoundError(Challenge, id)

    async def delete_expired_challenges(self, deadline: datetime) -> None:
        await self._run(
            self.r
            .table("challenges")
            .filter(lambda challenge: challenge["expires_at"] < deadline)
            .delete()
        )
