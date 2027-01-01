"""Валидация URL прокси из .env."""

import pytest

import config


def test_empty_proxy_means_none():
    assert config.normalize_proxy("") is None
    assert config.normalize_proxy("   ") is None
    assert config.normalize_proxy(None) is None


@pytest.mark.parametrize(
    "raw",
    [
        "http://127.0.0.1:8080",
        "https://proxy.example.com:3128",
        "socks5://127.0.0.1:1080",
        "socks5h://127.0.0.1:1080",
        "socks4://127.0.0.1:1080",
        "socks4a://127.0.0.1:1080",
        "socks5://login:pass@10.0.0.1:1080",
        "  http://127.0.0.1:8080  ",  # пробелы по краям обрезаются
    ],
)
def test_valid_schemes(raw):
    assert config.normalize_proxy(raw).startswith(("http", "socks"))


@pytest.mark.parametrize(
    "raw",
    [
        "127.0.0.1:1080",  # без схемы
        "ftp://127.0.0.1:21",
        "httpx://proxy:8080",
        "прокси",
    ],
)
def test_invalid_schemes_rejected(raw):
    with pytest.raises(ValueError):
        config.normalize_proxy(raw)