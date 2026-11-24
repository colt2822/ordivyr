import json, threading, time, urllib.request
from ordivyr import agentloop as AL, replay as RP, runner as RUN, durable_worker as DW


def test_spin_cycle_detects_alternation_not_progress():
    a, b = ("read", "x", 1), ("edit", "y", 2)
    assert AL._spin_cycle([a, b] * 3) and not AL._spin_cycle([a, b] * 2)
    assert not AL._spin_cycle([a, b, a, b, a, ("edit", "y", 3)])
    assert AL._spin_cycle([a, b, ("t", "z", 9)] * 3)


def test_manifest_prunes_dependency_dirs(tmp_path):
    (tmp_path / "a.py").write_text("1"); (tmp_path / "node_modules").mkdir(); (tmp_path / "node_modules" / "x.js").write_text("2"); (tmp_path / ".git").mkdir(); (tmp_path / ".git" / "h").write_text("3"); (tmp_path / "pkg").mkdir(); (tmp_path / "pkg" / "b.py").write_text("4")
    assert sorted(DW.manifest(tmp_path)) == ["a.py", "pkg/b.py"]


def _board():
    from ordivyr import core
    b = core.new_board("T")
    for n in ("A", "B"): b["agents"].append(core.new_agent(0, 0, n, id=n.lower()))
    b["edges"].append({"id": "a-b", "from": "a", "to": "b", "kind": "delegate"}); return b


def test_replay_matches_recording_and_flags_changes(tmp_path):
    board = _board(); first = RUN.Runner(board, "m").run()
    res, diff = RP.replay(board, first); assert res["status"] == first["status"] and diff == []
    tampered = json.loads(json.dumps(first)); tampered["agents"]["a"]["status"] = "failed"; tampered["agents"]["a"]["output"] = "boom"
    res, diff = RP.replay(board, tampered); assert res["agents"]["a"]["status"] == "failed" and res["agents"]["b"]["status"] == "blocked"
