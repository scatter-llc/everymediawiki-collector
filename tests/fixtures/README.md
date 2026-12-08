# Test fixtures

Each directory holds pages in the format written by `emw sources capture`:
`{"source", "fetched_at", "cursor", "next_cursor", "body"}`, where `body` is the
raw response. `emw sources sync --from-dir tests/fixtures` loads them all.

| Source | Origin |
|---|---|
| `wikimedia/` | **Real**: `meta.wikimedia.org` sitematrix, 2026-12-08, trimmed to a few entries |
| `wikiapiary/`, `miraheze/`, `wikibase-world/`, `wikibase-cloud/` | **Synthetic**: shaped from each source's code and documentation (see the reader modules' docstrings), because those hosts were unreachable when the readers were written. Replace with real captures. |

To record real pages:

```bash
emw sources capture --out tests/fixtures --max-pages 2 wikiapiary miraheze wikibase-world wikibase-cloud
```

Then trim large bodies and update the expected values in `tests/test_sources.py`.
