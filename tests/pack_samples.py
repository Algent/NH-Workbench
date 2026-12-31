"""A small pack to compare the daily of with other builds, as pack.load gives it."""

from datetime import UTC, datetime, timedelta

from nh_workbench.models import Build, PackEntry, PackInfo

VERSIONS = {  # mod -> its version in each build
    "Same": {"daily": "1", "2.9.0": "1", "experimental": "2-pre"},
    "Moved": {"daily": "2", "2.9.0": "1", "experimental": "2"},
}


async def compared_pack(cfg, force=False) -> PackInfo:
    now = datetime.now(UTC)
    builds = [
        Build("experimental", "exp-cfg", now - timedelta(days=11), 144),
        Build("previous_daily", "prev-cfg", now - timedelta(days=1)),
        Build("2.9.0", "2.9.0", now - timedelta(days=60)),
    ]
    build = next((b for b in builds if b.name == cfg.compare), None)
    hidden = cfg.compare == "none"
    shown = build.name if build else "2.9.0"
    entries = [
        PackEntry(name, "github", v["daily"], v["2.9.0"], "" if hidden else v.get(shown, ""), repo=f"o/{name}")
        for name, v in VERSIONS.items()
    ]
    return PackInfo(
        entries, "2.9.0", daily_build=836, daily_updated=now, builds=builds, compared=build, compared_hidden=hidden
    )
