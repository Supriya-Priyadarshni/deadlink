import socket

import pytest

from app.ssrf import BlockedURLError, SSRFGuard, ip_is_public, validate_url_shape
from tests.helpers import FakeResolver


@pytest.mark.parametrize("ip", [
    "127.0.0.1", "127.8.8.8", "10.0.0.1", "10.255.255.255", "172.16.0.1", "172.31.255.255", "192.168.1.1",
    "169.254.169.254", "169.254.0.1", "0.0.0.0", "100.64.0.1", "224.0.0.1", "240.0.0.1", "255.255.255.255",
    "192.0.2.1", "198.51.100.7", "203.0.113.9",
    "::1", "::", "fe80::1", "fc00::1", "fd12:3456::1", "ff02::1",
    "::ffff:127.0.0.1", "::ffff:10.0.0.5", "::ffff:169.254.169.254",
    "64:ff9b::7f00:1", "2002:7f00:1::1", "not-an-ip",
])
def test_non_public_addresses_are_blocked(ip):
    assert not ip_is_public(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", "93.184.216.34", "1.1.1.1", "2606:4700:4700::1111", "2001:4860:4860::8888", "::ffff:8.8.8.8"])
def test_public_addresses_are_allowed(ip):
    assert ip_is_public(ip)


@pytest.mark.parametrize("url", ["ftp://example.com/x", "file:///etc/passwd", "gopher://example.com", "javascript:alert(1)", "//example.com", "http://", "https:///path"])
def test_bad_shapes_rejected(url):
    with pytest.raises(BlockedURLError):
        validate_url_shape(url)


def test_credentials_in_url_rejected():
    with pytest.raises(BlockedURLError, match="credentials"):
        validate_url_shape("http://user:pw@example.com/")


async def test_hostname_resolving_to_private_is_blocked():
    guard = SSRFGuard(resolver=FakeResolver({"intranet.example.com": ["10.1.2.3"]}))
    with pytest.raises(BlockedURLError, match="non-public"):
        await guard.resolve("http://intranet.example.com/admin")


async def test_one_private_record_among_public_ones_blocks_the_host():
    guard = SSRFGuard(resolver=FakeResolver({"mixed.example.com": ["93.184.216.34", "127.0.0.1"]}))
    with pytest.raises(BlockedURLError):
        await guard.resolve("https://mixed.example.com/")


async def test_ipv4_is_preferred_and_public_host_is_allowed():
    guard = SSRFGuard(resolver=FakeResolver({"dual.example.com": ["2606:4700:4700::1111", "93.184.216.34"]}))
    u, ips = await guard.resolve("https://dual.example.com/a")
    assert ips == ["93.184.216.34", "2606:4700:4700::1111"] and u.host == "dual.example.com"


@pytest.mark.parametrize("url", [
    "http://localhost/", "http://127.0.0.1/", "http://[::1]/", "http://169.254.169.254/latest/meta-data/",
    "http://10.0.0.1:8080/", "http://192.168.0.1/", "http://0.0.0.0/",
    "http://2130706433/",            # 127.0.0.1 as a decimal integer
    "http://0x7f000001/",            # ... as hex
    "http://127.1/",                 # ... shortened
    "http://017700000001/",          # ... as octal
])
async def test_real_resolver_blocks_loopback_and_obfuscated_forms(url):
    guard = SSRFGuard()                                   # system resolver, no network needed for these
    with pytest.raises((BlockedURLError, socket.gaierror)):
        await guard.resolve(url)


async def test_allow_private_is_an_explicit_opt_in():
    guard = SSRFGuard(allow_private=True)
    u, ips = await guard.resolve("http://127.0.0.1:8080/")
    assert ips == ["127.0.0.1"]


async def test_dns_failure_propagates_as_gaierror_not_as_a_block():
    guard = SSRFGuard(resolver=FakeResolver(fail={"nope.example.com"}))
    with pytest.raises(socket.gaierror):
        await guard.resolve("http://nope.example.com/")
