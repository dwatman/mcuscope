"""A configured port with `autoconnect = false` stays closed until it is asked for (SPEC 3.3):
opening it takes the device from whoever it was left free for."""

from __future__ import annotations

from fastapi.testclient import TestClient

from mcuscope.config import Config, PortConfig, StorageConfig
from mcuscope.server import create_app
from tests.support import UNOPENABLE, UNOPENABLE_ALT


def test_only_the_ports_that_autoconnect_are_attached_at_start(tmp_path) -> None:
    config = Config(
        storage=StorageConfig(db_path=str(tmp_path / "cap.db")),
        ports=[PortConfig(alias="lazy", device=UNOPENABLE, autoconnect=False),
               PortConfig(alias="eager", device=UNOPENABLE_ALT, autoconnect=True)],
    )
    app = create_app(config, config_path=tmp_path / "config.toml")
    with TestClient(app, base_url="http://127.0.0.1") as c:
        assert [pt["alias"] for pt in c.get("/ports").json()["ports"]] == ["eager"]
