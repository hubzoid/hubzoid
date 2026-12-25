"""The open-file limit is raised at start (2 sockets per chat through the edge)."""
import subprocess
import sys

import pytest

from hubzoid import oslimits

resource = pytest.importorskip("resource", reason="no RLIMIT_NOFILE (Windows)")


def _in_child(code: str, soft: int) -> str:
    """Run ``code`` in a child whose soft limit starts at ``soft``."""
    pre = (f"import resource; s, h = resource.getrlimit(resource.RLIMIT_NOFILE); "
           f"resource.setrlimit(resource.RLIMIT_NOFILE, ({soft}, h)); ")
    return subprocess.run([sys.executable, "-c", pre + code], capture_output=True, text=True, check=True).stdout


@pytest.mark.slow
def test_a_low_soft_limit_is_raised_to_the_hard_limit_or_the_target():
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    out = _in_child("from hubzoid import oslimits; print(oslimits.raise_open_files()); "
                    "print(resource.getrlimit(resource.RLIMIT_NOFILE)[0])", 256)
    before_after, now = out.split("\n")[:2]
    want = oslimits.TARGET if hard == resource.RLIM_INFINITY else min(hard, oslimits.TARGET)
    assert int(now) >= min(want, 10240) and int(now) > 256
    assert before_after.startswith("(256, ")


@pytest.mark.slow
def test_a_higher_limit_is_never_lowered():
    hard = resource.getrlimit(resource.RLIMIT_NOFILE)[1]
    if hard != resource.RLIM_INFINITY and hard < 300:
        pytest.skip("hard limit too low here")
    out = _in_child("from hubzoid import oslimits; oslimits.raise_open_files(target=200); "
                    "print(resource.getrlimit(resource.RLIMIT_NOFILE)[0])", 300)
    assert int(out) == 300


def test_the_edge_and_run_raise_it_before_they_start():
    import inspect

    from hubzoid import cli, edge

    assert "oslimits.raise_open_files()" in inspect.getsource(edge._factory)
    assert "oslimits.raise_open_files()" in inspect.getsource(cli.run)
