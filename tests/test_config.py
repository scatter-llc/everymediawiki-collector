"""Settings: contact_email in the User-Agent, from the config file or the environment."""

import pytest

from everymediawiki import __version__
from everymediawiki.config import ConfigError, Settings, load_settings


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("EMW_CONFIG", "EMW_DATABASE_URL", "EMW_CONTACT_EMAIL"):
        monkeypatch.delenv(name, raising=False)


def test_user_agent_without_email():
    ua = Settings(contact_url="https://x.example").user_agent
    assert ua == f"EveryMediaWikiBot/{__version__} (+https://x.example)"


def test_user_agent_with_email():
    ua = Settings(contact_url="https://x.example", contact_email="op@x.example").user_agent
    assert ua == f"EveryMediaWikiBot/{__version__} (+https://x.example; op@x.example)"


def test_email_from_config_file(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('contact_email = "file@x.example"\n')
    assert load_settings(path).contact_email == "file@x.example"


def test_environment_overrides_config_file(tmp_path, monkeypatch):
    path = tmp_path / "config.toml"
    path.write_text('contact_email = "file@x.example"\n')
    monkeypatch.setenv("EMW_CONTACT_EMAIL", " env@x.example ")
    assert load_settings(path).contact_email == "env@x.example"


def test_empty_environment_value_is_ignored(monkeypatch):
    monkeypatch.setenv("EMW_CONTACT_EMAIL", "")
    assert load_settings().contact_email is None


@pytest.mark.parametrize("bad", ["nobody", "a@b@c", "@x.example", "a@", "a b@x.example",
                                 "a@x.example)", "a@x.example\r\nX-Evil: 1", "a;b@x.example"])
def test_rejects_malformed_email(bad, monkeypatch):
    monkeypatch.setenv("EMW_CONTACT_EMAIL", bad)
    with pytest.raises(ConfigError):
        load_settings()
