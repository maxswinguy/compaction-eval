"""Free tests for paired copies (pair, run --pair, pair-report). No model is called.

Run: python3 tests/test_pairs.py   (exit 0 when every check passes)
"""
import importlib.util
import json
import sys
import tempfile
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "compaction_eval.py"
spec = importlib.util.spec_from_file_location("ce", SCRIPT)
ce = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ce)

FAILS = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


def write_lines(path, recs):
    path.write_text("".join(json.dumps(r) + "\n" for r in recs))


tmp = Path(tempfile.mkdtemp())

# 1. The shared-history check: two copies of the same records under different session ids hash the same;
#    one changed record, or one record fewer, breaks it.
base = [{"type": "user", "uuid": "u1", "sessionId": "S", "message": {"content": "hello"}},
        {"type": "assistant", "uuid": "a1", "sessionId": "S", "message": {"content": "hi"}}]
a, b, c = tmp / "a.jsonl", tmp / "b.jsonl", tmp / "c.jsonl"
write_lines(a, [dict(r, sessionId="AAA") for r in base] + [{"type": "system", "subtype": "compact_boundary"}])
write_lines(b, [dict(r, sessionId="BBB") for r in base] + [{"type": "system", "subtype": "x"}])
changed = [dict(r, sessionId="CCC") for r in base]
changed[1] = dict(changed[1], message={"content": "hi!"})
write_lines(c, changed)
ha, hb, hc = (ce.prefix_hash(p, 2) for p in (a, b, c))
check("same history under two session ids hashes the same", ha == hb, f"{ha} vs {hb}")
check("a changed record changes the hash", ha != hc)
try:
    ce.prefix_hash(c, 5)
    check("asking for more lines than the file holds is refused", False)
except SystemExit:
    check("asking for more lines than the file holds is refused", True)

# 2. A fair self-test on one arm counts for its twin; one on an arm of another pair does not.
pair = {"id": "P1", "arms": {"A": {"session_id": "AAA", "boundary_line": 10},
                             "B": {"session_id": "BBB", "boundary_line": 10}}}
fair = {"label": "planted", "self_test_passed": True, "kept_messages": 2, "retention_pct": 0.0}
lines = [dict(fair, session_id="AAA", boundary_line=10, run_dir="/r/selftestA", pair={"id": "P1", "arm": "A"}),
         dict(fair, session_id="ZZZ", boundary_line=10, run_dir="/r/other", pair={"id": "P2", "arm": "A"})]
got = ce.pair_passes(lines, 10, pair)
check("twin's fair self-test validates the pair", [x["run_dir"] for x in got] == ["/r/selftestA"],
      str([x["run_dir"] for x in got]))
check("a self-test on another pair does not", all(x["pair"]["id"] == "P1" for x in got))
failed = [dict(lines[0], self_test_passed=False)]
check("a failed self-test validates nothing", ce.pair_passes(failed, 10, pair) == [])
wrong_line = [dict(lines[0], boundary_line=99)]
check("a self-test on another compaction of the arm does not count", ce.pair_passes(wrong_line, 10, pair) == [])

# 3. Paired arms stay out of the overview: they are an experiment on copies, not compactions that happened.
cfg = dict(ce.DEFAULTS)
real_pass = dict(fair, session_id="RRR", boundary_line=5, run_dir="/r/st")
real = {"label": "real", "session_id": "RRR", "boundary_line": 5, "run_dir": "/r/real", "validated_by": "/r/st"}
paired = {"label": "real", "session_id": "AAA", "boundary_line": 10, "run_dir": "/r/pa",
          "pair": {"id": "P1", "arm": "A"}}
orig_root = ce.run_root
ce.run_root = lambda d: {"/r/real": "/r/st", "/r/st": "/r/st", "/r/pa": "/r/selftestA"}.get(d, d)
orig_name = ce.plain_name
ce.plain_name = lambda sid: sid
try:
    rows, left = ce.overview_rows([real_pass, real, lines[0], paired], cfg)
finally:
    ce.run_root, ce.plain_name = orig_root, orig_name
check("overview keeps the real compaction", [r["sid"] for r in rows] == ["RRR"], str([r["sid"] for r in rows]))
check("overview names the pair as left out", any("P1" in w or "paired" in why for w, why in left), str(left))

# 4. Item-by-item comparison of the two arms on the same questions.
items_a = [{"id": "i1", "status": "scored", "summary": "lost", "severity": 2, "question": "Q1", "category": "ruling"},
           {"id": "i2", "status": "scored", "summary": "kept", "severity": 1, "question": "Q2", "category": "fact"},
           {"id": "i3", "status": "scored", "summary": "kept", "severity": 0, "question": "Q3", "category": "fact"},
           {"id": "i4", "status": "dropped: answerable without the session", "summary": "kept", "severity": 1,
            "question": "Q4", "category": "fact"}]
items_b = [dict(items_a[0], summary="kept"), dict(items_a[1], summary="distorted"), items_a[2], items_a[3]]
cmp_ = ce.compare_arms(items_a, items_b)
check("B better on i1", [d["id"] for d in cmp_["b_better"]] == ["i1"], str(cmp_["b_better"]))
check("B worse on i2", [d["id"] for d in cmp_["b_worse"]] == ["i2"], str(cmp_["b_worse"]))
check("same outcome counted once", cmp_["same"] == 1, str(cmp_["same"]))
check("dropped items are not compared", cmp_["compared"] == 3, str(cmp_["compared"]))
mismatch = ce.compare_arms(items_a, items_b[:2])
check("different question sets are refused", mismatch.get("error"), str(mismatch))

# 5. Kept messages are compared by what they say, not by id: Claude Code may re-write a kept message as a
#    new record with a new id (seen on 2026-12-02: "No response requested." under two ids).
recs_a = {"k1": {"type": "assistant", "message": {"content": [{"type": "text", "text": "No response requested."}]}}}
recs_b = {"k9": {"type": "assistant", "message": {"content": [{"type": "text", "text": "No response requested."}]}}}
recs_c = {"k5": {"type": "assistant", "message": {"content": [{"type": "text", "text": "Run the script again."}]}}}
sa = ce.kept_signature(["k1"], recs_a)
check("same kept text under two ids matches", sa == ce.kept_signature(["k9"], recs_b))
check("different kept text does not", sa != ce.kept_signature(["k5"], recs_c))
check("a kept id missing from the transcript does not match a present one",
      ce.kept_signature(["gone"], recs_a) != sa)

print(f"\n{len(FAILS)} failed" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
