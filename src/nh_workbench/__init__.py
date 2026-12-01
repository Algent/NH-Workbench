APP_NAME = "nh-workbench"
OLD_APP_NAME = "gtnh-devenv-tools"  # the tool's name before NH Workbench: its config and cache folders are moved


def _cache_dir():
    from .config import cache_dir

    return cache_dir()


def _configure_spark() -> None:
    from . import sparkreader

    sparkreader.configure(APP_NAME, _cache_dir)


_configure_spark()
