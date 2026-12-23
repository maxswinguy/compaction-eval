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


def transcript(heading=None):
    import json
    import tempfile
    rows = [{"type": "user", "sessionId": "S", "message": {"content": "hi"}},
            {"type": "system", "subtype": "compact_boundary", "uuid": "b1", "sessionId": "S", "timestamp": "2026-01-01T00:00:00Z",
             "version": "2.1.300"},
            {"type": "user", "isCompactSummary": True, "message": {"content": "1. Primary Request\n\n## Rules in force\n- none"}},
            {"type": "attachment", "attachment": {"type": "file"}}, {"type": "attachment", "attachment": {"type": "skill_listing"}},
            {"type": "attachment", "attachment": {"type": "queued_command"}},
            {"type": "assistant", "message": {"content": []}}, {"type": "attachment", "attachment": {"type": "edited_text_file"}}]
    path = Path(tempfile.mkdtemp()) / "S.jsonl"
    path.write_text("".join(json.dumps(x) + "\n" for x in rows))
    return ce.compactions_in(path, heading=heading)


check("only what comes back before the first reply counts, setup and typed messages left out", lambda: transcript()[0]["types"] == {"file"})
check("a session that is not a fork is read as such", lambda: transcript()[0]["in_fork"] is False)

# 6. Summaries written with the user's own instructions, told apart by a heading those instructions ask for.
H = "Rules in force"
check("the heading is found however it is marked",
      lambda: all(ce.has_heading(f"text\n{h}\n- a rule", H) for h in ("## Rules in force", "10. Rules in force:", "**Rules in force**", "Rules in force")))
check("the same words inside a sentence are not a heading",
      lambda: not ce.has_heading('It asks for a section\n- "Rules in force" was absent in A\nRules in force were kept', H))
check("nothing is looked for when no heading is set", lambda: not ce.has_heading("## Rules in force", None))
check("a transcript's summary is read for the heading", lambda: transcript(H)[0]["types"] == {"file", ce.INSTRUCTED})
check("new instructions count as a change, like anything else",
      lambda: flagged([comp(d, "pointer") for d in range(1, 13)], [comp(28, "pointer", ce.INSTRUCTED)] * 10) == {ce.INSTRUCTED: True}
      and "now follow your own instructions" in age(0, 12, {ce.INSTRUCTED: True}))
check("while only some recent summaries have them, it says the two are mixed",
      lambda: "3 of the last 10 compactions were summarised with your own instructions" in " ".join(ce.age_lines(
          {"recent": today, "changed": {}, "like": 9, "of": 9, "instructed": (3, 0), "newest_scored": "", "newer": 0}, cfg)))

# 7. A reply the model wrote twice: the later version corrects the earlier one.
ONE = '{"grades": [\n{"id":"I01","A":"kept","B":"lost","C":"kept","why":"a {brace} in a reason"},\n{"id":"I02","A":"kept","B":"kept","C":"kept"}\n]}'
TWICE = ONE + "\n\nCorrection: I02 should read A kept, B lost, C kept. The corrected line is:\n\n" + ONE.replace('"B":"kept"', '"B":"lost"')
FIX = ONE + '\n\nCorrection: {"grades": [{"id":"I02","A":"kept","B":"lost","C":"kept"}]}'


def grades(text):
    return {g["id"]: g["B"] for g in ce.parse_json(text)["grades"]}


def refused(text):
    try:
        ce.parse_json(text)
    except ValueError:
        return True
    return False


check("a reply written once is read as before", lambda: grades(ONE) == {"I01": "lost", "I02": "kept"})
check("a reply written twice is read, the correction wins", lambda: grades(TWICE) == {"I01": "lost", "I02": "lost"})
check("the same in two fenced blocks",
      lambda: grades("```json\n" + ONE + "\n```\nCorrected:\n```json\n" + ONE.replace('"B":"kept"', '"B":"lost"') + "\n```") == {"I01": "lost", "I02": "lost"})
check("a brace in the sentence before a fenced reply does no harm", lambda: grades("Grades for {A, B, C}:\n```json\n" + ONE + "\n```") == {"I01": "lost", "I02": "kept"})
check("a correction of one line keeps the other lines", lambda: grades(FIX) == {"I01": "lost", "I02": "lost"})
check("answers written twice are merged the same way",
      lambda: ce.parse_json('{"answers": {"I01": "a", "I02": "b"}} Corrected: {"answers": {"I02": "c"}}')["answers"] == {"I01": "a", "I02": "c"})
