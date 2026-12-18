import logging

from nerdd_link import ChainedStorage, Channel, FileSystemStorage, S3Storage, Storage

from .config import AppConfig, ChannelConfig, DbConfig
from .data import MemoryRepository, Repository, RethinkDbRepository

logger = logging.getLogger(__name__)


def get_channel(config: ChannelConfig) -> Channel:
    return Channel.create_channel(
        config.name,
        broker_url=config.broker_url,
        broker_username=config.broker_username,
        broker_password=config.broker_password,
    )


def get_storage(config: AppConfig) -> Storage:
    if (
        config.s3_url is not None
        and config.s3_bucket is not None
        and config.s3_access_key_id is not None
        and config.s3_secret_access_key is not None
    ):
        s3_storage = S3Storage(
            url=config.s3_url,
            bucket_name=config.s3_bucket,
            access_key_id=config.s3_access_key_id,
            secret_access_key=config.s3_secret_access_key,
        )
        if config.media_root is not None:
            # During a transition period, we still write to S3. However, we have the option to
            # *read* from file system as fallback if files are not found on S3.
            storage: Storage = ChainedStorage(
                s3_storage,
                FileSystemStorage(config.media_root),
            )
        else:
            storage = s3_storage
    elif config.media_root is not None:
        storage = FileSystemStorage(config.media_root)
    else:
        raise ValueError("Either media_root or S3 parameters must be provided in the configuration")

    logger.info("Using storage backend: %s", type(storage).__name__)
    return storage


def get_repository(config: DbConfig) -> Repository:
    if config.name == "rethinkdb":
        if config.host is None or config.port is None or config.database_name is None:
            raise ValueError("RethinkDB configuration requires host, port, and database_name")
        return RethinkDbRepository(config.host, config.port, config.database_name)
    elif config.name == "memory":
        return MemoryRepository()
    else:
        raise ValueError(f"Unsupported database: {config.name}")
