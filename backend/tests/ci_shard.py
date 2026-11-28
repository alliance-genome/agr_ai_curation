"""Opt-in CI plugin that partitions the cases selected by pytest."""

import hashlib

import pytest


def parse_shard(value: str) -> tuple[int, int]:
    parts = value.split("/")
    if len(parts) != 2 or not all(part.isascii() and part.isdecimal() for part in parts):
        raise pytest.UsageError("--ci-shard requires INDEX/TOTAL")
    index, total = map(int, parts)
    if not 1 <= index <= total:
        raise pytest.UsageError("--ci-shard requires 1 <= INDEX <= TOTAL")
    return index, total


def pytest_addoption(parser):
    parser.addoption("--ci-shard", type=parse_shard, required=True, help="CI shard INDEX/TOTAL")


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config, items):
    index, total = config.getoption("--ci-shard")
    selected, deselected = [], []
    for item in items:
        digest = hashlib.sha256(item.nodeid.encode()).digest()
        owner = int.from_bytes(digest[:4], "big") % total + 1
        if owner == index:
            selected.append(item)
        else:
            deselected.append(item)
    config.hook.pytest_deselected(items=deselected)
    items[:] = selected
