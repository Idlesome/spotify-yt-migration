"""jobs.step: fine-grained progress line, and import_all routing into it."""
from __future__ import annotations

import time

from app.services import jobs, overview
from tests.fakes import FakeSpotify, FakeYT, make_conn, sp_track, yt_track


def _wait(job_id):
    for _ in range(500):
        j = jobs.get_job(job_id)
        if j.status != "running":
            return j
        time.sleep(0.01)
    raise AssertionError("job did not finish")


def test_step_noop_outside_job():
    jobs.step("nothing", 1, 2)  # must not raise


def test_step_updates_only_step_of_current_job():
    other = jobs.run_job("t.other", lambda report: report(1, 2, "other msg"), exclusive=False)
    _wait(other)

    def fn(report):
        report(3, 9, "batch")
        jobs.step("fine", 1, 4)
        return None

    jid = jobs.run_job("t.step", fn, exclusive=False)
    j = _wait(jid)
    p = j.progress
    assert (p["done"], p["total"], p["message"]) == (3, 9, "batch")
    assert p["step"]["message"] == "fine" and (p["step"]["done"], p["step"]["total"]) == (1, 4)
    assert p["step"]["at"]
    assert "step" not in jobs.get_job(other).progress


def test_import_all_emits_steps_and_keeps_batch_message(monkeypatch):
    sp, yt = FakeSpotify(), FakeYT()
    sp.add_playlist("NEW1", "New One", [sp_track("s1", "Alpha")])
    yt.search_results["Alpha Artist"] = [yt_track("vA", "Alpha")]
    steps, batch = [], []
    real = jobs.step
    monkeypatch.setattr(jobs, "step", lambda m, d=None, t=None: (steps.append(m), real(m, d, t)))

    def fn(report):
        conn = make_conn()  # sqlite connections are thread-bound
        def rep(d, t, m=""):
            batch.append(m)
            report(d, t, m)
        return overview.import_all(sp, yt, conn, rep)

    j = _wait(jobs.run_job("t.all", fn, exclusive=False))
    assert j.status == "done", j.error
    assert batch == ["Importing New One (1/1)"]  # inner phases never touch the batch message
    assert j.progress["message"] == "Importing New One (1/1)"
    joined = "\n".join(steps)
    assert "Fetching Spotify playlist" in joined
    assert "Matching 1/1: Alpha" in joined
    assert "Creating YouTube Music playlist" in joined
    assert j.progress["step"]["message"]
