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


def test_source_intervals_default_slows_only_wikiapiary():
    s = Settings()
    assert s.source_interval("wikiapiary") == 10.0
    assert s.source_interval("miraheze") == s.source_request_interval == 1.0


def test_source_intervals_from_config_merge_over_defaults(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("source_request_interval = 2.0\n\n[source_request_intervals]\nmiraheze = 5\n")
    s = load_settings(path)
    assert s.source_interval("miraheze") == 5.0
    assert s.source_interval("wikiapiary") == 10.0  # built-in default kept
    assert s.source_interval("wikimedia") == 2.0

    path.write_text("[source_request_intervals]\nwikiapiary = 30.0\n")
    assert load_settings(path).source_interval("wikiapiary") == 30.0


@pytest.mark.parametrize("table, match", [
    ("[source_request_intervals]\nnosuchsource = 3\n", "Unknown source"),
    ("[source_request_intervals]\nwikiapiary = -1\n", "seconds >= 0"),
    ("[source_request_intervals]\nwikiapiary = \"slow\"\n", "seconds >= 0"),
    ("source_request_intervals = 5\n", "must be a table"),
])
def test_source_intervals_rejects_bad_config(tmp_path, table, match):
    path = tmp_path / "config.toml"
    path.write_text(table)
    with pytest.raises(ConfigError, match=match):
        load_settings(path)


def test_each_source_gets_a_client_at_its_own_pace():
    from everymediawiki.cli import _client

    s = Settings(source_request_intervals={"wikiapiary": 30.0})
    with _client(s, "wikiapiary") as slow, _client(s, "miraheze") as fast:
        assert (slow.min_interval, fast.min_interval) == (30.0, 1.0)


def test_nothing_is_excluded_by_default():
    assert (Settings().exclude_sources, Settings().exclude_domains) == ((), ())


def test_farm_claims_fit_in_half_the_lease():
    assert Settings().farm_claim_limit() == 900  # 120 min / 2 at 4 requests of 1 s
    assert Settings(host_interval=2.0).farm_claim_limit() == 450
    assert Settings(host_interval=0.0).farm_claim_limit() is None  # unpaced: no reason to cap
    assert Settings(farm_pending=50).farm_claim_limit() == 50


@pytest.mark.parametrize("bad", [0, -1, 2.5, True])
def test_farm_pending_must_be_a_positive_whole_number(bad):
    with pytest.raises(ConfigError, match="farm_pending"):
        Settings(farm_pending=bad)
