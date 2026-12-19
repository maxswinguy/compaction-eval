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

print(f"\n{len(FAILS)} failed: {', '.join(FAILS)}" if FAILS else "\nall passed")
sys.exit(1 if FAILS else 0)
