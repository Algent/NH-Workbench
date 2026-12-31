import sys

APP_NAME = "nh-workbench"
OLD_APP_NAME = "gtnh-devenv-tools"  # the tool's name before NH Workbench: its config and cache folders are moved


def _configure_spark() -> None:
    """The spark tool (the sparknh-reader package) names itself after this tool, which is how its agent skill finds
    this checkout, and keeps its files in its own cache folder, shared with its standalone app. It is the installed
    package, or the checkout spark_reader names in the config."""
    from .config import is_reader_checkout, reader_checkout, spark_cache_dir

    checkout = reader_checkout()
    if checkout and is_reader_checkout(checkout):
        sys.path.insert(0, str(checkout / "src"))
    import sparknh_reader

    sparknh_reader.configure(APP_NAME, spark_cache_dir)


_configure_spark()
