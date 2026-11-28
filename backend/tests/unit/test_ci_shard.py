"""Exercise CI sharding through pytest's normal collection and selection hooks."""

from collections import Counter

import pytest

from tests.ci_shard import parse_shard

pytest_plugins = ["pytester"]


@pytest.mark.parametrize("value", ["0/2", "3/2", "1/0", "1", "a/2", "1/2/3"])
def test_invalid_shard(value):
    with pytest.raises(pytest.UsageError):
        parse_shard(value)


def test_shards_partition_selected_nodeids(pytester):
    pytester.makepyfile(
        test_cases="""
            import pytest

            @pytest.mark.parametrize("value", range(24))
            def test_value(value):
                pass

            class TestGroup:
                def test_method(self):
                    pass
        """,
        test_more="def test_value(): pass",
        test_ignored="def test_ignored(): pass",
    )

    def collect(*args):
        result = pytester.runpytest_subprocess(
            "--collect-only", "-q", "-o", "addopts=", "--ignore=test_ignored.py", *args
        )
        assert result.ret == 0
        return [line for line in result.stdout.lines if "::" in line]

    baseline = collect()
    assert len(baseline) == 26
    shards = [
        collect("-p", "tests.ci_shard", f"--ci-shard={index}/3")
        for index in range(1, 4)
    ]
    assert all(shards)
    assert Counter(case for shard in shards for case in shard) == Counter(baseline)
    reordered = collect("-p", "tests.ci_shard", "--ci-shard=1/3", "test_more.py", "test_cases.py")
    assert sorted(reordered) == sorted(shards[0])
