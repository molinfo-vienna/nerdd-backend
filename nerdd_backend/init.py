import hydra
from hydra.core.config_store import ConfigStore
from nerdd_link.utils import async_to_sync

from .config import AppConfig
from .factory import get_repository

ConfigStore.instance().store(name="config", node=AppConfig)


@hydra.main(version_base=None, config_path="config", config_name="development")
@async_to_sync
async def init(cfg: AppConfig) -> None:
    repository = get_repository(cfg.db)
    try:
        await repository.initialize()
        await repository.validate_schema()
    finally:
        await repository.close()


if __name__ == "__main__":
    init()
