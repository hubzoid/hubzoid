"""A second copy of an agent waiting for the workflow owner (a deploy overlap)
leaves the hub's shared workflow health to the owner: the edge's monitor must
not see the owner's working engine as stopped."""
import asyncio

from hubzoid.workflows import boot
from hubzoid.workflows.ownership import OwnerBusy


def test_a_copy_waiting_for_the_owner_writes_nothing_to_the_shared_health(tmp_path, monkeypatch):
    writes = []

    class _Store:
        def set_runtime_health(self, hub, **values):
            writes.append(values)

    class _Busy:
        def __init__(self, *a, **k):
            pass

        def prepare(self):
            raise OwnerBusy("This hub already has a workflow engine owner")

    from hubzoid import access
    from hubzoid.workflows import events, identity

    monkeypatch.setattr(access, "store_for", lambda _: _Store())
    monkeypatch.setattr(identity, "record", lambda *a, **k: None)
    monkeypatch.setattr(events, "declarations", lambda _: [])
    monkeypatch.setattr(boot, "schedules_enabled", lambda *a: True)
    monkeypatch.setattr(boot, "markdown_work", lambda *a: False)
    monkeypatch.setattr(boot, "Dispatcher", _Busy)
    disp, busy = asyncio.run(boot._start_engine(tmp_path / "desk", "desk"))
    assert (disp, busy) == (None, True)
    assert not any(w.get("error") for w in writes), writes
