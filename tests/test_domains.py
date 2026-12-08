import pytest

from everymediawiki.domains import (
    Domain,
    InvalidDomain,
    domain_key,
    host_from_url,
    locate,
    normalize,
    path_prefix,
)


@pytest.mark.parametrize(
    ("value", "literal", "key"),
    [
        # plain hosts and URLs
        ("example.org", "example.org", "example.org"),
        ("https://example.org/w/api.php", "example.org", "example.org"),
        ("http://example.org", "example.org", "example.org"),
        ("//example.org/wiki/Main_Page", "example.org", "example.org"),
        ("example.org/wiki/Main_Page", "example.org", "example.org"),
        ("  https://example.org/  ", "example.org", "example.org"),
        # case, ports, user info, trailing dot
        ("HTTPS://Wiki.Example.ORG/w/api.php", "wiki.example.org", "wiki.example.org"),
        ("https://example.org:8080/w/api.php", "example.org", "example.org"),
        ("example.org:443", "example.org", "example.org"),
        ("https://user:pass@example.org/", "example.org", "example.org"),
        ("example.org.", "example.org", "example.org"),
        # www. is kept in the literal and stripped once from the key
        ("https://www.example.org/", "www.example.org", "example.org"),
        ("WWW.Example.org", "www.example.org", "example.org"),
        ("www.www.example.org", "www.www.example.org", "www.example.org"),
        ("www.example", "www.example", "www.example"),
        ("www2.example.org", "www2.example.org", "www2.example.org"),
        ("wwwexample.org", "wwwexample.org", "wwwexample.org"),
        ("en.www.example.org", "en.www.example.org", "en.www.example.org"),
        # internationalized names become punycode
        ("https://bücher.example/wiki", "xn--bcher-kva.example", "xn--bcher-kva.example"),
        ("BÜCHER.example", "xn--bcher-kva.example", "xn--bcher-kva.example"),
        ("www.bücher.example", "www.xn--bcher-kva.example", "xn--bcher-kva.example"),
        ("xn--bcher-kva.example", "xn--bcher-kva.example", "xn--bcher-kva.example"),
        ("https://维基百科.中国/", "xn--3js032e7ich4g.xn--fiqs8s", "xn--3js032e7ich4g.xn--fiqs8s"),
        ("例え。テスト", "xn--r8jz45g.xn--zckzah", "xn--r8jz45g.xn--zckzah"),
        # odd but real hosts
        ("my_wiki.example.org", "my_wiki.example.org", "my_wiki.example.org"),
        ("localhost", "localhost", "localhost"),
        # IP addresses are kept as is, never www-stripped
        ("http://192.0.2.10/wiki/api.php", "192.0.2.10", "192.0.2.10"),
        ("http://[2001:DB8::1]:8080/w/api.php", "2001:db8::1", "2001:db8::1"),
    ],
)
def test_normalize(value, literal, key):
    assert normalize(value) == Domain(literal=literal, key=key)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "   ",
        "https://",
        "https:///w/api.php",
        "intranet",  # single label
        "exa mple.org",
        "-example.org",
        "example-.org",
        "ex..ample.org",
        "a" * 64 + ".org",
        ".".join(["a" * 60] * 5),  # longer than 253
        "http://[::1",  # unbalanced bracket
    ],
)
def test_normalize_rejects(value):
    with pytest.raises(InvalidDomain):
        normalize(value)


def test_normalize_rejects_non_string():
    with pytest.raises(InvalidDomain):
        normalize(None)  # type: ignore[arg-type]


def test_key_is_idempotent():
    for value in ("www.example.org", "https://WWW.Bücher.example:81/x", "en.wikipedia.org"):
        d = normalize(value)
        assert normalize(d.literal) == d
        assert domain_key(d.key) == d.key or d.key.startswith("www.")


def test_host_from_url_keeps_raw_host():
    assert host_from_url("https://Example.org:8080/x") == "example.org"


@pytest.mark.parametrize(
    ("url", "prefix"),
    [
        # single wiki at the host root: API, script and article URLs agree
        ("https://en.wikipedia.org", ""),
        ("https://en.wikipedia.org/", ""),
        ("https://en.wikipedia.org/w/api.php", ""),
        ("https://en.wikipedia.org/w/index.php?title=Main_Page", ""),
        ("https://en.wikipedia.org/wiki/Main_Page", ""),
        ("https://en.wikipedia.org/wiki/", ""),
        ("https://example.org/api.php", ""),
        ("https://example.org/index.php/Main_Page", ""),
        ("https://example.org/mw/api.php", ""),
        ("https://example.org/mediawiki/api.php", ""),
        ("https://example.org/wiki/api.php", ""),
        ("https://example.org/wiki", ""),
        ("/w", ""),  # a siteinfo scriptpath
        ("", ""),
        ("example.org", ""),
        # Fandom language wikis
        ("https://x.fandom.com/es", "/es"),
        ("https://x.fandom.com/es/", "/es"),
        ("https://x.fandom.com/es/api.php", "/es"),
        ("https://x.fandom.com/es/wiki/Página_principal", "/es"),
        ("https://x.fandom.com/zh-tw/wiki/Main_Page", "/zh-tw"),
        ("/es", "/es"),  # Fandom scriptpath
        # farms with a directory per wiki
        ("https://example.org/wiki1/w/api.php", "/wiki1"),
        ("https://example.org/wiki1/index.php?title=X", "/wiki1"),
        ("https://example.org/Wiki1/wiki/Main_Page", "/wiki1"),
        ("https://example.org/farm/a/w/api.php", "/farm/a"),
        ("https://example.org/%7Euser/w/api.php", "/~user"),
        ("https://example.org//double//w/api.php", "/double"),
        # ignored parts
        ("https://example.org/es/api.php?action=query#x", "/es"),
        ("https://example.org:8080/es/api.php", "/es"),
        # documented limitation: root short URLs look like a prefix
        ("https://example.org/Main_Page", "/main_page"),
    ],
)
def test_path_prefix(url, prefix):
    assert path_prefix(url) == prefix


def test_locate_separates_wikis_on_one_host():
    en = locate("https://x.fandom.com/api.php")
    es = locate("https://www.x.fandom.com/es/wiki/Inicio")
    assert en.key == ("x.fandom.com", "")
    assert es.key == ("x.fandom.com", "/es")
    assert es.domain.literal == "www.x.fandom.com"
    assert locate("https://x.fandom.com/es/api.php").key == es.key


def test_locate_matches_api_and_site_urls_of_one_wiki():
    urls = [
        "https://www.example.org/w/api.php",
        "https://example.org/wiki/Main_Page",
        "http://EXAMPLE.org",
        "example.org/w/index.php?title=Special:Version",
    ]
    assert {locate(u).key for u in urls} == {("example.org", "")}
