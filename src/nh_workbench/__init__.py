APP_NAME = "nh-workbench"
OLD_APP_NAME = "gtnh-devenv-tools"  # the tool's name before NH Workbench: its config and cache folders are moved


def _configure_spark() -> None:
    """The spark tool (the sparknh-reader package) names itself after this tool, which is how its agent skill finds
    this checkout, and keeps its files in its own cache folder, shared with its standalone app."""
    import sparknh_reader

    from .config import spark_cache_dir

    sparknh_reader.configure(APP_NAME, spark_cache_dir)


_configure_spark()
