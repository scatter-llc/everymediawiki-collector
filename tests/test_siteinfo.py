"""siteinfo parsing and API discovery, on real Wikipedia responses (tests/fixtures/siteinfo)."""

import copy
import json
from pathlib import Path

import pytest

from everymediawiki.discovery import edituri_api_url, guessed_api_urls
from everymediawiki.siteinfo import NotMediaWiki, api_error, db_version, mw_version, parse_siteinfo, parse_smwinfo

FIX = Path(__file__).parent / "fixtures" / "siteinfo"


def body(name):
    return json.loads((FIX / f"{name}.json").read_text())["body"]


def test_parse_real_english_wikipedia():
    info = parse_siteinfo(body("en.wikipedia.org"))
    f = info.facts
    assert f["mw_version"] == "1.48.0-wmf.7"
    assert f["generator"] == "MediaWiki 1.48.0-wmf.7"
    assert (f["php_version"], f["db_type"], f["lang"]) == ("8.5.13", "mysql", "en")
    assert f["db_version"] == "10.11 (MariaDB)"
    assert (f["server"], f["script_path"], f["article_path"]) == ("//en.wikipedia.org", "/w", "/wiki/$1")
    assert f["sitename"] == "Wikipedia" and f["readonly"] is False
    assert f["default_skin"] == "vector-2022" and "vector-2022" in f["skins"]
    assert f["namespaces"]["0"]["content"] is True and f["namespaces"]["-1"]["canonical"] == "Special"
    assert f["interwikimap"]["c"] == "https://commons.wikimedia.org/wiki/$1"
    # values that change on every request or deployment are not facts
    assert not {"time", "max-page-id", "git-hash", "git-branch"} & set(f)
    assert info.location_url == "https://en.wikipedia.org/w/api.php"

    kinds = {}
    for c in info.components:
        kinds[c.kind] = kinds.get(c.kind, 0) + 1
    assert kinds == {"extension": 135, "skin": 6, "library": 140}
    tiff = next(c for c in info.components if c.name == "PagedTiffHandler")
    assert (tiff.kind, tiff.version, tiff.url) == ("extension", None, "https://www.mediawiki.org/wiki/Extension:PagedTiffHandler")
    qr = next(c for c in info.components if c.name == "bacon/bacon-qr-code")
    assert (qr.kind, qr.version) == ("library", "3.1.1")
    assert info.statistics["pages"] == 66637505 and info.statistics["active_users"] == 249509
    assert "cirrussearch-article-words" not in info.statistics
    assert info.has_smw is False


def test_same_wiki_parses_the_same_twice():
    a, b = body("aa.wikipedia.org"), body("aa.wikipedia.org")
    b["query"]["general"]["time"] = "2030-01-01T00:00:00Z"
    b["query"]["general"]["max-page-id"] = 999999
    assert parse_siteinfo(a).facts == parse_siteinfo(b).facts


def test_versions_smw_and_readonly():
    b = copy.deepcopy(body("aa.wikipedia.org"))
    q = b["query"]
    q["extensions"].append({"type": "semantic", "name": "Semantic MediaWiki", "version": "5.1.0",
                            "url": "https://www.semantic-mediawiki.org"})
    q["extensions"].append({"type": "other", "name": "Numeric", "version": 2})
    q["general"]["readonly"] = True
    q["general"]["readonlyreason"] = "Maintenance"
    info = parse_siteinfo(b)
    assert info.has_smw
    smw = next(c for c in info.components if c.name == "Semantic MediaWiki")
    assert smw.version == "5.1.0"
    assert next(c for c in info.components if c.name == "Numeric").version == "2"
    assert (info.facts["readonly"], info.facts["readonly_reason"]) == (True, "Maintenance")


def test_formatversion_1_flags_and_server_with_scheme():
    b = {"query": {"general": {"generator": "MediaWiki 1.39.5", "server": "http://old.example.net",
                               "scriptpath": "", "readonly": ""},
                   "skins": [{"code": "monobook", "*": "MonoBook", "default": ""}, {"code": "x", "unusable": ""}],
                   "statistics": {"pages": "12", "edits": 30}}}
    info = parse_siteinfo(b)
    assert info.facts["readonly"] is True
    assert info.facts["skins"] == ["monobook"] and info.facts["default_skin"] == "monobook"
    assert info.statistics == {"pages": 12, "edits": 30}
    assert info.location_url == "http://old.example.net/api.php"


@pytest.mark.parametrize("bad", [None, [], {}, {"query": {}}, {"query": {"general": {"generator": "DokuWiki"}}}])
def test_not_mediawiki(bad):
    with pytest.raises(NotMediaWiki):
        parse_siteinfo(bad)


def test_helpers():
    assert mw_version("MediaWiki 1.43.0") == "1.43.0"
    assert mw_version("MediaWiki 1.44.0-alpha (abc)") == "1.44.0-alpha"
    assert mw_version("Something") is None
    assert api_error({"error": {"code": "readapidenied"}}) == "readapidenied"
    assert api_error({"query": {}}) is None
    assert parse_smwinfo({"info": {"propcount": 5, "formatcount": {"table": 2}}}) == {"propcount": 5, "formatcount": {"table": 2}}
    assert parse_smwinfo({"error": {"code": "badvalue"}}) is None


def test_edituri_on_real_home_page():
    html = (FIX / "aa.wikipedia.org-home.html").read_text()
    assert edituri_api_url(html, "https://aa.wikipedia.org/wiki/Main_Page") == "https://aa.wikipedia.org/w/api.php"


@pytest.mark.parametrize(
    ("html", "page", "expected"),
    [
        ('<link rel="EditURI" type="application/rsd+xml" href="/mw/api.php?action=rsd">', "http://x.org/wiki/A", "http://x.org/mw/api.php"),
        ("<LINK REL='edituri' HREF='https://y.org/api.php?action=rsd'/>", "https://x.org/", "https://y.org/api.php"),
        ('<link rel="stylesheet" href="/a.css">', "https://x.org/", None),
        ('<link rel="EditURI" href="/xmlrpc.php?rsd">', "https://wordpress.example/", None),
        ('<link rel="EditURI" href="javascript:alert(1)//api.php">', "https://x.org/", None),
        ("", "https://x.org/", None),
    ],
)
def test_edituri(html, page, expected):
    assert edituri_api_url(html, page) == expected


def test_guessed_api_urls():
    assert guessed_api_urls("https://x.org/es/") == ["https://x.org/es/w/api.php", "https://x.org/es/api.php"]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("10.11.16-MariaDB-log", "10.11 (MariaDB)"), ("10.11.18-MariaDB-log", "10.11 (MariaDB)"),
     ("8.0.36-0ubuntu0.22.04.1", "8.0"), ("16.2 (Debian 16.2-1.pgdg120+2)", "16.2"), ("3.45.1", "3.45"),
     ("unknown", "unknown"), (None, None), ("", None)],
)
def test_db_version(raw, expected):
    assert db_version(raw) == expected
