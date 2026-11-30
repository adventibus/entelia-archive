from __future__ import annotations

import pytest
import quickstart
from support import committed, events

from entelia import ApiError
from entelia.testing import engine_available

pytestmark = pytest.mark.skipif(not engine_available(), reason="build the engine first")


async def test_quickstart(tmp_path):
    assert await quickstart.main(str(tmp_path / "state"), scale=10) == {"total": 100}
    # run again on the same folder: the run is already done and is read back
    assert await quickstart.main(str(tmp_path / "state"), scale=99) == {"total": 100}


async def test_the_quickstart_timeline(tmp_path):
    from entelia.testing import runtime

    async with runtime(tmp_path, agents=[quickstart.Add, quickstart.Total], effects=[quickstart.add]) as rt:
        run = await rt.start("quickstart:total", run="q1")
        await rt.wait(run)
        [task] = await rt.tasks()
        await rt.answer(run, task["id"], 2)
        with pytest.raises(ApiError) as second:  # a task is answered once
            await rt.answer(run, task["id"], 3)
        assert second.value.status == 409
        assert await rt.result(run) == {"total": 20}
        kinds = [e["kind"] for e in await events(rt.client, run) if e["detail"].get("agent") == run]
        assert kinds.count("step.pending") >= 1  # gather ran before its children ended, and waited
        assert await committed(rt.client, run) == [
            ("split", "spawn", "gather"), ("gather", "join", "scale"),
            ("scale", "emit", "multiply"), ("multiply", "finish", "multiply"),
        ]  # fmt: skip
