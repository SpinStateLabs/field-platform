"""integration/fly/fly.portal.toml is the config of the portal's own estate (app ff-field-prod). It differs from the
service estate's fly.toml in the app name and the machine size ONLY: ``fly deploy -c`` applies the file's [[vm]] over
whatever the machine was resized to, so the size has to be committed."""

from __future__ import annotations

import tomllib
from pathlib import Path

FLY = Path(__file__).resolve().parents[2] / "integration" / "fly"


def _load(name: str) -> dict:
    return tomllib.loads((FLY / name).read_text(encoding="utf-8"))


def test_it_names_the_portal_estate_at_one_shared_cpu_and_two_gigabytes():
    portal = _load("fly.portal.toml")
    assert portal["app"] == "ff-field-prod"
    assert portal["vm"] == [{"cpu_kind": "shared", "cpus": 1, "memory": "2gb"}]


def test_everything_else_equals_the_service_estate_config():
    """A setting added to fly.toml (a check, a mode, a mount) reaches this estate too, or this fails."""
    base, portal = _load("fly.toml"), _load("fly.portal.toml")
    for key in ("app", "vm"):
        base.pop(key)
        portal.pop(key)
    assert portal == base


def test_the_readme_deploys_it_with_this_file():
    readme = (FLY / "README.md").read_text(encoding="utf-8")
    assert "-c integration/fly/fly.portal.toml" in readme
