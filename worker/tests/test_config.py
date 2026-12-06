import pytest

from cardfactory_worker.config import Config, ConfigError

BASE = {"CARDFACTORY_URL": "https://cartes.example/", "WORKER_TOKEN": "secret"}


def test_defaults():
    c = Config.from_env({**BASE, "WORKER_ID": "gpu-box"})
    assert c.server_url == "https://cartes.example"
    assert c.engine_url == "http://127.0.0.1:11434"
    assert (c.poll_interval, c.lease_max, c.lease_kinds) == (30.0, 1, ("generate", "ocr", "embed"))
    assert c.gpu_check == "auto"


def test_overrides():
    c = Config.from_env(
        {**BASE, "LEASE_MAX": "3", "LEASE_KINDS": "ocr", "GPU_CHECK": "off", "GPU_CARD": "card0", "MIN_FREE_VRAM_MB": "18000"}
    )
    assert (c.lease_max, c.lease_kinds, c.gpu_check, c.gpu_card, c.min_free_vram_mb) == (3, ("ocr",), "off", "card0", 18000)


@pytest.mark.parametrize(
    "env",
    [
        {"WORKER_TOKEN": "secret"},
        {"CARDFACTORY_URL": "https://x"},
        {**BASE, "WORKER_TOKEN": "  "},
        {**BASE, "POLL_INTERVAL": "soon"},
        {**BASE, "GPU_CHECK": "maybe"},
    ],
)
def test_invalid(env):
    with pytest.raises(ConfigError):
        Config.from_env(env)


def test_token_not_in_repr():
    assert "secret" not in repr(Config.from_env(BASE))


@pytest.mark.parametrize("value,expected", [("on", "auto"), ("AUTO", "auto"), ("amd", "amd"), ("nvidia", "nvidia")])
def test_gpu_check_values(value, expected):
    assert Config.from_env({**BASE, "GPU_CHECK": value}).gpu_check == expected


def test_more_servers_by_priority():
    c = Config.from_env({**BASE, "CARDFACTORY_URL_2": "http://127.0.0.1:8100/", "WORKER_TOKEN_2": "other",
                         "CARDFACTORY_URL_4": "http://x", "WORKER_TOKEN_4": "y"})
    assert c.servers == (("https://cartes.example", "secret"), ("http://127.0.0.1:8100", "other"), ("http://x", "y"))
    assert "other" not in repr(c)
    with pytest.raises(ConfigError, match="go together"):
        Config.from_env({**BASE, "CARDFACTORY_URL_2": "http://127.0.0.1:8100"})
