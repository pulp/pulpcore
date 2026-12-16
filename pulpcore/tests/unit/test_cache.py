from time import sleep

import pytest

import pulpcore.app.redis_connection
from pulpcore.cache import AsyncCache, Cache


@pytest.fixture
def pulp_redisdb(settings, redisdb, monkeypatch):
    monkeypatch.setattr(pulpcore.app.redis_connection, "_conn", None)
    monkeypatch.setattr(pulpcore.app.redis_connection, "_a_conn", None)
    settings.CACHE_ENABLED = True
    settings.REDIS_URL = "unix://" + redisdb.get_connection_kwargs()["path"]
    return redisdb


def test_basic_set_get(pulp_redisdb):
    """Tests setting value, then getting it"""
    cache = Cache()
    cache.set("key", "hello")
    ret = cache.get("key")
    assert ret == b"hello"
    cache.set("key", "there")
    ret = cache.get("key")
    assert ret == b"there"


def test_basic_exists(pulp_redisdb):
    """Tests that keys already set exist"""
    cache = Cache()
    cache.set("key", "hello")
    assert cache.exists("key")
    assert not cache.exists("absent")


def test_basic_delete(pulp_redisdb):
    """Tests deleting value"""
    cache = Cache()
    cache.set("key", "hello")
    assert cache.exists("key")
    cache.delete("key")
    ret = cache.get("key")
    assert ret is None


def test_basic_expires(pulp_redisdb):
    """Tests setting values with expiration times"""
    cache = Cache()
    cache.set("key", "hi", expires=2)
    ret = cache.get("key")
    assert ret == b"hi"
    sleep(3)
    ret = cache.get("key")
    assert ret is None


def test_group_with_base_key(pulp_redisdb):
    """Tests grouping multiple key-values under one base-key"""
    cache = Cache()
    tuples = [
        ("key1", "hi", "base1"),
        ("key2", "friends", "base1"),
        ("key1", "hola", "base2"),
        ("key2", "amigos", "base2"),
    ]
    for key, value, base_key in tuples:
        cache.set(key, value, base_key=base_key)
    for key, value, base_key in tuples:
        assert value.encode() == cache.get(key, base_key=base_key)

    dict1 = {a.encode(): b.encode() for a, b, _ in tuples[:2]}
    dict2 = {a.encode(): b.encode() for a, b, _ in tuples[2:]}
    assert cache.get(None, base_key="base1") == dict1
    assert cache.get(None, base_key="base2") == dict2
    assert cache.exists(base_key="base1")
    assert cache.exists(base_key="base2")
    assert cache.exists(base_key=["base1", "base2"]) == 2


def test_delete_base_key(pulp_redisdb):
    """Tests deleting multiple key-values under one base-key"""
    cache = Cache()
    cache.delete(base_key="base1")
    assert not cache.exists("key1", base_key="base1")
    assert not cache.exists("key2", base_key="base1")
    assert not cache.exists(base_key="base1")

    cache.set("key1", "hi", base_key="base1")
    assert cache.exists("key1", base_key="base1")
    # multi delete
    cache.delete(base_key=["base1", "base2"])
    assert cache.exists(base_key=["base1", "base2"]) == 0


def test_clear(pulp_redisdb):
    """Tests clearing the cache"""
    cache = Cache()
    tuples = [
        ("key", "hi", None),
        ("key1", "there", None),
        ("key", "hey", "base"),
        ("key1", "now", "base"),
    ]
    for key, value, base_key in tuples:
        cache.set(key, value, base_key=base_key)
    cache.redis.flushdb()
    for key, _, base_key in tuples:
        assert not cache.exists(key, base_key=base_key)


def test_delete_key_list(pulp_redisdb):
    """Tests deleting multiple specific fields from a single hash without dropping the hash."""
    cache = Cache()
    cache.set("k1", "v1", base_key="base1")
    cache.set("k2", "v2", base_key="base1")
    cache.set("k3", "v3", base_key="base1")

    deleted = cache.delete(["k1", "k2"], base_key="base1")
    assert deleted == 2
    assert not cache.exists("k1", base_key="base1")
    assert not cache.exists("k2", base_key="base1")
    assert cache.get("k3", base_key="base1") == b"v3"


def test_delete_empty_key_does_not_flush_hash(pulp_redisdb):
    """Passing an empty key collection or empty string must not delete the entire hash."""
    cache = Cache()
    cache.set("k1", "v1", base_key="base1")

    assert cache.delete([], base_key="base1") == 0
    assert cache.delete("", base_key="base1") == 0
    assert cache.get("k1", base_key="base1") == b"v1"


@pytest.mark.asyncio
async def test_async_delete_key_list_and_empty_key(pulp_redisdb):
    """Tests async per-field list deletion and empty key handling."""
    cache = AsyncCache()
    await cache.set("k1", "v1", base_key="base1")
    await cache.set("k2", "v2", base_key="base1")
    await cache.set("keep", "vk", base_key="base1")

    assert await cache.delete([], base_key="base1") == 0
    assert await cache.delete("", base_key="base1") == 0
    assert await cache.delete(["k1", "k2"], base_key="base1") == 2
    assert not await cache.exists("k1", base_key="base1")
    assert not await cache.exists("k2", base_key="base1")
    assert await cache.get("keep", base_key="base1") == b"vk"
