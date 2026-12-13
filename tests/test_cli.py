"""The command line: how it builds its clients."""

from everymediawiki.config import Settings


def test_source_clients_back_off_from_their_own_interval():
    from everymediawiki.cli import SOURCE_RETRIES, _client

    settings = Settings(source_request_interval=1.0, source_request_intervals={"wikiapiary": 10.0})
    slow, fast = _client(settings, "wikiapiary"), _client(settings, "miraheze")
    try:
        assert (slow.min_interval, slow.backoff_base, slow.max_retries) == (10.0, 10.0, SOURCE_RETRIES)
        assert fast.backoff_base == 2.0
        assert slow._backoff(SOURCE_RETRIES - 1, None) == slow.max_backoff  # the cap, well before the last try
    finally:
        slow.close()
        fast.close()