check("a correction that cannot be read is refused, not ignored", lambda: refused(ONE + '\nCorrection:\n{"grades": [{"id":"I02","B":"lost"'))
check("a broken reply is refused, its pieces are not taken for the whole", lambda: refused('{"messages": [{"n": 1, "incident": "none"}, {"n": 8", "incident": "none"}]}'))
check("questions written twice are refused: they carry no id to merge on",
      lambda: refused('{"items": [{"question": "a"}, {"question": "b"}]} Corrected: {"items": [{"question": "a"}]}'))

# 8. No score when questions were not graded.
ITEMS = [{"id": f"I{n:02d}", "category": "fact", "severity": 2, "question": "q", "answer": "a"} for n in range(1, 4)]
FULL = {"summary": "kept", "full": "kept", "null": "lost"}
check("every question graded: a score", lambda: ce.score_probe(ITEMS, {i["id"]: FULL for i in ITEMS})[1]["retention_pct"] == 100.0)
check("one question not graded: no score, no count of critical losses",
      lambda: (lambda s: (s["retention_pct"], s["critical_losses"], s["items_ungraded"]) == (None, None, 1))(
          ce.score_probe(ITEMS, {"I01": FULL, "I02": FULL})[1]))

ANSWERED = {"I01": "x", "I02": "UNKNOWN", "I03": "y"}
check("every question answered, UNKNOWN included: nothing missing",
      lambda: ce.unanswered(ITEMS, {"full": ANSWERED, "null": ANSWERED, "summary": ANSWERED}) == {})
check("a side whose reply could not be read is named, with all its questions",
      lambda: ce.unanswered(ITEMS, {"full": ANSWERED, "summary": {}}) == {"summary": ["I01", "I02", "I03"]})
check("one question left out of a reply is named", lambda: ce.unanswered(ITEMS, {"full": {"I01": "x", "I03": "y"}}) == {"full": ["I02"]})

# 9. The self-test skips records that hold no text, and only those.
check("an empty permissions record holds nothing", lambda: not ce.holds_text({"type": "attachment", "attachment": {"type": "command_permissions", "allowedTools": []}}))
check("a record of on/off switches holds nothing", lambda: not ce.holds_text({"type": "attachment", "attachment": {"type": "auto_mode", "on": True, "n": 2, "x": None}}))
check("a record with text deep inside is kept", lambda: ce.holds_text({"type": "attachment", "attachment": {"type": "auto_mode", "rules": [{"name": "no push"}]}}))
check("a record whose text is only in what the model reads is kept",
      lambda: ce.holds_text({"type": "attachment", "attachment": {"type": "auto_mode", "on": True}, "rendered": [{"content": "rules"}]}))
check("an empty message is kept, so the run still stops on it", lambda: ce.holds_text({"type": "assistant", "message": {"content": []}}))


# 10. A `claude` command older than the session's model.
def known(content, model):
    import tempfile
    f = Path(tempfile.mkdtemp()) / "claude"
    f.write_bytes(content)
    f.chmod(0o755)
    return ce.knows_model({"claude_bin": str(f)}, model)


# As found in the real files: names run into the text beside them, and a newer version drops some older names.
ENGINE = b'\x00\xffclaude-opus-4-20250514-v1\x00claude-opus-5-5opus_prompt\x00claude-haiku-5-5us\x00claude-sonnet-5-6tier_8\x00'
check("a model the command lists is known", lambda: known(ENGINE, "claude-opus-5-5") is True)
check("a dated name or a context suffix does not matter",
      lambda: known(ENGINE, "claude-haiku-5-5-20260901") is True and known(ENGINE, "claude-opus-5-5[1m]") is True)
check("a model newer than any it lists is not known", lambda: known(ENGINE, "claude-opus-5-6") is False)
check("an older model it no longer lists raises no warning", lambda: known(ENGINE, "claude-sonnet-5-5") is True and known(ENGINE, "claude-opus-5") is True)
check("a date is not read as a version", lambda: known(b"claude-opus-4-20250514", "claude-opus-4-1") is False)
check("a family it never names gives no verdict", lambda: known(ENGINE, "claude-fable-5-2") is None)
check("a file that lists no model gives no verdict", lambda: known(b"#!/bin/sh\nexec claude-real", "claude-opus-5-6") is None)
check("a command that is not found gives no verdict", lambda: ce.knows_model({"claude_bin": "no-such-claude-command"}, "claude-opus-5-6") is None)

print(f"\n{len(FAILS)} failed: {', '.join(FAILS)}" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
