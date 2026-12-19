"""Free tests for what the script reads in a transcript. No model is called.

Run: python3 tests/test_reading.py   (exit 0 when every check passes)
"""
import importlib.util
import os
import sys
from pathlib import Path

SCRIPT = Path(os.environ.get("COMPACTION_EVAL_SCRIPT") or Path(__file__).resolve().parent.parent / "scripts" / "compaction_eval.py")
spec = importlib.util.spec_from_file_location("ce", SCRIPT)
ce = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ce)

FAILS = []


def check(name, test):
    try:
        ok, why = bool(test()), ""
    except Exception as e:
        ok, why = False, f"{type(e).__name__}: {e}"
    print(("ok   " if ok else "FAIL ") + name + (f"  ({why})" if why else ""))
    if not ok:
        FAILS.append(name)


FILL = "Une phrase de contenu pour atteindre la longueur attendue. " * 40
french = "\n".join(f"## {i}. Section {i}\n{FILL[:300]}" for i in range(1, 10))
english = "1. Primary Request and Intent\n" + FILL + "\n7. Pending Tasks\n8. Current Work"
reply = FILL + "\n1. premier point\n2. deuxième point\n3. troisième point"

# 1. The summary gate reads the structure, not only English headings.
check("a summary in English passes", lambda: ce.summary_gate(english)["passed"])
check("a summary in another language passes on its numbered sections", lambda: ce.summary_gate(french)["passed"])
check("a long reply with a short numbered list is refused", lambda: not ce.summary_gate(reply)["passed"])
check("nine numbered headings with no content are refused",
      lambda: not ce.summary_gate("\n".join(f"{i}. x" for i in range(1, 10)))["passed"])


# 2. Messages typed while the agent worked.
def queued(prompt="Not that folder", mode="prompt", **k):
    return {"type": "attachment", "attachment": {"type": "queued_command", "commandMode": mode, "prompt": prompt, **k}}


check("a message typed while the agent worked is read",
      lambda: ce.typed_while_working(queued(origin={"kind": "human"})) == "Not that folder")
check("the same in content blocks",
      lambda: ce.typed_while_working(queued([{"type": "text", "text": "Not that folder"}])) == "Not that folder")
check("a background task's notice is not a user message", lambda: ce.typed_while_working(queued(mode="task-notification")) == "")
check("a message from another session is not one either",
      lambda: ce.typed_while_working(queued(origin={"kind": "peer"}, isMeta=True)) == "")
check("an ordinary record is not one", lambda: ce.typed_while_working({"type": "user", "message": {"content": "hi"}}) == "")

# 3. A session too large to reopen is named before anything is spent.
cfg = dict(ce.DEFAULTS)
check("966,000 tokens is too large",
      lambda: "966,000" in ce.too_large_to_reopen({"context_before_tokens": 966000, "preTokens": 960000}, cfg))
check("928,000 tokens is not",
      lambda: ce.too_large_to_reopen({"context_before_tokens": 928000, "preTokens": 925000}, cfg) is None)
check("a missing size is not", lambda: ce.too_large_to_reopen({"context_before_tokens": None, "preTokens": None}, cfg) is None)

# 4. Records Claude Code writes itself.
check("a synthetic record is recognised", lambda: ce.is_synthetic({"message": {"model": "<synthetic>"}}))
check("a model's reply is not one", lambda: not ce.is_synthetic({"message": {"model": "claude-opus-5-5"}}))

# 5. How old the scores are: what changed is found, not named in advance.
def comp(day, *types, version="2.1.300"):
    return {"at": f"2026-01-{day:02d}T00:00:00Z", "version": version, "types": set(types)}


def flagged(scored, recent):
    return ce.what_changed(scored, recent, 10)


today = [comp(28, "pointer") for _ in range(10)]
check("something that stopped coming back is found",
      lambda: flagged([comp(d, "file", "pointer") for d in range(1, 13)], today) == {"file": False})
check("something new is found, whatever its name",
      lambda: flagged([comp(d, "pointer") for d in range(1, 13)], [comp(28, "pointer", "new_thing")] * 10) == {"new_thing": True})
check("nothing changed, nothing flagged", lambda: flagged([comp(d, "pointer") for d in range(1, 13)], today) == {})
check("a rare record that comes and goes is not a change",
      lambda: flagged([comp(d, "pointer", *(["rare"] if d == 5 else [])) for d in range(1, 13)], today) == {})
check("an old change stays found once most scores are recent",
      lambda: flagged([comp(d, "file", "pointer") for d in range(1, 11)] + [comp(20, "pointer")] * 60, today) == {"file": False})
check("too few recent compactions: no claim", lambda: flagged([comp(d, "file") for d in range(1, 13)], today[:4]) == {})
check("no scores: no claim", lambda: flagged([], today) == {})


def age(like, of, changed, newer=0):
    return " ".join(ce.age_lines({"recent": today, "changed": changed, "like": like, "of": of, "newest_scored": "2.1.300",
                                  "newer": newer}, cfg))


check("too few like today's: it says so, with how many to add",
      lambda: "too few to conclude" in age(2, 40, {"file": False}) and "about 3 more" in age(2, 40, {"file": False}))
check("enough like today's: no such warning", lambda: "too few" not in age(13, 58, {"file": False}))
check("an unknown kind of record is named as it is", lambda: "`new_thing` records now appear" in age(0, 9, {"new_thing": True}))
check("newer versions are pointed out", lambda: "3 of the last 10 ran on a version newer" in age(9, 9, {}, newer=3))
check("recent compactions with no version recorded do not stop the report",
      lambda: "an unrecorded version" in " ".join(ce.age_lines({"recent": [comp(28, "pointer", version=None)] * 7, "changed": {},
                                                                "like": 9, "of": 9, "newest_scored": "", "newer": 0}, cfg)))
check("scores that could not be read are said to be in neither group",
      lambda: "2 more could not be read" in " ".join(ce.age_lines({"recent": today, "changed": {"file": False}, "like": 6, "of": 20,
                                                                   "unknown": 2, "newest_scored": "2.1.300", "newer": 0}, cfg)))
check("versions compare as numbers", lambda: ce.version_key("2.1.99") < ce.version_key("2.1.345"))


def transcript():
    import json
    import tempfile
    rows = [{"type": "user", "sessionId": "S", "message": {"content": "hi"}},
            {"type": "system", "subtype": "compact_boundary", "uuid": "b1", "sessionId": "S", "timestamp": "2026-01-01T00:00:00Z",
             "version": "2.1.300"},
            {"type": "attachment", "attachment": {"type": "file"}}, {"type": "attachment", "attachment": {"type": "skill_listing"}},
            {"type": "attachment", "attachment": {"type": "queued_command"}},
            {"type": "assistant", "message": {"content": []}}, {"type": "attachment", "attachment": {"type": "edited_text_file"}}]
    path = Path(tempfile.mkdtemp()) / "S.jsonl"
    path.write_text("".join(json.dumps(x) + "\n" for x in rows))
    return ce.compactions_in(path)


check("only what comes back before the first reply counts, setup and typed messages left out", lambda: transcript()[0]["types"] == {"file"})
check("a session that is not a fork is read as such", lambda: transcript()[0]["in_fork"] is False)

print(f"\n{len(FAILS)} failed: {', '.join(FAILS)}" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
