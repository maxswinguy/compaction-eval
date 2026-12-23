#!/usr/bin/env python3
"""compaction-eval: score how well a Claude Code compaction kept what mattered.

Commands: list, plan, plant, run, pair, pair-report, leak-check, self-test-status, history, tradeoff, overview,
check-pricing.

Standard library only. The transcript is read, never written: answering agents
run as headless `claude -p` resumes of temporary copies placed in a dedicated
projects folder, deleted at the end of a run.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import urllib.request
import uuid
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
PROMPTS = SKILL_DIR / "prompts"
PRICES = SKILL_DIR / "prices.json"
PROJECTS = Path.home() / ".claude" / "projects"
CONFIG_PATH = Path(os.environ.get("COMPACTION_EVAL_CONFIG",
                                  Path.home() / ".claude" / "compaction-evals" / "config.json"))

DEFAULTS = {
    "results_dir": "~/.claude/compaction-evals",
    "work_dir": "~/.claude/compaction-evals/work",
    "claude_bin": "claude",
    "extractor_model": "claude-opus-5-5",
    "extractor_effort": "high",
    "judge_model": "claude-sonnet-5-5",
    "judge_model_alt": "claude-opus-5-5",   # used when the session itself ran on judge_model
    "judge_effort": "high",
    "turns": 3,                              # counterfactual window: first N user turns after the compaction
    "noise": "first",                        # noise floor on the first scored turn, or "all"
    "counterfactual_auto_below_usd": None,   # None = always ask; a number = run without asking below it
    "price_max_age_days": 90,
    "call_timeout_s": 1800,
    # Self-test verdict. Retention counts only items the no-context agent missed, so the no-context
    # side scores 0 by construction; a fair self-test (every route scrubbed) should land near it.
    # Measured 2026-11-07: four fair self-tests 0.0%; five with routes left open 25.0 to 71.9%.
    # 10 fails all five and leaves room for a stray item or two. Recalibrate as runs accumulate.
    "self_test_max_retention_pct": 10,
    "self_test_min_items": 10,               # fewer scored items: the verdict is not trusted
    # A full-history call this much smaller than the session was not full: the copy compacted when reopened.
    # Measured 2026-11-09 on all 33 logged runs: 0.798 and above on every healthy call, 0.055 on the one that did.
    "full_side_min_context_ratio": 0.5,
    "kept_reply_warn_chars": 1000,           # plan warns when the reply kept after the summary is longer
    "replay_short_chars": 40,                # plan warns when the replay is one message at most this long
    # Above this, the full side cannot be reopened whole: Claude Code compacts it first, or answers "Prompt is too
    # long". Measured on 1M-token models: 928,000 tokens reopened, 962,000 and above did not (2026-11 and 2026-12).
    "reopen_max_tokens": 950000,
    "recent_window": 10,                     # "today's behaviour" is read from this many latest compactions
    "min_scores_to_conclude": 5,             # fewer scores like today's: no conclusion, score more
    # A heading your own compaction instructions ask for (a PreCompact hook, say). A summary that has it counts as
    # written with them, so scores from before and after the instructions are told apart. None: not looked for.
    "instructions_heading": None,
    "capture_timeout_s": 180,                # the free request capture of the self-test's leak check
}

# Attachment types Claude Code adds after a compaction that describe the setup (instructions, tool and
# skill listings, environment), not the session. Every other attachment after the boundary carries the
# session's own content (a re-attached file, a note naming a file read before, the skills invoked with
# their arguments, a file edited on disk), so the self-test scrubs it. An unknown type is scrubbed too:
# a new attachment type is more likely to leak than to be needed.
GENERIC_ATTACHMENTS = {
    "instructions", "session_context", "date", "deferred_tools_delta", "deferred_tools_record",
    "agent_listing_delta", "skill_listing", "mcp_instructions_delta", "environment", "model",
    "hook_success", "hook_additional_context", "credential_org", "remote_session_change",
    "prompt_snapshot", "thinking_drop",
}
# Session content that follows from what the user did, not from how Claude Code compacts.
USER_ATTACHMENTS = {"queued_command"}
LISTING_ATTACHMENTS = {"deferred_tools_delta", "mcp_instructions_delta", "skill_listing", "agent_listing_delta"}
SCRUBBED = "(removed for the compaction-eval self-test)"
EVAL_COMMAND = "<command-name>/compaction-eval</command-name>"
TOOL_CALL_ID = re.compile(r"^(srv)?toolu_\w+$")   # opaque ids that pair a tool call with its result
GUT_SUMMARY = ("This session is being continued from a previous conversation. "
               "The summary of the earlier part is not available.")

FROM_EVALUATED = ("This is the session being evaluated. Run the eval from a fresh session instead: running it here adds "
                  "turns to the transcript being measured and reopens its whole context at full price.")
SUBSCRIPTION_NOTE = ("On a Claude subscription, this run is not billed separately; it counts against "
                     "your plan's usage limits. If usage credits are enabled, usage beyond your limit "
                     "is billed at API rates.")

CREDIT = {"kept": 1.0, "distorted": 0.5, "lost": 0.0}
WEIGHT = {0: 1, 1: 2, 2: 4}
CLAUDE_FLAGS = ["--no-session-persistence", "--tools", "", "--strict-mcp-config",
                "--disable-slash-commands", "--settings", '{"disableAllHooks":true}',
                "--autocompact", "1M", "--output-format", "json"]


# ---------------------------------------------------------------- config, io

def load_config(path=None):
    cfg = dict(DEFAULTS)
    p = Path(path) if path else CONFIG_PATH
    if p.exists():
        cfg.update(json.loads(p.read_text()))
    for k in ("results_dir", "work_dir"):
        cfg[k] = str(Path(os.path.expanduser(cfg[k])))
    return cfg


def now_iso():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_ts(s):
    if not s:
        return None
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


def slug(path):
    return re.sub(r"[^A-Za-z0-9]", "-", str(path))


def prompt(name, **subs):
    text = (PROMPTS / f"{name}.md").read_text()
    for k, v in subs.items():
        text = text.replace("{{" + k + "}}", v)
    return text


def parse_json(text):
    """Pull the JSON object out of a model reply (fenced or bare). A model sometimes writes its reply twice, the
    second time with a correction (2026-12-22: 37 grades, "Correction: I27 should read...", then all 37 again), so
    the objects that follow the first and share a key with it are merged into it, the later one winning. An object
    that starts like the first and cannot be read raises: ignoring it would keep what the model took back."""
    if not text:
        raise ValueError("empty reply")
    # strict=False accepts raw control characters inside strings: an extractor quoting `du` output
    # copied a literal tab, and the strict parser killed the run (2026-11-21).
    dec = json.JSONDecoder(strict=False)
    fence = re.search(r"```(?:json)?\s*(?=\{)", text)
    found, end = dec.raw_decode(text, fence.end() if fence else max(text.find("{"), 0))
    if not isinstance(found, dict):
        raise ValueError("the reply is not a JSON object")
    starts_alike = re.compile(r'\{\s*"(?:' + "|".join(re.escape(k) for k in found) + r')"\s*:') if found else None
    while starts_alike and (m := starts_alike.search(text, end)):
        later, end = dec.raw_decode(text, m.start())
        merge_reply(found, later)
    return found


def merge_reply(found, later):
    """Apply a later version of a reply to an earlier one, in place. Lists are matched on their entries' id (or
    message number), so a correction of one line keeps the others; a list with neither cannot be matched."""
    for k, v in later.items():
        old = found.get(k)
        if isinstance(old, dict) and isinstance(v, dict):
            old.update(v)
        elif isinstance(old, list) and isinstance(v, list):
            key = next((c for c in ("id", "n") if all(isinstance(x, dict) and c in x for x in old + v)), None)
            if key is None:
                raise ValueError(f"the reply gives \"{k}\" twice, with nothing to match the two versions on")
            found[k] = list({**{x[key]: x for x in old}, **{x[key]: x for x in v}}.values())
        else:
            found[k] = v


def write_json(path, data):
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------- transcript

def text_of(rec):
    c = (rec.get("message") or {}).get("content")
    if isinstance(c, str):
        return c
    out = []
    for x in c or []:
        if isinstance(x, dict):
            if x.get("type") == "text":
                out.append(x.get("text", ""))
            elif x.get("type") == "image":
                out.append("[image]")
    return "\n".join(out)


def is_real_user(rec):
    if rec.get("type") != "user" or rec.get("isMeta") or rec.get("isCompactSummary") or rec.get("isSidechain"):
        return False
    c = (rec.get("message") or {}).get("content")
    if isinstance(c, list) and c and all(isinstance(x, dict) and x.get("type") == "tool_result" for x in c):
        return False
    t = text_of(rec).strip()
    return bool(t) and not t.startswith("<")


def is_synthetic(rec):
    return (rec.get("message") or {}).get("model") == "<synthetic>"


def typed_while_working(rec):
    """A message the user typed while the agent was working. Claude Code stores it as an attachment, not as a user
    record, so is_real_user never sees it. Returns its text, or an empty string."""
    att = rec.get("attachment")
    if not (isinstance(att, dict) and att.get("type") == "queued_command" and att.get("commandMode") == "prompt"):
        return ""
    if att.get("isMeta") or rec.get("isSidechain") or (att.get("origin") or {}).get("kind", "human") != "human":
        return ""
    text = text_of({"message": {"content": att.get("prompt")}}).strip()
    return "" if text.startswith("<") else text


def ctx_tokens(rec):
    u = (rec.get("message") or {}).get("usage") or {}
    return sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


class Transcript:
    """Complete JSONL lines of a transcript, as they stand when read. A live session may still be
    appending, so only complete records are used and the md5 covers exactly the bytes used."""

    def __init__(self, path):
        self.path = Path(path)
        raw = self.path.read_bytes()
        self.recs, self.raw, self.lineno = [], [], []
        off = end = 0
        for i, part in enumerate(raw.split(b"\n")):
            nxt = off + len(part) + 1
            if part.strip():
                try:
                    rec = json.loads(part)
                except json.JSONDecodeError:
                    break
                self.recs.append(rec)
                self.raw.append(part)
                self.lineno.append(i + 1)
                end = min(nxt, len(raw))
            off = nxt
        self.prefix_md5 = hashlib.md5(raw[:end]).hexdigest()
        self.prefix_lines = self.lineno[-1] if self.lineno else 0
        self.by = {r["uuid"]: i for i, r in enumerate(self.recs) if r.get("uuid")}
        self.boundaries = [i for i, r in enumerate(self.recs)
                           if r.get("type") == "system" and r.get("subtype") == "compact_boundary"]
        # A forked ("btw") session's file starts with records copied from the session it was forked from,
        # which carry that session's id; its own records start at the fork point.
        own = self.path.stem
        ids = [r.get("sessionId") for r in self.recs if r.get("sessionId")]
        first_own = next((self.lineno[i] for i, r in enumerate(self.recs) if r.get("sessionId") == own), None)
        forked = bool(ids) and ids[0] != own   # copied records come first; any other mix is not a fork
        others = [s for s in ids if s != own]
        self.forked_from = max(set(others), key=others.count) if forked else None
        self.fork_line = first_own if forked else None
        # A session the desktop app started from another session (a "child") has the parent's shared notes
        # folder, side-session-notes/local_<parent id>, among the additional working directories of its
        # environment snapshot. A text match on the kickoff ("Parent session") missed two of five (2026-11-27).
        self.child_of = None
        for r in self.recs:
            att = r.get("attachment")
            snap = att.get("snapshot") if isinstance(att, dict) and att.get("type") == "environment" else None
            for d in (snap.get("additionalWorkingDirectories") or []) if isinstance(snap, dict) else []:
                m = re.search(r"side-session-notes/(local_[0-9a-f-]{36})", str(d))
                if m:
                    self.child_of = m.group(1)
                    break
            if self.child_of:
                break

    def chain_to(self, idx, stop_uuid=None):
        out, seen = [], set()
        while idx is not None and idx not in seen:
            seen.add(idx)
            out.append(idx)
            r = self.recs[idx]
            if stop_uuid and r.get("uuid") == stop_uuid:
                break
            p = r.get("parentUuid")
            idx = self.by.get(p) if p else None
        return list(reversed(out))


def find_transcript(arg_path=None, session=None):
    if arg_path:
        return Path(os.path.expanduser(arg_path))
    if session:
        hits = sorted(PROJECTS.glob(f"*/{session}.jsonl"))
        if not hits:
            sys.exit(f"No transcript named {session}.jsonl under {PROJECTS}")
        return hits[0]
    sys.exit("Give --transcript PATH or --session ID (the `list` command shows candidates).")


def eval_start_idx(t, bi, nxt):
    """Where the session starts evaluating itself, if it does: the /compaction-eval command, or the first eval
    call, that leads to a call naming this session. What follows is the eval's own work, not the session's, so
    the turns, the incidents and the saving stop there. Measured 2026-11-08: four scored sessions had run their
    eval from inside, and the saving had counted those calls (109 calls where 21 were the session's own).
    A scratchpad path holds the session id of whoever is running, so it does not count as naming the session."""
    sid = t.path.stem
    signals, named = [], None
    for j in range(bi + 1, nxt):
        r = t.recs[j]
        if r.get("isSidechain"):
            continue
        if r.get("type") == "user" and EVAL_COMMAND in text_of(r):
            signals.append(j)
        elif r.get("type") == "assistant":
            for x in (r.get("message") or {}).get("content") or []:
                if not (isinstance(x, dict) and x.get("type") == "tool_use"):
                    continue
                inp = json.dumps(x.get("input"), ensure_ascii=False)
                if "compaction_eval.py" not in inp and not (x.get("name") == "Skill" and "compaction-eval" in inp):
                    continue
                signals.append(j)
                bare = re.sub(r"[^\s\"']*/scratchpad[^\s\"']*", "", inp)
                if named is None and (sid in bare or sid[:8] in bare):
                    named = j
    if named is None:
        return None
    start = named
    for j in reversed([s for s in signals if s < named]):
        if any(is_real_user(t.recs[k]) for k in range(j + 1, start)):
            break
        start = j
    return start


def analyze(t, boundary_line=None):
    if not t.boundaries:
        sys.exit("This transcript has no compaction.")
    if boundary_line:
        cands = [i for i in t.boundaries if t.lineno[i] == boundary_line]
        if not cands:
            sys.exit(f"No compaction at line {boundary_line}; compactions at "
                     f"{[t.lineno[i] for i in t.boundaries]}")
        bi = cands[0]
    else:
        bi = t.boundaries[-1]
    b = t.recs[bi]
    meta = b.get("compactMetadata") or {}
    nxt = next((j for j in t.boundaries if j > bi), len(t.recs))
    eval_start = eval_start_idx(t, bi, nxt)
    buuid = b["uuid"]

    post = None
    for j in range(nxt - 1, bi, -1):
        r = t.recs[j]
        if r.get("type") in ("user", "assistant") and not r.get("isSidechain"):
            ch = t.chain_to(j, stop_uuid=buuid)
            if t.recs[ch[0]].get("uuid") == buuid:
                post = ch
                break
    if not post:
        sys.exit("Could not follow the conversation after the compaction.")
    summ = next((j for j in post if t.recs[j].get("isCompactSummary")), None)
    pre_leaf_uuid = b.get("logicalParentUuid")
    if pre_leaf_uuid not in t.by:
        sys.exit("The compaction record does not point to a message before it.")

    # A "<synthetic>" record is one Claude Code writes itself ("No response requested." after a headless /compact):
    # it has no model, no usage and no context size, so it never stands for the session's last call.
    pre_assts = [j for j in range(bi) if t.recs[j].get("type") == "assistant" and not t.recs[j].get("isSidechain")
                 and not is_synthetic(t.recs[j])]
    last_pre = t.recs[pre_assts[-1]] if pre_assts else None
    model = (last_pre or {}).get("message", {}).get("model")
    effort = None
    for j in range(bi - 1, -1, -1):
        if t.recs[j].get("type") in ("api-request", "api-request-shape"):
            m = re.search(rb'"effort":\s*"(\w+)"', t.raw[j])
            if m:
                effort = m.group(1).decode()
                break

    # Turns after the compaction. If a message was in flight when the compaction ran, it is turn 1.
    pos_sum = post.index(summ) + 1 if summ is not None else 1

    def first_asst_after(pos):
        return next((k for k in range(pos, len(post)) if t.recs[post[k]].get("type") == "assistant"), None)

    # The probe always stops just before the first reply after the compaction, once Claude Code has put back
    # what it re-attaches. With no later human turn, stopping on the summary loses all of that (2026-11-08).
    first_reply = first_asst_after(pos_sum)
    setup_end = post[first_reply - 1] if first_reply is not None else post[-1]
    turns, splice_start = [], None
    opener = (meta.get("runningTurnSends") or {}).get("openerUuid")
    if opener in t.by and is_real_user(t.recs[t.by[opener]]):
        fa = first_asst_after(pos_sum)
        cutpos = (fa - 1) if fa is not None else len(post) - 1
        turns.append({"user_idx": t.by[opener], "summary_cut": t.recs[post[cutpos]]["uuid"],
                      "full_cut": pre_leaf_uuid, "splice": [], "reply_pos": fa})
        splice_start = fa
    for k in range(pos_sum, len(post)):
        r = t.recs[post[k]]
        if not is_real_user(r) or (eval_start is not None and post[k] >= eval_start):
            continue
        fa = first_asst_after(k + 1)
        cutpos = (fa - 1) if fa is not None else len(post) - 1
        if splice_start is None:
            # Work the agent did before this first message is on the summary side, so the full side needs it too.
            splice_start = min(k, first_reply) if first_reply is not None else k
        turns.append({"user_idx": post[k], "summary_cut": t.recs[post[cutpos]]["uuid"],
                      "full_cut": t.recs[post[cutpos]]["uuid"], "splice": post[splice_start:cutpos + 1],
                      "reply_pos": fa})
    for n, tr in enumerate(turns, 1):
        tr["n"] = n
        tr["line"] = t.lineno[tr["user_idx"]]
        tr["text"] = text_of(t.recs[tr["user_idx"]])
        tr["summary_ctx"] = ctx_tokens(t.recs[post[tr["reply_pos"]]]) if tr["reply_pos"] is not None else None

    post_assts = [j for j in post if t.recs[j].get("type") == "assistant"]
    first_post_asst = post_assts[0] if post_assts else None
    first_reply_pos = post.index(first_post_asst) if first_post_asst is not None else len(post)
    incident_msgs = [post[k] for k in range(first_reply_pos + 1, len(post)) if (is_real_user(t.recs[post[k]]) or typed_while_working(t.recs[post[k]]))
                     and (eval_start is None or post[k] < eval_start)]

    ts_boundary = parse_ts(b.get("timestamp"))
    ts_last_pre = parse_ts(last_pre.get("timestamp")) if last_pre else None
    ts_summary = parse_ts(t.recs[summ].get("timestamp")) if summ is not None else None
    ts_return = parse_ts(t.recs[turns[0]["user_idx"]].get("timestamp")) if turns else None
    gap_h = (ts_boundary - ts_last_pre).total_seconds() / 3600 if ts_boundary and ts_last_pre else None
    idle = bool(meta.get("precomputed") and ts_summary and ts_return and ts_summary < ts_return
                and gap_h is not None and gap_h > 1)
    returned = any(ts_summary and parse_ts(t.recs[x["user_idx"]].get("timestamp"))
                   and parse_ts(t.recs[x["user_idx"]].get("timestamp")) > ts_summary for x in turns)
    # Someone who only typed while the agent was working did come back.
    returned = returned or any(ts_summary and typed_while_working(t.recs[j]) and (eval_start is None or j < eval_start)
                               and (parse_ts(t.recs[j].get("timestamp")) or ts_summary) > ts_summary for j in post)
    if meta.get("trigger") == "manual":
        kind = "manual"
    elif meta.get("precomputed") and gap_h is not None and gap_h > 1:
        kind = "idle_returned" if returned else "idle_unattended"
    else:
        kind = "mid_work"

    summary_text = text_of(t.recs[summ]) if summ is not None else ""
    pre, postt = meta.get("preTokens"), meta.get("postTokens")

    # Files Claude Code re-attaches after the compaction (recently read or written files). The
    # compacted agent really has them, so a real run keeps them; a self-test blanks them, because a
    # session that wrote its own handoff files carries most of its facts there, not in the summary
    # (measured 2026-11-07: a gutted summary still scored 71.9% on a session with 3 such files).
    reattached, session_atts = [], []
    for j in range(bi + 1, nxt):
        att = t.recs[j].get("attachment")
        if t.recs[j].get("type") != "attachment" or not isinstance(att, dict):
            continue
        if att.get("type") == "file":
            body = ((att.get("content") or {}).get("file") or {}).get("content")
            reattached.append({"idx": j, "line": t.lineno[j], "file": att.get("filename"),
                               "chars": len(body) if isinstance(body, str) else None})
        if att.get("type") not in GENERIC_ATTACHMENTS:
            session_atts.append({"idx": j, "line": t.lineno[j], "type": att.get("type")})

    # Messages Claude Code keeps word for word after the summary. They sit BEFORE the boundary in the
    # file and are re-linked after the summary when the session loads (compactMetadata.preservedMessages),
    # so following the records after the boundary never shows them. Measured 2026-11-07 on four
    # compactions: each kept the agent's last reply (1,505 to 5,842 characters, a closing recap three
    # times) and the user's answer to it, and a gutted summary still scored 41 to 51% from them.
    pm = meta.get("preservedMessages") or {}
    pu = list(dict.fromkeys((pm.get("allUuids") or []) + (pm.get("uuids") or [])))
    preserved = sorted(t.by[u] for u in pu if u in t.by)
    kept = [{"idx": j, "line": t.lineno[j], "type": t.recs[j].get("type"), "chars": len(text_of(t.recs[j]))}
            for j in preserved if t.recs[j].get("type") in ("user", "assistant", "attachment")]
    kept_reply_chars = sum(k["chars"] for k in kept if k["type"] == "assistant")
    return {
        "bi": bi, "boundary_line": t.lineno[bi], "boundary_uuid": buuid, "summary_idx": summ,
        "summary_text": summary_text, "pre_leaf_uuid": pre_leaf_uuid, "post": post, "turns": turns,
        "incident_msgs": incident_msgs, "reattached": reattached, "kept": kept,
        "setup_end_idx": setup_end, "eval_start_idx": eval_start,
        "session_attachments": session_atts,
        "facts": {
            "trigger": meta.get("trigger"), "preTokens": pre, "postTokens": postt,
            "compression_ratio": round(pre / postt, 2) if pre and postt else None,
            "precomputed": meta.get("precomputed"), "durationMs": meta.get("durationMs"),
            "session_model": model, "session_effort": effort,
            "claude_code_version": b.get("version"),
            "context_before_tokens": ctx_tokens(last_pre) if last_pre else None,
            "context_after_tokens": ctx_tokens(t.recs[first_post_asst]) if first_post_asst is not None else None,
            "boundary_at": b.get("timestamp"), "last_activity_before": (last_pre or {}).get("timestamp"),
            "gap_hours": round(gap_h, 2) if gap_h is not None else None,
            "cache_cold": gap_h > 1 if gap_h is not None else None,
            "idle_signature": idle, "kind": kind,
            "eval_started_line": t.lineno[eval_start] if eval_start is not None else None,
            "turns_available": len(turns),
            "summary_chars": len(summary_text),
            "reattached_files": len(reattached),
            "reattached_chars": sum(r["chars"] or 0 for r in reattached),
            "kept_messages": len(kept),
            "kept_reply_chars": kept_reply_chars,
            "session_attachments": sum(1 for s in session_atts
                                       if first_post_asst is None or s["idx"] < first_post_asst),
            "comes_back": sorted({s["type"] for s in session_atts
                                  if (first_post_asst is None or s["idx"] < first_post_asst)
                                  and s["type"] not in USER_ATTACHMENTS}),
            "forked_from": t.forked_from,
            "fork_line": t.fork_line,
            "child_of": t.child_of,
        },
    }


def too_large_to_reopen(facts, cfg):
    """Why this compaction cannot be scored at its size, or None."""
    size = max(facts["context_before_tokens"] or 0, facts["preTokens"] or 0)
    if size <= cfg["reopen_max_tokens"]:
        return None
    return (f"The session held {size:,} tokens before this compaction. Above about {cfg['reopen_max_tokens']:,}, Claude "
            "Code compacts the full-history copy when it reopens it, or refuses it, so there is no full side to "
            "compare with and the self-test fails after it has been paid for.")


def summary_gate(text):
    markers = [m for m in ("primary request", "pending", "current work", "key technical", "files and code",
                           "errors", "problem solving", "user messages", "next step")
               if m in text.lower()]
    # The headings are written in the session's language, so the numbering counts too. On 291 summaries
    # (2026-12-19), 290 had 9 or more sections numbered in a row from 1, the 13 that the English words had
    # refused included; the other had 3 and was not a summary.
    numbers = {int(n) for n in re.findall(r"^\s*(?:#{1,6}\s*)?(?:\*\*)?(\d{1,2})[.)]\s+\S", text, re.M)}
    sections = 0
    while sections + 1 in numbers:
        sections += 1
    ok = len(text) >= 1500 and (len(markers) >= 2 or sections >= 6)
    return {"passed": ok, "chars": len(text), "section_markers_found": len(markers), "numbered_sections": sections}


IDLE_NOTICE = "written while you were away"   # Claude Code's own message after an idle compaction


def settings_in_force():
    out = {"read_at": now_iso(),
           "note": "read from ~/.claude/settings.json when the eval ran, not when the compaction ran; see at_compaction"}
    p = Path.home() / ".claude" / "settings.json"
    try:
        s = json.loads(p.read_text())
    except Exception:
        s = {}
    keys = ("autoCompactWindow", "idleCompaction", "autoCompactEnabled")
    for k in keys + ("model",):
        if k in s:
            out[k] = s[k]
    # Per-model overrides live under modelSettings.<model id> (e.g. the auto-compact window).
    per_model = {m: {k: v for k, v in (ms or {}).items() if k in keys}
                 for m, ms in (s.get("modelSettings") or {}).items() if isinstance(ms, dict)}
    per_model = {m: v for m, v in per_model.items() if v}
    if per_model:
        out["modelSettings"] = per_model
    env = dict(s.get("env") or {})
    for k in ("CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS", "CLAUDE_AUTOCOMPACT_PCT_OVERRIDE"):
        if k in os.environ:
            env[k] = os.environ[k]
    if env:
        out["env"] = {k: v for k, v in env.items() if "COMPACT" in k.upper()}
    return out


def at_compaction(t, a):
    """What this compaction's own transcript proves about the settings at that moment. Claude Code writes
    no settings snapshot into the transcript, so this holds only facts and bounds read from the records,
    never a value taken from a settings file. A window size cannot be read at all: a session that reached
    N tokens without compacting for size only shows that its window was at least N."""
    f = a["facts"]
    nxt = next((j for j in t.boundaries if j > a["bi"]), len(t.recs))
    notice = any(r.get("type") == "system" and r.get("subtype") == "informational"
                 and IDLE_NOTICE in str(r.get("content")) for r in t.recs[a["bi"] + 1:nxt])
    peak = max((ctx_tokens(r) for r in t.recs[:a["bi"]] if r.get("type") == "assistant"
                and not r.get("isSidechain")), default=0)
    idle = notice or f["idle_signature"]
    out = {"source": "this compaction's transcript records; nothing here comes from a settings file",
           "trigger": f["trigger"], "model": f["session_model"], "effort": f["session_effort"],
           "claude_code_version": f["claude_code_version"],
           "idle_compaction": ("on, recorded in the transcript" if notice
                               else "on, by its signature (no notice found)" if idle else "not shown")}
    if idle:
        out["auto_compact_window_at_least"] = peak   # it had not compacted for size at this context
        out["idle_min_tokens_at_most"] = f["preTokens"]
    elif f["trigger"] == "auto":
        out["auto_compact_window_about"] = f["preTokens"]   # compacted for size near this context
    settings = Path.home() / ".claude" / "settings.json"
    ts = parse_ts(f["boundary_at"])
    if settings.exists() and ts:
        changed = dt.datetime.fromtimestamp(settings.stat().st_mtime, dt.timezone.utc) > ts
        out["settings_file_modified_after_compaction"] = changed
    return out


# ---------------------------------------------------------------- copies and calls

def work_project_dir(cfg):
    wd = Path(cfg["work_dir"]).resolve()
    wd.mkdir(parents=True, exist_ok=True)
    proj = PROJECTS / slug(wd)
    proj.mkdir(parents=True, exist_ok=True)
    return wd, proj


def _scrub_strings(o, removed, keep_keys=("type",)):
    """Replace every string leaf (except the values of `keep_keys`) with SCRUBBED; collect originals."""
    if isinstance(o, dict):
        return {k: (v if k in keep_keys else _scrub_strings(v, removed, keep_keys)) for k, v in o.items()}
    if isinstance(o, list):
        return [_scrub_strings(v, removed, keep_keys) for v in o]
    if isinstance(o, str) and o.strip() and o != SCRUBBED:
        removed.append(o)
        return SCRUBBED
    return o


def holds_text(d):
    """Whether a record can carry session content. An attachment made only of switches, numbers and empty lists holds
    nothing to remove: an empty permissions list (2026-12-22), an auto-mode record of on/off switches (2026-12-23).
    Any text found anywhere in it, its type apart, counts; so does any other kind of record."""
    if d.get("type") != "attachment":
        return True

    def text_in(o):
        if isinstance(o, str):
            return bool(o.strip())
        return any(map(text_in, o.values() if isinstance(o, dict) else o)) if isinstance(o, (dict, list)) else False
    return text_in({k: v for k, v in (d.get("attachment") or {}).items() if k != "type"}) or text_in(d.get("rendered"))


def scrub_record(d):
    """Remove the session's own content from one record, in place (self-test only). Returns the original
    strings removed. An attachment loses every string in `attachment` and in `rendered` (the text the
    model reads), file names included: a file name alone answered an item exactly (2026-11-07). A kept
    message loses its text, thinking, tool inputs and tool results."""
    removed = []
    if d.get("type") == "attachment":
        d["attachment"] = _scrub_strings(d.get("attachment") or {}, removed)
        if isinstance(d.get("rendered"), list):
            for r in d["rendered"]:
                if isinstance(r, dict) and isinstance(r.get("content"), str):
                    removed.append(r["content"])
                    r["content"] = f"<system-reminder>\n{SCRUBBED}\n</system-reminder>"
        return removed
    m = d.get("message") or {}
    c = m.get("content")
    if isinstance(c, str):
        removed.append(c)
        m["content"] = SCRUBBED
    for x in c if isinstance(c, list) else []:
        if not isinstance(x, dict):
            continue
        ty = x.get("type")
        if ty == "text":
            removed.append(x.get("text", ""))
            x["text"] = SCRUBBED
        elif ty == "tool_use":
            removed.append(json.dumps(x.get("input"), ensure_ascii=False))
            x["input"] = {}
        elif ty == "tool_result":
            cc = x.get("content")
            removed.append(cc if isinstance(cc, str) else json.dumps(cc, ensure_ascii=False))
            x["content"] = SCRUBBED
        elif ty in ("image", "thinking", "redacted_thinking"):
            # A thinking block's text is empty in the transcript, but its signature is sent and carries the
            # thinking itself (seen in a captured request, 2026-11-07). Turn it into placeholder text.
            removed.append(x.get("signature") or x.get("data") or ty)
            x.clear()
            x.update({"type": "text", "text": SCRUBBED})
    if "toolUseResult" in d:
        d["toolUseResult"] = _scrub_strings(d["toolUseResult"], removed)
    return [s for s in removed if s and s.strip()]


def make_copy(cfg, t, upto_idx, splice=(), reparent_to=None, summary_idx=None, override=None, scrub=()):
    """Write records 0..upto_idx (+ spliced records) as a new session file. Never touches the source.
    `scrub`: indices of records whose session content is removed (self-test only, see scrub_record).
    `cost-state` records are always left out: Claude Code restores the session's running cost from the
    last one on resume and adds it to every call's total_cost_usd (measured 2026-11-07: $32.70 added
    to each of three calls, so a $10.47 run reported $108.56).
    In a self-test copy (`scrub` given), the original session id is also replaced everywhere by the
    copy's: Claude Code stores it in the environment block (the scratchpad path), where it answered an
    item asking for the session's id prefix (2026-11-07).
    Returns (session id, path, number of records scrubbed, original strings removed)."""
    _, proj = work_project_dir(cfg)
    sid = str(uuid.uuid4())
    dest = proj / f"{sid}.jsonl"
    scrub, n_scrubbed, removed = set(scrub), 0, []
    orig = t.path.stem.encode()
    with open(dest, "x") as f:
        for i in range(upto_idx + 1):
            d = json.loads(t.raw[i].replace(orig, sid.encode()) if scrub else t.raw[i])
            if d.get("type") == "cost-state":
                continue
            if "sessionId" in d:
                d["sessionId"] = sid
            if override is not None and i == summary_idx:
                d["message"]["content"] = override
            if i in scrub:
                got = scrub_record(d)
                if got:
                    n_scrubbed += 1
                    removed += got
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
        for n, i in enumerate(splice):
            d = json.loads(t.raw[i])
            if d.get("type") == "cost-state":
                continue
            if "sessionId" in d:
                d["sessionId"] = sid
            if n == 0 and reparent_to:
                d["parentUuid"] = reparent_to
                d.pop("logicalParentUuid", None)
            f.write(json.dumps(d, ensure_ascii=False) + "\n")
    return sid, str(dest), n_scrubbed, removed


# ---------------------------------------------------------------- the free leak check

def capture_request(cfg, model, session=None, cut=None):
    """Have Claude Code build the request it would send for this copy, and catch it locally instead of
    sending it: `claude -p` runs with ANTHROPIC_BASE_URL pointing at a catcher on 127.0.0.1 that keeps
    the body and answers 400. Nothing reaches the API, so this costs nothing. Request headers are never
    read or kept. Returns the text of the request's messages (all string values, joined), or None."""
    import http.server
    import threading
    bodies = []

    class Catcher(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            n = int(self.headers.get("content-length") or 0)
            body = self.rfile.read(n)
            if "/messages" in self.path:
                bodies.append(body)
            msg = b'{"type":"error","error":{"type":"invalid_request_error","message":"captured"}}'
            self.send_response(400)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(msg)))
            self.end_headers()
            self.wfile.write(msg)

        def do_GET(self):
            self.send_response(404)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Catcher)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    wd, _ = work_project_dir(cfg)
    cmd = [cfg["claude_bin"], "-p"]
    if session:
        cmd += ["--resume", session]
    if cut:
        cmd += ["--resume-session-at", cut]
    cmd += CLAUDE_FLAGS + ["--model", model, "(compaction-eval leak check)"]
    env = dict(os.environ, ANTHROPIC_BASE_URL=f"http://127.0.0.1:{srv.server_address[1]}")
    try:
        subprocess.run(cmd, capture_output=True, text=True, cwd=str(wd), env=env,
                       stdin=subprocess.DEVNULL, timeout=cfg["capture_timeout_s"])
    except subprocess.TimeoutExpired:
        pass
    finally:
        srv.shutdown()
    for body in reversed(bodies):
        try:
            d = json.loads(body)
        except json.JSONDecodeError:
            continue
        if d.get("messages"):
            out = []

            def walk(o):
                if isinstance(o, dict):
                    for v in o.values():
                        walk(v)
                elif isinstance(o, list):
                    for v in o:
                        walk(v)
                elif isinstance(o, str):
                    out.append(o)
            walk(d["messages"])
            return "\n".join(out)
    return None


def leak_check(cfg, t, a, sum_upto, cut, override, scrubbed_sid, removed, model, copies):
    """The self-test's free leak check. Claude Code builds the summary-side request three times and a
    local catcher keeps it: from a copy that is NOT scrubbed (the control: the removed text must be found
    there), from the scrubbed copy (it must be gone), and with no session (text the setup itself carries,
    which is not a leak). Appends the extra copy's path to `copies` so the caller deletes it.
    Returns (check, scrubbed request text, no-session request text)."""
    print("Leak check (free: the requests are caught locally, nothing is sent)")
    # Signed out, Claude Code stops before building any request, and the check below could only say "did not
    # build one of the requests", which hides the cause (2026-11-16: an expired OAuth session cost a night's queue).
    if signed_out(cfg):
        return ({"verdict": "the command-line claude is signed out, so Claude Code builds no request: run "
                            "`claude auth login` in a terminal, then rerun"}, None, None)
    cans = canaries(removed)
    raw_sid, raw_p, _, _ = make_copy(cfg, t, sum_upto, summary_idx=a["summary_idx"], override=override)
    copies.append(raw_p)
    req_raw = capture_request(cfg, model, session=raw_sid, cut=cut)
    req_sum = capture_request(cfg, model, session=scrubbed_sid, cut=cut)
    req_null = capture_request(cfg, model)
    if not (req_raw and req_sum and req_null):
        return ({"verdict": "Claude Code did not build one of the requests, so the self-test cannot show it "
                            "is a fair control"}, req_sum, req_null)
    # Text that is not the session's: what a request with no session carries, and what the setup records
    # after the boundary carry (the skill listing, the instructions), which the self-test keeps.
    # Claude Code's own tool and skill listings can also sit among the kept messages; their standard sentences
    # come back in any resumed request, so they are not the session's text either (2026-12-18).
    setup = setup_strings(t, a, sum_upto) + [
        json.dumps(r, ensure_ascii=False).replace("\\n", "\n") for r in t.recs
        if isinstance(r.get("attachment"), dict) and r["attachment"].get("type") in LISTING_ATTACHMENTS]
    not_session = (req_null + "\n" + "\n".join(setup)).replace(t.path.stem, scrubbed_sid).lower()
    found_raw = [c for c in cans if c in req_raw and c.lower() not in not_session]
    found_sum = [c for c in cans if c in req_sum and c.lower() not in not_session]
    control = (override or "").strip()[:80]
    check = {"canaries": len(cans), "found_unscrubbed": len(found_raw), "found_scrubbed": len(found_sum),
             "leaks": found_sum[:20], "planted_summary_seen": bool(control) and control in req_sum and control in req_raw,
             "request_chars": {"unscrubbed": len(req_raw), "scrubbed": len(req_sum), "none": len(req_null)}}
    print(f"  {len(cans)} distinctive lines removed; found in the unscrubbed request: {len(found_raw)}; "
          f"in the scrubbed request: {len(found_sum)}")
    if not check["planted_summary_seen"] or (cans and not found_raw):
        check["verdict"] = ("the control failed (the planted summary or the removed text was not found where "
                            "it must be), so the check proves nothing")
    elif found_sum:
        check["verdict"] = "session content still reaches the summary side: " + " | ".join(found_sum[:5])
    else:
        check["verdict"] = "clean"
    return check, req_sum, req_null


def setup_strings(t, a, sum_upto):
    """The strings of the setup records Claude Code writes after the boundary (GENERIC_ATTACHMENTS: the
    environment block, the instructions, the skill listing, hook context), which the self-test keeps
    because Claude Code rebuilds them for any session, compacted or not. A kept `environment` record is
    setup too: Claude Code rebuilds its "# Environment update" block from the copy's own session and folder
    whatever the record holds (2026-11-08), and the copy carries its own session id."""
    setup = []
    for j in range(a["bi"] + 1, sum_upto + 1):
        att = t.recs[j].get("attachment")
        if isinstance(att, dict) and att.get("type") in GENERIC_ATTACHMENTS:
            _scrub_strings(t.recs[j], setup)
    for r in a["kept"]:
        att = t.recs[r["idx"]].get("attachment")
        if isinstance(att, dict) and att.get("type") == "environment":
            _scrub_strings(t.recs[r["idx"]], setup)
    return setup


def working_folders(t, upto):
    """The working folders recorded in a copy's records. Claude Code lists them as setup, whatever the summary says."""
    return sorted({t.recs[i]["cwd"] for i in range(upto + 1) if t.recs[i].get("cwd")})


def answers_reachable(items, req_sum, req_null, working_folders=(), setup=(), in_setup=None):
    """Items whose literal answer (a path, an id, a number) is in the scrubbed request and not in the
    no-session one: a route the scrub does not cover. A working folder standing as a whole path is setup,
    not a route: on 2026-11-08 it failed two self-tests that scored 3.7% and 0.0%. A folder inside a longer
    path still counts, and an answer the agent really gives from the listing still scores in the retention.
    An answer the setup records after the boundary carry (`setup`, from setup_strings) is setup too, the
    same rule the leak check applies: on 2026-11-27 it failed four self-tests that scored 0% to 25.7%, three
    of them sessions started from another session, whose parent id Claude Code writes into the environment
    block and the instructions for messaging it. Those items' ids go into `in_setup` when a list is given,
    so the run records what was excused."""
    home = str(Path.home())
    s_low = req_sum.replace(home, "~").lower()
    n_low = req_null.replace(home, "~").lower()
    setup_low = "\n".join(str(s) for s in setup).replace(home, "~").lower()
    for w in sorted({str(w).replace(home, "~").lower() for w in working_folders}, key=len, reverse=True):
        s_low = re.sub(re.escape(w) + r"(?![\w./@-])", " ", s_low)
    out = []
    for it in items:
        lits = [x.lower() for x in literals(it["answer"])]
        if not lits or not all(x in s_low for x in lits) or all(x in n_low for x in lits):
            continue
        if all(x in setup_low for x in lits):
            if in_setup is not None:
                in_setup.append(it["id"])
            continue
        out.append(it["id"])
    return out


def canaries(strings):
    """Distinctive lines of the removed strings: for each, up to 3 of its longest lines (8 to 120
    characters). Lines survive the rendering Claude Code applies (line-number prefixes, escaping)."""
    out = []
    for s in strings:
        if TOOL_CALL_ID.match(str(s).strip()):
            continue
        lines = sorted({ln.strip() for ln in str(s).splitlines() if 8 <= len(ln.strip()) <= 120},
                       key=len, reverse=True)
        for ln in lines[:3]:
            if ln not in out and SCRUBBED not in ln:
                out.append(ln)
    return out


def signed_out(cfg):
    """True only when `claude auth status` answers loggedIn false. An answer that cannot be read is no verdict:
    the check goes on, and its own control still catches a request that was not built."""
    try:
        out = subprocess.run([cfg["claude_bin"], "auth", "status"], capture_output=True, text=True,
                             timeout=60).stdout
        return json.loads(out).get("loggedIn") is False
    except Exception:
        return False


def claude_version(cfg):
    try:
        return subprocess.run([cfg["claude_bin"], "--version"], capture_output=True, text=True,
                              timeout=60).stdout.strip()
    except Exception as e:
        return f"unknown ({e})"


MODEL_NAME = rb"claude-(opus|sonnet|haiku|fable)-(\d{1,2})(?!\d)(?:-(\d{1,2})(?!\d))?"


def knows_model(cfg, model):
    """Whether the `claude` command is recent enough for this model: its own file names that version of the model's
    family, or a later one. Whole names are not compared, because the file runs them together with other text
    ("claude-sonnet-5-5us"). None when it cannot be told: the command is not found, the model's name does not follow
    the pattern, or the file names no model of that family (a wrapper script)."""
    import mmap
    version = lambda m: (int(m.group(2)), int(m.group(3) or 0))
    found = shutil.which(os.path.expanduser(cfg["claude_bin"]))
    want = re.match(MODEL_NAME, (model or "").encode())
    if not found or not want:
        return None
    seen = False
    try:
        with open(os.path.realpath(found), "rb") as fh, mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as mm:
            for m in re.finditer(MODEL_NAME, mm):
                if m.group(1) == want.group(1):
                    seen = True
                    if version(m) >= version(want):
                        return True
    except (OSError, ValueError):
        return None
    return False if seen else None


def unknown_model_lines(cfg, models):
    """One warning when the `claude` command is older than a model the run calls."""
    unknown = [m for m in dict.fromkeys(models) if knows_model(cfg, m) is False]
    if not unknown:
        return []
    return [f"  ! The `claude` command this run uses ({claude_version(cfg)}) does not know {', '.join(unknown)}: it is "
            "older than the model. The run may still work (it passes the name on as it is), but settings Claude Code "
            "keeps per model may differ from the session's. Run `claude update`, or set `claude_bin` in the config to "
            "a newer one."]


class Caller:
    def __init__(self, cfg, run_dir, prices):
        self.cfg, self.prices = cfg, prices
        self.calls_dir = Path(run_dir) / "calls"
        self.calls_dir.mkdir(parents=True, exist_ok=True)
        self.ledger = []

    def __call__(self, label, text, model, effort=None, session=None, cut=None):
        wd, _ = work_project_dir(self.cfg)
        cmd = [self.cfg["claude_bin"], "-p"]
        if session:
            cmd += ["--resume", session]
        if cut:
            cmd += ["--resume-session-at", cut]
        cmd += CLAUDE_FLAGS + ["--model", model]
        if effort:
            cmd += ["--effort", effort]
        cmd.append(text)
        print(f"  · {label} ({model}{', ' + effort if effort else ''})", flush=True)
        started = now_iso()
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, cwd=str(wd),
                               timeout=self.cfg["call_timeout_s"])
            out, err, rc = p.stdout, p.stderr, p.returncode
        except subprocess.TimeoutExpired as e:
            out, err, rc = e.stdout or "", f"timeout after {self.cfg['call_timeout_s']}s", -1
        try:
            d = json.loads(out)
        except json.JSONDecodeError:
            d = {"is_error": True, "result": (out or "")[-4000:]}
        usage = d.get("usage") or {}
        rec = {"label": label, "model": model, "effort": effort, "session": session, "cut": cut,
               "started": started, "returncode": rc, "is_error": d.get("is_error", rc != 0),
               "usage": usage, "cost_usd_table": price_usage(self.prices, model, usage),
               "cost_usd_claude_code": d.get("total_cost_usd"), "prompt": text,
               "result": d.get("result"), "stderr": (err or "")[-4000:]}
        write_json(self.calls_dir / f"{label}.json", rec)
        self.ledger.append({k: rec[k] for k in ("label", "model", "usage", "cost_usd_table",
                                                 "cost_usd_claude_code", "is_error")})
        if rec["is_error"]:
            print(f"    ! {label} failed: {str(rec['result'])[:300]} {rec['stderr'][-300:]}", flush=True)
        return rec


# ---------------------------------------------------------------- prices

def load_prices():
    return json.loads(PRICES.read_text())


def rates_for(prices, model, prompt_tokens):
    m = prices["models"].get(model)
    if not m:
        return None
    if "tiers" in m:
        for tier in m["tiers"]:
            if tier["max_prompt_tokens"] is None or prompt_tokens <= tier["max_prompt_tokens"]:
                return tier
    return m


def price_usage(prices, model, usage):
    if not usage:
        return None
    inp = usage.get("input_tokens") or 0
    rd = usage.get("cache_read_input_tokens") or 0
    wr = usage.get("cache_creation_input_tokens") or 0
    out = usage.get("output_tokens") or 0
    r = rates_for(prices, model, inp + rd + wr)
    if not r:
        return None
    cc = usage.get("cache_creation") or {}
    w1h = cc.get("ephemeral_1h_input_tokens") or 0
    w5 = max(wr - w1h, 0)
    return round((inp * r["input"] + w5 * r["cache_write_5m"] + w1h * r["cache_write_1h"]
                  + rd * r["cache_read"] + out * r["output"]) / 1e6, 4)


def price_age_days(prices):
    return (dt.date.today() - dt.date.fromisoformat(prices["taken"])).days


def estimate(cfg, a, prices, counterfactual=True, turns=None, noise=None, reuse=False):
    """Priced estimate from the context sizes the transcript itself recorded (upper bounds:
    they include tool definitions that the replay leaves out). Measured 2026-11-06: a resumed
    call reads the cache only when its whole prompt repeats the call before it (the noise
    replay); every other call writes its full context."""
    f = a["facts"]
    sess_model = f["session_model"] or cfg["extractor_model"]
    judge = judge_model(cfg, sess_model)
    full_ctx = f["context_before_tokens"] or f["preTokens"] or 0
    sum_ctx = f["context_after_tokens"] or f["postTokens"] or 0
    calls = []

    def add(label, model, ctx, out, repeat=False):
        write, read = (0, ctx) if repeat else (ctx, 0)
        r = rates_for(prices, model, ctx)
        # Claude Code writes the prompt cache with the 1-hour TTL (measured 2026-11-06:
        # cache_creation.ephemeral_1h_input_tokens carried the whole write).
        cost = None if not r else round((write * r["cache_write_1h"] + read * r["cache_read"]
                                         + out * r["output"]) / 1e6, 4)
        calls.append({"label": label, "model": model, "context": ctx, "output": out, "usd": cost})

    if not reuse:
        add("extract", cfg["extractor_model"], full_ctx, 12000)
        add("probe_full", sess_model, full_ctx, 12000)
        add("probe_null", sess_model, 30000, 3000)
    add("probe_summary", sess_model, sum_ctx, 8000)
    add("judge_probe", judge, 35000, 8000)
    add("note", judge, 30000, 1000)
    if counterfactual:
        n_turns = min(turns or cfg["turns"], len(a["turns"]))
        for tr in a["turns"][:n_turns]:
            grow = max((tr["summary_ctx"] or sum_ctx) - sum_ctx, 0)
            add(f"cf{tr['n']}_full", sess_model, full_ctx + grow, 3000)
            if tr["n"] == 1 or (noise or cfg["noise"]) == "all":
                add(f"cf{tr['n']}_full_noise", sess_model, full_ctx + grow, 3000, repeat=True)
                add(f"judge_cf{tr['n']}_noise", judge, 30000, 1000)
            add(f"cf{tr['n']}_summary", sess_model, tr["summary_ctx"] or sum_ctx, 3000)
            add(f"judge_cf{tr['n']}", judge, 30000, 1000)
    if a["incident_msgs"]:
        add("judge_incidents", judge, 30000, 1000)
    missing = sorted({c["model"] for c in calls if c["usd"] is None})
    total = round(sum(c["usd"] or 0 for c in calls), 2)
    return {"calls": calls, "total_usd": total, "models_without_verified_price": missing,
            "prices_taken": prices["taken"], "prices_source": prices["source"],
            "prices_age_days": price_age_days(prices),
            "prices_stale": price_age_days(prices) > cfg["price_max_age_days"]}


COST_LIMIT = ("This is an estimate, not a bill. It takes the calls that really followed the compaction and adds "
              "back the history the compaction removed, at API list prices. A session that had kept its full history "
              "might have gone differently, and would have reached its auto-compact limit and compacted anyway. On a "
              "Claude subscription nothing is billed per call: read it as how much more of your usage limits the same "
              "work would have used.")


def cost_side(t, a, prices):
    """What the compaction saved, from the token counts the transcript records per API call. Method: take every
    call of the main conversation after the compaction, up to the next compaction or the end of the session,
    once each (a call streamed over several records is one call; a subagent's call is untouched by the compaction).
    Without the compaction, each would have carried the removed history too: read from the prompt cache at the
    cache-read price, or written again at the cache-write price when the gap since the previous call exceeds the
    cache's lifetime. The transcript does not record the call that wrote the summary, so its cost is estimated:
    one cached read of the history, plus the summary's length (4 characters a token) as output. On the one
    compaction where a running-cost record brackets it (2026-11-08), the unexplained remainder
    was $0.29 for an estimate of $0.23: it ran on the cache, not a cold rewrite."""
    f = a["facts"]
    removed = max((f["context_before_tokens"] or 0) - (f["context_after_tokens"] or 0), 0)
    nxt = next((j for j in t.boundaries if j > a["bi"]), len(t.recs))
    if a.get("eval_start_idx") is not None:
        nxt = min(nxt, a["eval_start_idx"])
    calls, order = {}, []
    for j in range(a["bi"] + 1, nxt):
        r = t.recs[j]
        m = r.get("message") or {}
        if r.get("type") != "assistant" or r.get("isSidechain") or not m.get("usage") or m.get("model") == "<synthetic>":
            continue
        key = m.get("id") or r.get("uuid")
        if key not in calls:
            order.append(key)
        calls[key] = r
    ttl_1h = any(((calls[k]["message"]["usage"].get("cache_creation") or {}).get("ephemeral_1h_input_tokens") or 0) > 0
                 for k in order)
    ttl = 3600 if ttl_1h else 300
    write_key = "cache_write_1h" if ttl_1h else "cache_write_5m"
    prev = parse_ts(f["last_activity_before"])
    actual = extra = 0.0
    cold, peak, unpriced, first = 0, 0, set(), None
    for k in order:
        r = calls[k]
        m = r["message"]
        ts = parse_ts(r["timestamp"])
        ctx = ctx_tokens(r)
        peak = max(peak, ctx)
        c = price_usage(prices, m["model"], m["usage"])
        rates = rates_for(prices, m["model"], ctx + removed)
        if c is None or rates is None:
            unpriced.add(m["model"])
            prev = ts
            continue
        is_cold = prev is not None and ts is not None and (ts - prev).total_seconds() > ttl
        cold += is_cold
        add = removed * (rates[write_key] if is_cold else rates["cache_read"]) / 1e6
        if first is None:
            first = {"with": c, "without": c + add,
                     "gap_h": round((ts - prev).total_seconds() / 3600, 2) if prev and ts else None}
        actual += c
        extra += add
        prev = ts
    rates = rates_for(prices, f["session_model"], f["context_before_tokens"] or 0) if f["session_model"] else None
    own = (round(((f["context_before_tokens"] or 0) * rates["cache_read"]
                  + (f["summary_chars"] or 0) / 4 * rates["output"]) / 1e6, 4) if rates else None)
    return {"calls": len(order), "cold_calls": cold, "history_removed_tokens": removed,
            "actual_usd": round(actual, 4), "extra_usd_without_compaction": round(extra, 4),
            "actual_plus_extra_usd": round(actual + extra, 4),
            "first_reply_usd_with": round(first["with"], 4) if first else None,
            "first_reply_usd_without": round(first["without"], 4) if first else None,
            "first_reply_gap_hours": first["gap_h"] if first else None,
            "peak_context_with_tokens": peak, "peak_context_without_tokens": peak + removed if order else None,
            "compaction_own_usd_estimate": own,
            "net_saved_usd": round(extra - own, 4) if own is not None else None,
            "cache_ttl_seconds": ttl, "unpriced_models": sorted(unpriced), "prices_taken": prices["taken"],
            "stopped_at_eval_line": f.get("eval_started_line"), "incident_messages_kept": len(a["incident_msgs"])}


def cost_lines(c):
    """The saving in plain language, with its limit on the same screen."""
    stop = ([f"Counted up to line {c['stopped_at_eval_line']}, where this session started evaluating itself: the calls "
             "after it are the eval's, not the session's."] if c.get("stopped_at_eval_line") else [])
    if not c["calls"]:
        return ["No call followed this compaction, so there is nothing to compare."] + stop + [COST_LIMIT]
    L = [f"Without this compaction, the {c['calls']} API call(s) that followed it would have cost about "
         f"${c['actual_plus_extra_usd']:.2f} instead of ${c['actual_usd']:.2f}: about "
         f"${c['extra_usd_without_compaction']:.2f} more. The compaction removed {c['history_removed_tokens']:,} tokens "
         f"of history from every one of them, and {c['cold_calls']} came after a break long enough for that history "
         "to have left the cache.",
         f"First reply after it ({c['first_reply_gap_hours']} hours after the last message): about "
         f"${c['first_reply_usd_with']:.2f} with the compaction, about ${c['first_reply_usd_without']:.2f} without.",
         f"Largest context these calls reached: {c['peak_context_with_tokens']:,} tokens, against about "
         f"{c['peak_context_without_tokens']:,} without the compaction."]
    if c["compaction_own_usd_estimate"] is not None:
        L.append(f"Producing the summary itself cost about ${c['compaction_own_usd_estimate']:.2f} (estimated, the "
                 f"transcript does not record that call), so the net saving is about ${c['net_saved_usd']:.2f}.")
    if c["unpriced_models"]:
        L.append(f"Left out, no price in the table: {', '.join(c['unpriced_models'])}.")
    L += stop
    L.append(COST_LIMIT)
    return L


def judge_model(cfg, session_model):
    return cfg["judge_model_alt"] if session_model == cfg["judge_model"] else cfg["judge_model"]


# ---------------------------------------------------------------- scoring

def norm(s):
    s = str(s).lower().strip()
    s = re.sub(r"[`'\"*]", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.rstrip(" .,;:")


LITERAL = re.compile(
    r"https?://[^\s,;)>\]]+"                                # URLs
    r"|[~/]?[\w.@-]+(?:/[\w.@-]+)+"                         # paths
    r"|\b[\w-]+\.(?:jsonl?|md|py|html?|css|js|ts|txt|ya?ml|toml|sh|csv)\b"  # file names
    r"|\b(?=[\w-]*\d)(?=[\w-]*[A-Za-z])[\w-]{6,}\b"         # ids mixing letters and digits
)


def literals(text):
    home = str(Path.home())
    out = []
    for m in LITERAL.findall(text or ""):
        tok = m.rstrip(".,;:").replace(home, "~")
        if tok and tok not in out:
            out.append(tok)
    return out


def exact_grade(expected, answer):
    """String check on the literals of the reference: all present = kept, some = distorted.
    Returns None when the reference holds no literal, so the item goes to the judge."""
    toks = literals(expected)
    if not toks:
        return None
    if answer is None or norm(answer) in ("", "unknown"):
        return "lost"
    a = str(answer).replace(str(Path.home()), "~").lower()
    hits = sum(1 for tok in toks if tok.lower() in a)
    return "kept" if hits == len(toks) else ("distorted" if hits else "lost")


def render_items(items, with_answers=True):
    lines = []
    for it in items:
        s = f"- [{it['id']}] ({it['category']}, severity {it['severity']}) {it['question']}"
        if with_answers:
            s += f"\n  Answer: {it['answer']}"
        lines.append(s)
    return "\n".join(lines)


def run_probe_judge(call, items, answers, judge, effort, rng):
    """Blind grading of the judged items; exact items are graded by string match."""
    sides = ["summary", "full", "null"]
    blocks, maps = [], {}
    mechanical = {it["id"] for it in items if it["answer_type"] == "exact" and literals(it["answer"])}
    for it in items:
        if it["id"] in mechanical:
            continue
        order = sides[:]
        rng.shuffle(order)
        letters = dict(zip("ABC", order))
        maps[it["id"]] = letters
        cand = "\n".join(f"  {L}: {answers[s].get(it['id'], 'UNKNOWN')}" for L, s in letters.items())
        blocks.append(f"[{it['id']}] Question: {it['question']}\n  Reference: {it['answer']}\n{cand}")
    grades = {it["id"]: {} for it in items}
    for it in items:
        if it["id"] in mechanical:
            for s in sides:
                grades[it["id"]][s] = exact_grade(it["answer"], answers[s].get(it["id"]))
            grades[it["id"]]["by"] = "string match: " + ", ".join(literals(it["answer"]))
    if blocks:
        rec = call("judge_probe", prompt("judge_probe", ITEMS="\n\n".join(blocks)), judge, effort)
        try:
            for g in parse_json(rec["result"]).get("grades", []):
                letters = maps.get(g.get("id"))
                if not letters:
                    continue
                for L, s in letters.items():
                    v = str(g.get(L, "")).lower()
                    if v in CREDIT:
                        grades[g["id"]][s] = v
                grades[g["id"]]["by"] = "judge"
                grades[g["id"]]["why"] = g.get("why")
        except Exception as e:
            print(f"    ! could not read the judge's grades: {e}")
        write_json(Path(call.calls_dir).parent / "judge_probe_labels.json", maps)
    return grades


def score_probe(items, grades):
    rows, valid = [], []
    for it in items:
        g = grades.get(it["id"], {})
        row = dict(it, summary=g.get("summary"), full=g.get("full"), null=g.get("null"),
                   graded_by=g.get("by"), why=g.get("why"))
        if not all(row[s] in CREDIT for s in ("summary", "full", "null")):
            row["status"] = "ungraded"
        elif row["full"] != "kept":
            row["status"] = "dropped: full-context agent missed it"
        elif row["null"] == "kept":
            row["status"] = "dropped: answerable without the session"
        else:
            row["status"] = "scored"
            valid.append(row)
        rows.append(row)
    wsum = sum(WEIGHT[r["severity"]] for r in valid)
    got = sum(WEIGHT[r["severity"]] * CREDIT[r["summary"]] for r in valid)
    by_cat = {}
    for r in valid:
        c = by_cat.setdefault(r["category"], {"items": 0, "kept": 0, "distorted": 0, "lost": 0})
        c["items"] += 1
        c[r["summary"]] += 1
    critical = [r["id"] for r in valid if r["severity"] == 2 and r["summary"] != "kept"]
    ungraded = sum(1 for r in rows if r["status"] == "ungraded")
    # With questions left ungraded, what is left is not the question set: 8 graded of 37 once read 100%, and the
    # full set 96.7% (2026-12-22). So there is no score, rather than one on the questions that happened to be graded.
    return rows, {
        "items_extracted": len(items), "items_scored": len(valid),
        "items_dropped": sum(1 for r in rows if r["status"].startswith("dropped")),
        "items_ungraded": ungraded,
        "retention_pct": round(100 * got / wsum, 1) if wsum and not ungraded else None,
        "critical_losses": None if ungraded else len(critical), "critical_loss_ids": critical, "by_category": by_cat,
    }


def clean_items(raw):
    items = []
    for n, it in enumerate(raw.get("items", []), 1):
        try:
            sev = int(it.get("severity", 1))
        except (TypeError, ValueError):
            sev = 1
        items.append({
            "id": f"I{n:02d}", "category": str(it.get("category", "fact")),
            "severity": min(max(sev, 0), 2), "question": str(it.get("question", "")).strip(),
            "answer": str(it.get("answer", "")).strip(),
            "answer_type": "exact" if it.get("answer_type") == "exact" else "judged",
            "evidence": str(it.get("evidence", "")).strip(),
        })
    return [i for i in items if i["question"] and i["answer"]]


def ask_answers(call, label, items, model, effort, session=None, cut=None):
    qs = "\n".join(f"[{it['id']}] {it['question']}" for it in items)
    rec = call(label, prompt("probe", QUESTIONS=qs), model, effort, session=session, cut=cut)
    try:
        return {k: str(v) for k, v in parse_json(rec["result"]).get("answers", {}).items()}
    except Exception as e:
        print(f"    ! could not read answers from {label}: {e}")
        return {}


SIDE_NAMES = {"summary": "the agent after the compaction", "full": "the agent with the full history",
              "null": "the agent with no session"}


def unanswered(items, answers):
    """The questions a side's reply gave no answer to, by side. The prompt asks for UNKNOWN when an agent does not
    know, so a missing answer means the reply was cut, failed or could not be read, not that something was forgotten."""
    out = {side: [it["id"] for it in items if it["id"] not in (got or {})] for side, got in answers.items()}
    return {side: ids for side, ids in out.items() if ids}


def judge_pair(call, label, items, message, a_text, b_text, judge, effort, rng, a_side, b_side):
    pair = [(a_side, a_text), (b_side, b_text)]
    rng.shuffle(pair)
    rec = call(label, prompt("judge_divergence", ITEMS=render_items(items), MESSAGE=message,
                             A=pair[0][1] or "(no response)", B=pair[1][1] or "(no response)"), judge, effort)
    try:
        v = parse_json(rec["result"])
        better = {"A": pair[0][0], "B": pair[1][0]}.get(str(v.get("better")).strip(), "tie")
        return {"divergence": int(v.get("divergence")), "better": better, "why": v.get("why"),
                "labels": {"A": pair[0][0], "B": pair[1][0]}}
    except Exception as e:
        print(f"    ! could not read the verdict of {label}: {e}")
        return {"divergence": None, "better": None, "why": None}


# ---------------------------------------------------------------- commands

def cmd_list(args, cfg):
    rows = []
    files = sorted(PROJECTS.glob("*/*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
    for p in files[: args.limit]:
        data = p.read_bytes()
        if b'"compact_boundary"' not in data:
            continue
        n = data.count(b'"subtype":"compact_boundary"') + data.count(b'"subtype": "compact_boundary"')
        rows.append({"session": p.stem, "project": p.parent.name, "compactions": n,
                     "modified": dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")})
    for r in rows:
        print(f"{r['modified']}  {r['session']}  {r['compactions']} compaction(s)  {r['project']}")
    if not rows:
        print(f"No compacted sessions among the {args.limit} most recent transcripts.")
    print_age(cfg)


def print_age(cfg, results_dir=None):
    """The age of the logged scores, for free, where a compaction is being chosen. Silent with nothing logged."""
    try:
        _, lines = load_log(cfg, results_dir)
    except SystemExit:
        return
    # Scores on forks stay out, as in the overview.
    rows = [r for r in overview_rows(lines, cfg)[0] if not (row_behaviour(r) or {}).get("in_fork")]
    for line in age_lines(score_age(rows, cfg), cfg):
        print(line)


def plan_data(args, cfg):
    path = find_transcript(args.transcript, args.session)
    t = Transcript(path)
    a = analyze(t, args.boundary_line)
    prices = load_prices()
    est = estimate(cfg, a, prices, counterfactual=True, turns=args.turns, noise=args.noise)
    est_probe = estimate(cfg, a, prices, counterfactual=False)
    est_reuse = estimate(cfg, a, prices, counterfactual=True, turns=args.turns, noise=args.noise, reuse=True)
    est_reuse_probe = estimate(cfg, a, prices, counterfactual=False, reuse=True)
    return path, t, a, prices, est, est_probe, est_reuse, est_reuse_probe


def print_plan(path, t, a, prices, est, est_probe, est_reuse, est_reuse_probe, cfg, args):
    f = a["facts"]
    gate = summary_gate(a["summary_text"])
    n_turns = min(args.turns or cfg["turns"], f["turns_available"])
    print(f"Transcript: {path}")
    print(f"  read {t.prefix_lines} lines, md5 of what was read {t.prefix_md5}")
    print(f"Compaction at line {a['boundary_line']} ({len(t.boundaries)} in this transcript)")
    for k in ("kind", "trigger", "preTokens", "postTokens", "compression_ratio", "precomputed", "idle_signature",
              "gap_hours", "cache_cold", "context_before_tokens", "context_after_tokens",
              "session_model", "session_effort", "claude_code_version", "turns_available", "summary_chars",
              "reattached_files", "reattached_chars", "kept_messages", "kept_reply_chars", "session_attachments"):
        print(f"  {k}: {f[k]}")
    if f["forked_from"] and f["fork_line"] and f["fork_line"] < a["boundary_line"]:
        print(f"  ! This session is a fork (a \"btw\" side session) of {f['forked_from']}: lines 1 to "
              f"{f['fork_line'] - 1} are copied from that session, and its own records start at line {f['fork_line']}. "
              "The questions are drawn from the whole history before the compaction, parent's work included, "
              "which a fork's summary may leave to the parent. Read the score as measuring both threads, not "
              "the fork's own work alone (2026-11-21: a fork scored 35.4%, with 25 of 31 questions on the parent's work).")
    if f["child_of"]:
        print(f"  Started from another session ({f['child_of']}): Claude Code writes that session's id into the "
              "environment block and the messaging instructions after a compaction, so a question on the parent's id "
              "is answered from setup, not from the summary. The self-test counts it as setup, not as a leak, and "
              "its run records it under answers_in_setup.")
    if os.environ.get("CLAUDE_CODE_SESSION_ID") == path.stem:
        print(f"  ! {FROM_EVALUATED}")
    if f["kept_reply_chars"] > cfg["kept_reply_warn_chars"]:
        print(f"  ! Claude Code kept the agent's last reply word for word after the summary "
              f"({f['kept_reply_chars']} characters). If it is a recap, a real score credits what it carries "
              "to the compaction, not to the summary alone.")
    print(f"Summary gate: {'passed' if gate['passed'] else 'FAILED'} "
          f"({gate['chars']} characters, {gate['section_markers_found']} English section names, "
          f"{gate['numbered_sections']} numbered sections)")
    if too_large_to_reopen(f, cfg):
        print(f"  ! Too large to score: {too_large_to_reopen(f, cfg)}")
    for line in unknown_model_lines(cfg, [f["session_model"], cfg["extractor_model"], judge_model(cfg, f["session_model"])]):
        print(line)
    print(f"Counterfactual window: {n_turns} turn(s) of {f['turns_available']} available")
    if n_turns == 1 and a["turns"] and len(a["turns"][0]["text"].strip()) <= cfg["replay_short_chars"]:
        msg = a["turns"][0]["text"].strip()
        print(f"  ! The replay has only one short message ({len(msg)} characters: \"{msg}\"). It adds about "
              f"${round(est['total_usd'] - est_probe['total_usd'], 2)} to the probe alone and shows little about "
              "what the agent would do differently.")
    k = at_compaction(t, a)
    print("Known from the transcript about this compaction (nothing else records the settings at that moment):")
    for key, value in k.items():
        if key != "source":
            print(f"  {key}: {value}")
    print(f"Estimate at API prices taken {est['prices_taken']} ({est['prices_source']}):")
    print(f"  probe only: ${est_probe['total_usd']}")
    print(f"  probe + counterfactual: ${est['total_usd']}")
    print(f"  reusing a self-test's questions (--reuse): probe only ${est_reuse_probe['total_usd']}, "
          f"probe + counterfactual ${est_reuse['total_usd']}")
    if est["prices_stale"]:
        print(f"  ! the price table is {est['prices_age_days']} days old: run check-pricing")
    if est["models_without_verified_price"]:
        print(f"  ! no verified price for {', '.join(est['models_without_verified_price'])}; "
              "those calls are left out of the estimate")
    print("  Upper bound: the context sizes include tool definitions the replay leaves out.")
    print(f"  {SUBSCRIPTION_NOTE}")
    print("What the compaction saved (free, from the transcript):")
    for line in cost_lines(cost_side(t, a, prices)):
        print(f"  {line}")


def cmd_plan(args, cfg):
    path, t, a, prices, est, est_probe, est_reuse, est_reuse_probe = plan_data(args, cfg)
    if args.json:
        out = {"transcript": str(path), "lines_read": t.prefix_lines, "md5_read": t.prefix_md5,
               "boundary_line": a["boundary_line"], "facts": a["facts"],
               "summary_gate": summary_gate(a["summary_text"]),
               "turns": [{"n": x["n"], "line": x["line"], "text": x["text"][:200]} for x in a["turns"]],
               "estimate_probe_only": est_probe, "estimate_with_counterfactual": est,
               "estimate_reuse_probe_only": est_reuse_probe, "estimate_reuse_with_counterfactual": est_reuse,
               "at_compaction": at_compaction(t, a), "cost_side": cost_side(t, a, prices),
               "cost_limit": COST_LIMIT, "subscription_note": SUBSCRIPTION_NOTE}
        print(json.dumps(out, indent=2, ensure_ascii=False))
    else:
        print_plan(path, t, a, prices, est, est_probe, est_reuse, est_reuse_probe, cfg, args)


def cmd_plant(args, cfg):
    path = find_transcript(args.transcript, args.session)
    a = analyze(Transcript(path), args.boundary_line)
    text = a["summary_text"]
    if args.mode == "gut":
        planted = GUT_SUMMARY
    else:
        if not args.drop:
            sys.exit("--mode drop needs at least one --drop PATTERN")
        pats = [re.compile(p, re.I) for p in args.drop]
        kept = [ln for ln in text.split("\n") if not any(p.search(ln) for p in pats)]
        print(f"Dropped {len(text.splitlines()) - len(kept)} of {len(text.splitlines())} summary lines.")
        planted = "\n".join(kept)
    Path(args.out).write_text(planted)
    print(f"Planted summary written to {args.out} ({len(planted)} characters, original {len(text)}).")


def self_test_scope(t, a):
    """The summary side's cut for the probe, and the records a self-test scrubs up to it."""
    sum_upto = max(a["setup_end_idx"], a["summary_idx"] or 0)
    cut = t.recs[sum_upto]["uuid"]
    # A kept "<synthetic>" record is never sent to the model (2026-12-02: the request was the same size with and
    # without it), so the leak check's control could never find its text and every self-test on a pair would stop.
    to_scrub = sorted({r["idx"] for r in a["kept"] if not is_synthetic(t.recs[r["idx"]])} |
                      {r["idx"] for r in a["session_attachments"] if r["idx"] <= sum_upto})
    # A record with no text would never count as scrubbed, and the run stops when one is not.
    to_scrub = [i for i in to_scrub if holds_text(t.recs[i])]
    return sum_upto, cut, to_scrub


def cmd_leak_check(args, cfg):
    """The self-test's leak check alone, free: is a gutted self-test a fair control on this compaction?"""
    path = find_transcript(args.transcript, args.session)
    t = Transcript(path)
    a = analyze(t, args.boundary_line)
    override = Path(args.summary_override).read_text() if args.summary_override else GUT_SUMMARY
    model = args.answer_model or a["facts"]["session_model"]
    sum_upto, cut, to_scrub = self_test_scope(t, a)
    copies, check, n = [], {"verdict": "not run"}, -1
    try:
        sid, p, n, removed = make_copy(cfg, t, sum_upto, summary_idx=a["summary_idx"], override=override,
                                       scrub=to_scrub)
        copies.append(p)
        print(f"Compaction at line {a['boundary_line']}: {len(to_scrub)} records to scrub, {n} scrubbed:")
        for i in to_scrub:
            r = t.recs[i]
            print(f"  line {t.lineno[i]}: {r.get('type')} {(r.get('attachment') or {}).get('type') or ''}")
        check, req_sum, req_null = leak_check(cfg, t, a, sum_upto, cut, override, sid, removed, model, copies)
        if args.items and req_sum and req_null:
            items = json.loads(Path(args.items).read_text())
            excused = []
            check["answers_reachable"] = answers_reachable(items, req_sum, req_null, working_folders(t, sum_upto),
                                                           setup_strings(t, a, sum_upto), excused)
            check["answers_in_setup"] = excused
            print(f"  item answers still in the scrubbed request: {', '.join(check['answers_reachable']) or 'none'}")
            if excused:
                print(f"  item answers found only in setup records (not a leak): {', '.join(excused)}")
    finally:
        for p in copies:
            try:
                os.remove(p)
            except FileNotFoundError:
                pass
    print(f"Verdict: {check['verdict']}")
    if args.json:
        print(json.dumps(check, indent=2, ensure_ascii=False))
    sys.exit(0 if check["verdict"] == "clean" and n == len(to_scrub)
             and not check.get("answers_reachable") else 1)


def load_log(cfg, results_dir=None):
    log = Path(results_dir or cfg["results_dir"]).expanduser() / "log.jsonl"
    lines = [json.loads(x) for x in log.read_text().splitlines() if x.strip()] if log.exists() else []
    return log, lines


def compacted_full_calls(calls, context_before, min_ratio):
    """The full-side calls whose context is far smaller than the session's, so they did not have its full history.
    Returns [{label, context}]. A call that reports no usage (a failed call) says nothing about its size."""
    out = []
    for c in calls or []:
        u = c.get("usage") or {}
        ctx = sum(u.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
        if (re.match(r"(extract|probe_full|cf\d+_full(_noise)?)$", c.get("label", "")) and ctx and context_before
                and ctx < min_ratio * context_before):
            out.append({"label": c["label"], "context": ctx})
    return out


def is_self_test(x):
    # The first self-test (2026-11-06) was logged as "planted-gut"; later ones as "planted".
    return str(x.get("label", "")).startswith("planted")


def self_test_reading(x, bar):
    """Whether one self-test's log line counts as a fair pass today, and if not, why."""
    v = x.get("self_test_passed")
    if v is None:
        return "no verdict (older run, does not count)"
    if v is False:
        return "failed"
    # `kept_messages` entered the log with the all-routes scrub and its leak check (2026-11-07):
    # a pass logged before it left the kept reply and other routes open, so it proves nothing.
    if "kept_messages" not in x:
        return "passed before every route was scrubbed (does not count)"
    r = x.get("retention_pct")
    if r is None or r > bar:
        return f"passed under an older bar, above today's {bar}% (does not count)"
    return "passed"


def fair_passes(lines, bar, session_id, boundary_line):
    """Fair self-test passes on one compaction. A pass counts only for the compaction it ran on: whether
    the scrub closes every route depends on that session (its kept reply, re-attached files, skills)."""
    return [x for x in lines if is_self_test(x) and x.get("session_id") == session_id
            and x.get("boundary_line") == boundary_line and self_test_reading(x, bar) == "passed"]


def cmd_self_test_status(args, cfg):
    """Exit 0 when a self-test passed fairly on the compaction named (session, boundary line): every
    route scrubbed, retention at or below the current bar. 1 otherwise, and 1 when no compaction is
    named: a pass on one compaction says nothing about another."""
    log, lines = load_log(cfg, args.results_dir)
    bar = cfg["self_test_max_retention_pct"]
    tests = [x for x in lines if is_self_test(x)]
    if not (args.session or args.transcript):
        print(f"{len(tests)} self-test run(s) in {log}. A self-test counts only for the compaction it ran on: "
              "name one with --session (and --boundary-line).")
        for x in tests:
            print(f"  {x.get('date')} {x.get('session_id', '')[:8]} L{x.get('boundary_line')}: retention "
                  f"{x.get('retention_pct')}%, {self_test_reading(x, bar)}")
        sys.exit(1)
    path = find_transcript(args.transcript, args.session)
    a = analyze(Transcript(path), args.boundary_line)
    sid, bl = path.stem, a["boundary_line"]
    mine = [x for x in tests if x.get("session_id") == sid and x.get("boundary_line") == bl]
    passed = fair_passes(lines, bar, sid, bl)
    print(f"Compaction {sid[:8]} line {bl}: {len(mine)} self-test run(s) in {log}; "
          f"{len(passed)} count as a fair pass.")
    for x in mine:
        print(f"  {x.get('date')}: retention {x.get('retention_pct')}%, {self_test_reading(x, bar)} "
              f"({Path(x.get('run_dir', '')).name})")
    if passed:
        print(f"Real runs on this compaction can reuse its questions: --reuse {passed[-1].get('run_dir')}")
    sys.exit(0 if passed else 1)


def run_root(run_dir):
    """The run whose questions a run used: follow --reuse back to the run that extracted them."""
    seen, d = set(), str(run_dir or "")
    while d and d not in seen:
        seen.add(d)
        try:
            nxt = json.loads((Path(d) / "run.json").read_text()).get("reuse")
        except (OSError, ValueError):
            return Path(d).name
        if not nxt:
            return Path(d).name
        d = str(nxt)
    return Path(d).name


def session_name(session_id):
    """The session's title (Claude Code's `custom-title` records), or None: not every session has one."""
    hits = sorted(PROJECTS.glob(f"*/{session_id}.jsonl"))
    if not hits:
        return None
    for line in reversed(hits[0].read_bytes().split(b"\n")):
        if b'"custom-title"' in line:
            try:
                title = json.loads(line).get("customTitle")
            except json.JSONDecodeError:
                continue
            if title:
                return str(title)
    return None


def session_label(session_id):
    name = session_name(session_id)
    return f"{name} [{session_id[:8]}]" if name else session_id[:8]


def real_reading(x, passes):
    """How a real score reads today: validated on the same questions, on other questions, or not at all."""
    roots = {run_root(p.get("run_dir")) for p in passes}
    if not passes:
        return "real score, NOT validated: no fair self-test on this compaction"
    if run_root(x.get("run_dir")) in roots:
        return "real score, validated by a fair self-test on the same questions"
    return ("real score, the compaction passed a fair self-test but on other questions; "
            "a self-test with --reuse of this run checks these")


def cmd_history(args, cfg):
    """Every logged run, grouped by compaction, with what each result can and cannot be trusted for today.
    The log lines are left as written; this reading is recomputed from them and the run folders."""
    log, lines = load_log(cfg, args.results_dir)
    bar = cfg["self_test_max_retention_pct"]
    groups = {}
    for n, x in enumerate(lines, 1):
        groups.setdefault((x.get("session_id", ""), x.get("boundary_line")), []).append((n, x))
    print(f"{len(lines)} run(s) in {log}, on {len(groups)} compaction(s).")
    for (sid, bl), xs in groups.items():
        passes = fair_passes([x for _, x in xs], bar, sid, bl)
        print(f"\n{session_label(sid)} line {bl}: "
              + (f"fair self-test passed ({len(passes)})" if passes else "NO fair self-test has passed"))
        print(f"  kind: {KIND_NAMES[kind_of(xs[-1][1])]}")
        kept = next((x for _, x in reversed(xs) if "kept_reply_chars" in x), None)
        if kept:
            print(f"  kept messages {kept['kept_messages']}, the agent's kept reply "
                  f"{kept['kept_reply_chars']} characters, re-attached files {kept.get('reattached_files')}")
        else:
            print("  kept reply not recorded for this compaction: `plan` shows it, for free")
        for n, x in xs:
            head = (f"  log line {n}, {x.get('date')}, {x.get('label')}: {x.get('retention_pct')}% of "
                    f"{x.get('items_scored')} items")
            if is_self_test(x):
                reading = "self-test, " + self_test_reading(x, bar)
            else:
                reading = real_reading(x, passes)
            notes = []
            try:
                saved = json.loads((Path(x.get("run_dir", "")) / "run.json").read_text())
                cost = saved.get("cost") or {}
                cc, tb = cost.get("actual_usd_claude_code"), cost.get("actual_usd_table")
                before = x.get("context_before_tokens") or x.get("preTokens")
                shrunk = compacted_full_calls(saved.get("calls"), before, cfg["full_side_min_context_ratio"])
                if shrunk:
                    notes.append(f"its full side was not full: {shrunk[0]['label']} carried {shrunk[0]['context']:,} tokens "
                                 f"where the session had {before:,}, so the copy compacted when reopened and its cost "
                                 f"figures (${cc} Claude Code, ${tb} price table) do not describe a full-history call")
                elif cc and tb and abs(cc - tb) > max(0.05, 0.02 * tb):
                    notes.append(f"its report's Claude Code cost figure ${cc} is wrong; the price-table "
                                 f"figure ${tb} is right")
            except (OSError, ValueError):
                notes.append("run folder not found")
            else:
                left = (saved.get("probe") or {}).get("items_ungraded")
                if left:
                    notes.append(f"{left} of {saved['probe'].get('items_extracted')} questions were never graded, so this "
                                 "score describes the others only: do not use it")
            if not is_self_test(x) and x.get("divergence_mean") is not None:
                notes.append(f"replay divergence {x.get('divergence_mean')}, noise {x.get('noise_floor')}")
            print(f"{head}: {reading}" + ("".join(f"; {m}" for m in notes)) + ".")


def cmd_tradeoff(args, cfg):
    """One compaction, both sides: what it lost (the logged real score) and what it saved (the transcript's token
    counts). Spends nothing."""
    path = find_transcript(args.transcript, args.session)
    t = Transcript(path)
    a = analyze(t, args.boundary_line)
    _, lines = load_log(cfg, args.results_dir)
    bar = cfg["self_test_max_retention_pct"]
    bl = a["boundary_line"]
    passes = fair_passes(lines, bar, path.stem, bl)
    print(f"{session_label(path.stem)}, compaction at line {bl} ({a['facts']['boundary_at']})")
    real = [x for x in lines if not is_self_test(x) and x.get("session_id") == path.stem and x.get("boundary_line") == bl]
    print("\nWhat it gave up:")
    if not real:
        print("  No real score is logged for this compaction, so the loss side is empty. `plan` prices one.")
    else:
        x = real[-1]
        cats = x.get("by_category") or {}
        total = {k: sum(c.get(k, 0) for c in cats.values()) for k in ("items", "kept", "distorted", "lost")}
        print(f"  Weighted retention {x.get('retention_pct')}% of {x.get('items_scored')} scored items "
              f"({real_reading(x, passes)}). Critical losses: {x.get('critical_losses')}.")
        print(f"  Kept {total['kept']}, distorted {total['distorted']}, lost {total['lost']} of {total['items']}.")
        for cat, c in sorted(cats.items()):
            print(f"    {cat}: {c['kept']} kept of {c['items']}")
        try:
            rows = json.loads((Path(x["run_dir"]) / "probe_scores.json").read_text())["items"]
            for r in rows:
                if r["status"] == "scored" and r["severity"] == 2 and r["summary"] != "kept":
                    print(f"  Critical, {r['summary']}: {r['question']}")
        except (OSError, ValueError, KeyError):
            print("  (the run folder with the items is not available)")
        print("  This counts everything the agent had after the compaction: the summary, and the messages and "
              "files Claude Code kept beside it. It does not measure the summary alone.")
    print("\nWhat it saved:")
    for line in cost_lines(cost_side(t, a, load_prices())):
        print(f"  {line}")


NUM_WORDS = ["None", "One", "Two", "Three", "Four", "Five", "Six", "Seven", "Eight", "Nine", "Ten", "Eleven", "Twelve"]
ORDINALS = ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth", "ninth", "tenth",
            "eleventh", "twelfth", "thirteenth", "fourteenth", "fifteenth", "sixteenth", "seventeenth",
            "eighteenth", "nineteenth", "twentieth"]


def compaction_label(i):
    """The name suffix for a session's compaction i (0-based, in transcript order). Past the twentieth it is a
    number: "later" for all of them made compactions 9 to 12 of one session read as one row four times (2026-11-17)."""
    return f"{ORDINALS[i]} compaction" if i < len(ORDINALS) else f"compaction {i + 1}"
KIND_LABELS = {"ruling": "Rulings", "decision": "Decisions", "id_path": "Exact ids and paths",
               "constraint": "Constraints", "open_task": "Open tasks", "fact": "Facts"}
OVERVIEW_WORD_LIMIT = 900        # at five compactions; each further one adds a table row
OVERVIEW_CRITICAL_SHOWN = 8      # the rest stay in each run's report.md


KIND_NAMES = {"idle_returned": "Idle, and you came back", "idle_unattended": "Idle, and nobody came back",
              "mid_work": "Mid-work, the session had grown too large", "manual": "Manual", "unknown": "Not recorded"}


def kind_of(x):
    """A log line's kind of compaction. Lines written before 2026-11-08 have no `kind`: only what they recorded is used."""
    if x.get("kind"):
        return x["kind"]
    if x.get("trigger") == "manual":
        return "manual"
    return "idle_returned" if x.get("idle_signature") else "unknown"


def plain_name(session_id):
    name = session_name(session_id)
    if not name:
        return session_id[:8]
    # A session title's leading status mark and its " — subtitle" are dropped: the table needs a short name.
    return re.sub(r"^[^\w\[(]+", "", name).split(" — ")[0].strip()


def overview_rows(lines, cfg):
    """Which runs an overview may count: for each compaction, the latest real score a fair self-test vouches
    for on the same questions. Anything else is left out and named, because an unvalidated score could not be
    told from an empty summary. Returns (rows in log order, [(compaction label, why left out)])."""
    bar = cfg["self_test_max_retention_pct"]
    groups, pairs = {}, []
    for n, x in enumerate(lines, 1):
        # Arms of a pair are copies compacted for an experiment, not compactions that happened: pair-report reads them.
        pid = (x.get("pair") or {}).get("id")
        if pid:
            if pid not in pairs:
                pairs.append(pid)
            continue
        groups.setdefault((x.get("session_id", ""), x.get("boundary_line")), []).append((n, x))
    rows, left_out = [], [(f"pair {pid}", "paired copies, an experiment rather than a compaction that happened: "
                                           "see pair-report") for pid in pairs]
    for (sid, bl), xs in groups.items():
        passes = fair_passes([x for _, x in xs], bar, sid, bl)
        roots = {run_root(p.get("run_dir")) for p in passes}
        reals = [(n, x) for n, x in xs if not is_self_test(x)]
        good = [(n, x) for n, x in reals if run_root(x.get("run_dir")) in roots]
        if good:
            rows.append({"n": good[-1][0], "x": good[-1][1], "sid": sid, "line": bl})
        else:
            left_out.append((f"{plain_name(sid)}, line {bl} [{sid[:8]}]",
                             "its real score is not validated by a fair self-test on the same questions" if reals
                             else "no real score yet"))
    rows.sort(key=lambda r: r["n"])
    per_session = {}
    for r in rows:
        per_session.setdefault(r["sid"], []).append(r)
    for r in rows:
        # Ordinals follow the compactions' order in the transcript, not the order they were scored in.
        same = sorted(per_session[r["sid"]], key=lambda s: s["line"] or 0)
        r["name"] = plain_name(r["sid"])
        if len(same) > 1:
            r["name"] += f", {compaction_label(same.index(r))}"
    return rows, left_out


# ---------------------------------------------------------------- how old a score is
#
# Claude Code changes what a compaction keeps, so a score describes the behaviour that made it. Versions are too
# many to group by (19 in 11 weeks on one machine), and some changes reach people gradually, so the behaviour is
# read from the transcript: the kinds of records Claude Code puts back before the agent's first reply. Nothing
# here names a change in advance. A kind of record counts as changed when the latest compactions nearly all have
# it, or nearly all lack it, and an earlier stretch of scores was clearly the other way. What leaves no trace (how
# the summary is written, when a compaction fires) is invisible here, so newer versions are pointed out as well.

INSTRUCTED = "summary_instructions"     # not a record: the summary has the heading the user's instructions ask for
COMES_BACK = {INSTRUCTED: ("summaries now follow your own instructions", "summaries no longer follow your own instructions"),
              "file": ("recent files are put back", "recent files are no longer put back"),
              "compact_file_reference": ("pointers to files are left", "pointers to files are no longer left"),
              "invoked_skills": ("the skills in use are put back", "the skills in use are no longer put back"),
              "task_status": ("background tasks are listed", "background tasks are no longer listed")}


def has_heading(text, heading):
    """Whether a summary has this heading on a line of its own. The words inside a sentence do not count: a session
    about compaction mentions them."""
    return bool(heading) and re.search(rf"(?im)^[ \t]*(?:#+[ \t]*|\d+\.[ \t]*)?\**{re.escape(heading)}\**:?\**[ \t]*$",
                                       text or "") is not None


def compactions_in(path, only_line=None, heading=None):
    """Each compaction of a transcript, read quickly: when, which version, what came back before the first reply, and
    whether the summary has the heading that the user's own instructions ask for."""
    out, cur, first_id = [], None, None
    with open(path, "rb") as fh:
        for n, raw in enumerate(fh, 1):
            if first_id is None:
                m = re.search(rb'"sessionId":\s*"([^"]+)"', raw)
                first_id = m.group(1).decode() if m else None
            if cur is None and b"compact_boundary" not in raw:
                continue
            try:
                d = json.loads(raw)
            except ValueError:
                continue
            if d.get("type") == "system" and d.get("subtype") == "compact_boundary":
                cur = None
                if only_line is None or n == only_line:
                    cur = {"uuid": d.get("uuid"), "line": n, "at": d.get("timestamp") or "", "version": d.get("version"),
                           "types": set(), "in_fork": first_id not in (None, d.get("sessionId"))}
                    out.append(cur)
            elif cur is not None and d.get("type") == "attachment":
                ty = (d.get("attachment") or {}).get("type")
                if ty not in GENERIC_ATTACHMENTS | USER_ATTACHMENTS:
                    cur["types"].add(ty)
            elif cur is not None and d.get("isCompactSummary"):
                if has_heading(text_of(d), heading):
                    cur["types"].add(INSTRUCTED)
            elif cur is not None and d.get("type") == "assistant" and not d.get("isSidechain"):
                cur = None
                if only_line is not None:
                    break
    return out


def latest_compactions(cfg, n):
    """The n latest compactions on this computer, newest last. The eval's own copies do not count, and a compaction
    copied into a fork counts once."""
    own = PROJECTS / slug(Path(cfg["work_dir"]).resolve())
    files = sorted((p for p in PROJECTS.glob("*/*.jsonl") if p.parent != own), key=lambda p: p.stat().st_mtime, reverse=True)
    found = {}
    for p in files:
        if len(found) >= n:
            oldest = parse_ts(sorted(c["at"] for c in found.values())[-n])
            if oldest and p.stat().st_mtime < oldest.timestamp():
                break   # nothing in an older file can be more recent
        try:
            for c in compactions_in(p, heading=cfg.get("instructions_heading")):
                if parse_ts(c["at"]):
                    found.setdefault(c["uuid"] or (p.name, c["line"]), c)
        except (OSError, ValueError):
            continue
    return sorted(found.values(), key=lambda c: c["at"])[-n:]


def row_behaviour(row, heading=None):
    """What came back after a scored compaction: from its transcript, else from what the run recorded, else None."""
    x = row["x"]
    for p in sorted(PROJECTS.glob(f"*/{row['sid']}.jsonl"))[:1]:
        try:
            got = compactions_in(p, row["line"], heading)
            if got:
                return got[0]
        except OSError:
            pass
    if x.get("comes_back") is not None and x.get("boundary_at"):
        return {"at": x["boundary_at"], "version": x.get("claude_code_version"), "types": set(x["comes_back"]),
                "in_fork": bool(x.get("in_fork"))}
    # Lines logged before December 2026: the run folder lists what came back, along with anything attached later on.
    try:
        run = json.loads((Path(x["run_dir"]) / "run.json").read_text())
        f = run["facts"]
        return {"at": f["boundary_at"], "version": f.get("claude_code_version"),
                "types": ({a["type"] for a in run["session_attachments"]} - USER_ATTACHMENTS)
                | ({"file"} if f.get("reattached_files") else set()),
                "in_fork": bool(f.get("forked_from") and (f.get("fork_line") or 0) < (row["line"] or 0))}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def version_key(v):
    return tuple(int(n) for n in re.findall(r"\d+", v or "")[:3])


def what_changed(scored, recent, window):
    """{kind of record: is it there today} for each kind whose presence changed between the scores and now."""
    if len(recent) < 5:
        return {}
    everything = sorted([b for b in scored if b], key=lambda b: b["at"])
    size = min(window, len(everything))
    if size < 5:
        size = len(everything)
    changed = {}
    for ty in sorted(set().union(*(b["types"] for b in everything + recent))) if everything else []:
        now = sum(ty in b["types"] for b in recent) / len(recent)
        if 0.1 < now < 0.9:
            continue
        spans = [everything[i:i + size] for i in range(len(everything) - size + 1)]
        if any(abs(sum(ty in b["types"] for b in span) / len(span) - now) >= 0.5 for span in spans):
            changed[ty] = now > 0.5
    return changed


def score_age(rows, cfg):
    """How the scored compactions compare with the latest ones on this computer. Marks each row `like_today`."""
    recent = latest_compactions(cfg, cfg["recent_window"])
    for r in rows:
        r["behaviour"] = row_behaviour(r, cfg.get("instructions_heading"))
    changed = what_changed([r["behaviour"] for r in rows], recent, cfg["recent_window"])
    for r in rows:
        b = r["behaviour"]
        r["like_today"] = bool(b) and all((ty in b["types"]) == there for ty, there in changed.items())
    if not changed:
        for r in rows:
            r["like_today"] = True
    scored = [version_key(r["x"].get("claude_code_version")) for r in rows]
    newest = max(scored, default=())
    return {"recent": recent, "changed": changed, "like": sum(r["like_today"] for r in rows), "of": len(rows),
            "unknown": sum(r["behaviour"] is None for r in rows) if changed else 0,
            "instructed": (sum(INSTRUCTED in c["types"] for c in recent),
                           sum(INSTRUCTED in (r["behaviour"] or {}).get("types", ()) for r in rows)),
            "newest_scored": ".".join(map(str, newest)),
            "newer": sum(version_key(c["version"]) > newest for c in recent) if newest else 0}


def age_lines(age, cfg):
    """The age of the scores, in plain words, or [] when there is nothing to say."""
    recent = age["recent"]
    if not age["of"] or len(recent) < 5:
        return []
    vs = sorted({c["version"] for c in recent if c["version"]}, key=version_key)
    span = "an unrecorded version" if not vs else vs[0] if len(vs) == 1 else f"{vs[0]} to {vs[-1]}"
    out = []
    if age["changed"]:
        what = "; ".join(COMES_BACK.get(ty, (f"`{ty}` records now appear", f"`{ty}` records no longer appear"))[0 if there else 1]
                         for ty, there in age["changed"].items())
        out.append(f"Compaction changed on this computer: {what}. {age['like']} of your {age['of']} scores come from "
                   f"compactions that behaved like your last {len(recent)} (Claude Code {span}).")
    else:
        out.append(f"Your {age['of']} score{'s' if age['of'] != 1 else ''} and your last {len(recent)} compactions "
                   f"(Claude Code {span}) show no difference in what comes back afterwards.")
    with_recent, with_scored = age.get("instructed") or (0, 0)
    if with_recent + with_scored and INSTRUCTED not in age["changed"]:
        out.append(f"{with_recent} of the last {len(recent)} compactions were summarised with your own instructions, against "
                   f"{with_scored} of the {age['of']} scored: the two are not told apart yet, so compare with care.")
    if age.get("unknown"):
        out.append(f"{age['unknown']} more could not be read, so they count in neither group.")
    if age["like"] < cfg["min_scores_to_conclude"]:
        need = cfg["min_scores_to_conclude"] - age["like"]
        out.append(f"That is too few to conclude on what you get today: score about {need} more recent "
                   f"compaction{'s' if need != 1 else ''} before relying on older results.")
    if age["newer"]:
        out.append(f"{age['newer']} of the last {len(recent)} ran on a version newer than any you scored (the newest is "
                   f"{age['newest_scored']}). A change in how the summary is written leaves no trace to compare, so check "
                   "Claude Code's change list, or score one of them.")
    return out


def overview_transcript(row):
    """The row's transcript, or None when it is gone or unreadable."""
    hits = sorted(PROJECTS.glob(f"*/{row['sid']}.jsonl"))
    try:
        return Transcript(hits[0]) if hits else None
    except (SystemExit, OSError, ValueError, KeyError):
        return None


def overview_cost(row, prices, t):
    """The saving for one row: recomputed from the transcript, so a correction to the method reaches lines already
    logged (they counted the eval's own calls until 2026-11-08); from the log only when the transcript is gone."""
    try:
        if t is not None:
            return cost_side(t, analyze(t, row["line"]), prices)
    except (SystemExit, OSError, ValueError, KeyError):
        pass
    return row["x"].get("cost_side")


def overview_fork(row, t):
    """The parent's id when the row's compaction is in a forked ("btw") session, after the fork point: its
    questions then cover the parent's work too, so its score does not measure the fork's compaction alone and
    stays out of the totals. Read from the transcript, else from the run's facts (logged since 2026-11-26)."""
    if t is not None:
        ff, fl = t.forked_from, t.fork_line
    else:
        try:
            f = json.loads((Path(row["x"]["run_dir"]) / "run.json").read_text()).get("facts", {})
        except (OSError, ValueError, KeyError):
            return None
        ff, fl = f.get("forked_from"), f.get("fork_line")
    return ff if ff and fl and fl < (row["line"] or 0) else None


def build_overview(lines, cfg):
    """A plain-language report across every logged compaction, in the shape approved on 2026-11-08: conclusion first, session names, what
    each kind of thing kept, what it means per setting, and what the data cannot support."""
    rows, left_out = overview_rows(lines, cfg)
    if not rows:
        L = ["# What your compactions gave up and what they saved", "",
             "No compaction has a validated real score yet, so there is nothing to report across compactions. "
             "A score counts here once a fair self-test has passed on the same questions."]
        if left_out:
            L += ["", "Left out:"] + [f"- {name}: {why}." for name, why in left_out]
        return "\n".join(L) + "\n"

    prices = load_prices()
    for r in rows:
        t = overview_transcript(r)
        r["cost"] = overview_cost(r, prices, t)
        r["fork"] = overview_fork(r, t)
        r["cats"] = r["x"].get("by_category") or {}
        r["tot"] = {k: sum(c.get(k, 0) for c in r["cats"].values()) for k in ("items", "kept", "distorted", "lost")}
    # Forks are shown apart: their questions cover the parent's work too (2026-11-21: 25 of a fork's 31 questions).
    forks = [r for r in rows if r["fork"]]
    rows = [r for r in rows if not r["fork"]]
    if not rows:
        return ("# What your compactions gave up and what they saved\n\nEvery validated score is on a forked session, "
                "whose questions cover its parent's work too, so there is no total to report.\n")
    tot = {k: sum(r["tot"][k] for r in rows) for k in ("items", "kept", "distorted", "lost")}
    missing = tot["distorted"] + tot["lost"]
    critical = sum(r["x"].get("critical_losses") or 0 for r in rows)
    priced = [r for r in rows if r["cost"] and r["cost"].get("calls") and r["cost"].get("net_saved_usd") is not None]
    net = sum(r["cost"]["net_saved_usd"] for r in priced)
    n = len(rows)
    age = score_age(rows, cfg)
    split = bool(age["changed"]) and age["like"] < n
    idle = [r for r in rows if kind_of(r["x"]) in ("idle_returned", "idle_unattended")]

    def headline(rs, opening):
        t = {k: sum(r["tot"][k] for r in rs) for k in ("items", "kept", "distorted", "lost")}
        crit = sum(r["x"].get("critical_losses") or 0 for r in rs)
        saved = sum(r["cost"]["net_saved_usd"] for r in rs if r in priced)
        return (f"**{opening}, the agent kept {t['kept']} of the {t['items']} things that mattered, blurred {t['distorted']} "
                f"and lost {t['lost']}, and the compactions saved about ${saved:.0f} of API-priced work on what followed. "
                f"{NUM_WORDS[crit] if crit < len(NUM_WORDS) else crit} of the {t['distorted'] + t['lost']} blurred or lost "
                "items would have led to a wrong action.**")

    count = lambda k: f"{k} compaction{'s' if k != 1 else ''}"
    if not split:
        head = headline(rows, f"Across {count(n)}")
    else:
        like, older = [r for r in rows if r["like_today"]], [r for r in rows if not r["like_today"] and r["behaviour"]]
        head = (headline(like, f"Across the {count(len(like))} that behaved like the ones you get today")
                if len(like) >= cfg["min_scores_to_conclude"] else
                f"**Only {len(like)} of your {n} scores come from compactions that behave like the ones you get today: too few "
                "to conclude.**")
        if older:
            head += "\n\n" + headline(older, f"Earlier behaviour, for reference only: across {count(len(older))}").replace("**", "")
    L = ["# What your compactions gave up and what they saved", "",
         f"*Generated {dt.date.today().isoformat()} from the compaction log. Length limit: {OVERVIEW_WORD_LIMIT} words at five "
         f"compactions, one more table row for each further one, and at most {OVERVIEW_CRITICAL_SHOWN} critical items listed.*",
         "", head, ""]
    lines_age = age_lines(age, cfg)
    if lines_age:
        L += ["## How old these scores are", "", " ".join(lines_age), ""]
    kind = ("All are idle compactions" if len(idle) == n else f"{len(idle)} of the {n} are idle compactions")
    L += [f"{kind}: Claude Code compacted a long session while you were away from it. The log does not record a setting "
          "being varied between them, so none shows which setting is better.", ""]

    L += ["## The five compactions" if n == 5 else "## The compactions", "",
          "| Session | " + ("Like today's | " if split else "")
          + "History removed (tokens) | Kept | Score | Critical | Net saved | First reply, with / without |",
          "|---|---|---|---|---|---|---|" + ("---|" if split else "")]
    for r in rows:
        c, x = r["cost"], r["x"]
        have = c and c.get("calls")
        first = f"| {r['name']} | " + (("yes | " if r["like_today"] else "no | " if r["behaviour"] else "unknown | ") if split else "")
        L.append(first + (f"{c['history_removed_tokens']:,} | " if have else "not available | "))
        L[-1] += (f"{r['tot']['kept']} of {r['tot']['items']} | {x.get('retention_pct'):g}% | {x.get('critical_losses')} | "
                  + (f"${c['net_saved_usd']:.2f} | ${c['first_reply_usd_with']:.2f} / ${c['first_reply_usd_without']:.2f} |"
                     if have and c.get("net_saved_usd") is not None else "not available | not available |"))
    L += ["", "*Score* counts important items more. *Critical* means forgetting it causes a wrong action. *Net saved* is the "
          "extra cost of the later calls with the full history, minus an estimate of what writing the summary cost.", ""]

    by_kind = {}
    for r in rows:
        by_kind.setdefault(kind_of(r["x"]), []).append(r)
    if len(by_kind) > 1:
        L += ["## By kind of compaction", "", "| Kind | Compactions | Kept | Score | Critical |", "|---|---|---|---|---|"]
        for k, rs in by_kind.items():
            scores = [r["x"].get("retention_pct") or 0 for r in rs]
            L.append(f"| {KIND_NAMES[k]} | {len(rs)} | {sum(r['tot']['kept'] for r in rs)} of {sum(r['tot']['items'] for r in rs)} | "
                     f"{min(scores):g}% to {max(scores):g}% | {sum(r['x'].get('critical_losses') or 0 for r in rs)} |")
        L += ["", "Too few compactions per kind to call this a difference between kinds until there are about five of each.", ""]

    kinds = {}
    for r in rows:
        for cat, c in r["cats"].items():
            d = kinds.setdefault(cat, {"items": 0, "kept": 0, "items_today": 0, "kept_today": 0})
            for key in ("items", "kept"):
                d[key] += c.get(key, 0)
                d[key + "_today"] += c.get(key, 0) if r["like_today"] else 0
    ordered = sorted(kinds.items(), key=lambda kv: (-kv[1]["kept"] / max(kv[1]["items"], 1), kv[0]))
    label = lambda cat: KIND_LABELS.get(cat, cat.replace("_", " ").capitalize())
    share = lambda kept, items: f"{kept} of {items} ({100 * kept / items:.0f}%)" if items else "none"
    if split:
        L += ["## What survives, by kind", "", "| Kind | Like today's | All scores |", "|---|---|---|"]
        L += [f"| {label(cat)} | {share(c['kept_today'], c['items_today'])} | {share(c['kept'], c['items'])} |" for cat, c in ordered]
    else:
        L += ["## What survives, by kind", "", "| Kind | Kept |", "|---|---|"]
        L += [f"| {label(cat)} | {share(c['kept'], c['items'])} |" for cat, c in ordered]
    best = [label(cat) for cat, c in ordered if c["kept"] == c["items"]]
    worst = label(ordered[-1][0])
    note = ("Over all the scores: " if split else "") + (f"{' and '.join(best)} survived every time. " if best else "")
    if len(ordered) > 1:
        note += f"{worst} fared worst."
    L += ["", note.strip(), ""]

    crit_items = []
    for r in sorted(rows, key=lambda r: not r["like_today"]):   # today's behaviour first: only some are shown
        try:
            items = json.loads((Path(r["x"]["run_dir"]) / "probe_scores.json").read_text())["items"]
        except (OSError, ValueError, KeyError):
            continue
        for it in items:
            if it["status"] == "scored" and it["severity"] == 2 and it["summary"] != "kept":
                crit_items.append((r["name"], it["summary"], it["question"]))
    word = {"lost": "lost", "distorted": "blurred"}
    L += ["## The four critical items" if len(crit_items) == 4 else "## The critical items", ""]
    L += [f"- **{name}** {word.get(g, g)} the answer to: {q}" for name, g, q in crit_items[:OVERVIEW_CRITICAL_SHOWN]]
    if len(crit_items) > OVERVIEW_CRITICAL_SHOWN:
        L.append(f"- And {len(crit_items) - OVERVIEW_CRITICAL_SHOWN} more, in each run's report.")
    if not crit_items:
        L.append("None.")
    L.append("")

    runs = {}
    replays = []
    incidents = {"n": 0, "of": 0}
    for r in rows:
        x = r["x"]
        if x.get("divergence_mean") is not None and x.get("noise_floor") is not None:
            replays.append((x["divergence_mean"], x["noise_floor"]))
        try:
            run_json = json.loads((Path(x["run_dir"]) / "run.json").read_text())
            inc = run_json.get("incidents")
            if inc:
                # Messages after the session started evaluating itself are the eval's, so they do not count.
                keep = min(inc["messages"], (r["cost"] or {}).get("incident_messages_kept", inc["messages"]))
                incidents["n"] += sum(1 for f in inc.get("flags", [])[:keep] if f.get("incident") in ("restate", "correct"))
                incidents["of"] += keep
        except (OSError, ValueError, KeyError):
            pass
    L += ["## How the agent behaved afterwards", ""]
    sentence = []
    if replays:
        above = sum(1 for d, nf in replays if d > nf)
        prefix = (f"On the {len(replays)} compactions with a replay, the compacted agent differed" if above == len(replays)
                  else f"On {above} of the {len(replays)} compactions with a replay, the compacted agent differed")
        sentence.append(f"{prefix} from the full-history agent more than two runs of the same agent differ "
                        f"({min(d for d, _ in replays):.1f} to {max(d for d, _ in replays):.1f} on a 0 to 3 scale, against "
                        f"{min(nf for _, nf in replays):g} to {max(nf for _, nf in replays):.1f}).")
    if incidents["of"]:
        sentence.append(f"{incidents['n']} later message{'s' if incidents['n'] != 1 else ''} of {incidents['of']} "
                        "had to restate something.")
    L += [" ".join(sentence) or "No replay or later messages were judged.", ""]

    L += ["## What this means for each setting", ""]
    if split:
        L += ["*Over all the scores, earlier behaviour included.*", ""]
    pidle = [r for r in idle if r in priced]
    if pidle:
        gains = [r["cost"]["first_reply_usd_without"] - r["cost"]["first_reply_usd_with"] for r in pidle]
        nets = [r["cost"]["net_saved_usd"] for r in pidle]
        L += [f"**`idleCompaction`** (compact a long session after a break). The gain: ${min(gains):.2f} to ${max(gains):.2f} "
              f"less on the first reply back, and ${min(nets):.2f} to ${max(nets):.2f} net over what followed. The price: "
              f"about {100 * missing / max(tot['items'], 1):.0f}% of the items blurred or lost ({missing} of {tot['items']}). "
              "Turning it off keeps the full history after a break, at the \"without\" column's price. Nothing here shows the "
              "full-history session would have gone better.", ""]
    else:
        L += ["**`idleCompaction`** (compact a long session after a break). No idle compaction is priced here.", ""]
    if idle:
        L += [f"**`CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS`** (the size from which idle compaction runs). All {len(idle)} idle "
              f"compactions were at {min(r['x'].get('preTokens') or 0 for r in idle):,} tokens or more, so this says nothing "
              "about smaller sessions.", ""]
    size = [r for r in rows if kind_of(r["x"]) == "mid_work"]
    if size:
        pts = [r["x"].get("preTokens") or 0 for r in size]
        L += [f"**`autoCompactWindow`** (how large a session grows before compacting for size). {len(size)} of the {n} compacted "
              f"for size, at {min(pts):,} to {max(pts):,} tokens; the log does not compare windows.", ""]
    else:
        L += [f"**`autoCompactWindow`** (how large a session grows before compacting for size). None of the {n} compacted for "
              "size, so there is no evidence here.", ""]

    no_at = sum(1 for x in lines if "at_compaction" not in x)
    L += ["## What the data cannot support", "",
          "- **Which setting to choose.** Nothing was compared under two settings.",
          "- **Other kinds of compaction.** Only idle ones were scored." if len(idle) == n else
          f"- **Other kinds of compaction.** {n - len(idle)} of the {n} are not idle; too few to compare the kinds.",
          "- **The summary alone.** Each score counts everything the agent had: the summary, and the messages and files "
          "Claude Code kept beside it.",
          (f"- **Whether a loss cost anything in practice.** Apart from those {incidents['of']} messages, the eval does not "
           "follow what the session did next." if incidents["of"] else
           "- **Whether a loss cost anything in practice.** The eval does not follow what the session did next."),
          f"- **Precise percentages.** One user, {n} compaction{'s' if n != 1 else ''}, {tot['items']} items, one extraction "
          "choosing the questions, one judge grading once. A kind with few items moves several points on one item.",
          "- **The dollar figures as bills.** They are estimates at API list prices, on the calls that really happened. A session "
          "keeping its full history might have gone differently, and would have reached its auto-compact limit and compacted "
          "anyway. On a subscription nothing is billed per call.",
          "- **The settings written in the log.** They were read when each eval ran, not when the compaction ran"
          + (f"; {no_at} of the {len(lines)} log lines have nothing else, so their settings may be wrong for the compaction." if no_at
             else "; each line also records what its transcript proves."), ""]

    if forks:
        L += ["## Forks, shown apart", "",
              f"{len(forks)} validated score{'s are' if len(forks) != 1 else ' is'} on a forked (\"btw\") session, whose "
              "transcript starts with the parent session's records. The questions are drawn from that whole history, the "
              "parent's work included, which a fork's summary may leave to the parent. So these scores measure both threads, "
              "not the fork's compaction alone, and they are not in the totals above.", ""]
        L += [f"- **{r['name']}** (fork of {plain_name(r['fork'])}): kept {r['tot']['kept']} of {r['tot']['items']}, "
              f"score {r['x'].get('retention_pct'):g}%, {r['x'].get('critical_losses')} critical." for r in forks] + [""]

    if left_out:
        L += ["## Compactions left out", ""] + [f"- {name}: {why}." for name, why in left_out] + [""]

    tests = [x for x in lines if is_self_test(x)]
    bar = cfg["self_test_max_retention_pct"]
    fair = [x for x in tests if self_test_reading(x, bar) == "passed"]
    failed = [x for x in tests if self_test_reading(x, bar) == "failed"]
    older = len(tests) - len(fair) - len(failed)
    reals = [x for x in lines if not is_self_test(x)]
    rng = (f", between {min(x['retention_pct'] for x in fair):g}% and {max(x['retention_pct'] for x in fair):g}%"
           if fair else "")
    L += [f"## The {len(lines)} runs behind this", "",
          f"{len(reals)} real scores ({n} in the totals, " + (f"{len(forks)} on forks shown apart, " if forks else "")
          + f"the other {len(reals) - n - len(forks)} superseded or not validated) and {len(tests)} "
          f"self-tests. Of those self-tests, {len(fair)} are fair passes{rng}, and each of the {n + len(forks)} scores rests on one. "
          f"{len(failed)} failed and {older} date from before the test was fair; they do not count."]
    return "\n".join(L) + "\n"


def cmd_overview(args, cfg):
    """Plain-language report across every compaction logged so far. Spends nothing."""
    _, lines = load_log(cfg, args.results_dir)
    text = build_overview(lines, cfg)
    if args.out:
        Path(args.out).write_text(text)
        print(f"Overview written to {args.out} ({len(text.split())} words).")
    else:
        print(text, end="")


def cmd_check_pricing(args, cfg):
    prices = load_prices()
    print(f"Table taken {prices['taken']} ({price_age_days(prices)} days ago) from {prices['source']}")
    try:
        with urllib.request.urlopen(prices["source"], timeout=30) as r:
            page = r.read().decode("utf-8", "replace")
    except Exception as e:
        sys.exit(f"Could not fetch the pricing page: {e}")
    for model in prices["models"]:
        name = " ".join(w.capitalize() for w in model.replace("claude-", "").split("-")[:1])
        ver = ".".join(model.split("-")[2:])
        rows = [ln.strip() for ln in page.splitlines() if name in ln and ver in ln and "|" in ln]
        print(f"\n{model}  table: {json.dumps(prices['models'][model])}")
        for ln in rows[:4]:
            print(f"  live: {ln}")
        if not rows:
            print("  live: no table row found for this model; check the page by hand")
    print("\nEdit prices.json (values and the 'taken' date) if the live rows differ.")


def cmd_run(args, cfg):
    path = find_transcript(args.transcript, args.session)
    t = Transcript(path)
    if os.environ.get("CLAUDE_CODE_SESSION_ID") == path.stem and not args.from_evaluated_session:
        sys.exit(f"Nothing was run. {FROM_EVALUATED} --from-evaluated-session runs anyway.")
    a = analyze(t, args.boundary_line)
    f = a["facts"]
    pair = pair_tag = None
    if args.pair:
        # An arm of a pair: its own compaction only, its history still the pair's, and a real score only on the
        # pair's one question set, so the two arms differ by their compaction alone.
        pair = load_pair(args.pair)
        arm_name, arm = pair_arm(pair, path.stem)
        if a["boundary_line"] != arm["boundary_line"]:
            sys.exit(f"Arm {arm_name}'s compaction is at line {arm['boundary_line']}; score that one.")
        if prefix_hash(path, arm["n_prefix"]) != arm["prefix_md5"]:
            sys.exit(f"Arm {arm_name}'s history before its compaction no longer matches the pair's: the copy changed.")
        if args.summary_override is None:
            if not args.reuse:
                sys.exit("A paired arm is scored on the pair's one question set: pass --reuse <the self-test's folder>.")
            src = json.loads((Path(args.reuse) / "run.json").read_text())
            if (src.get("pair") or {}).get("id") != pair["id"]:
                sys.exit("--reuse must name a run of this same pair, so both arms answer the same questions.")
        pair_tag = {"id": pair["id"], "arm": arm_name, "dir": str(Path(args.pair).expanduser())}
    gate = summary_gate(a["summary_text"])
    if not gate["passed"] and not args.force:
        sys.exit("Summary gate failed: the compaction's summary does not look like a summary "
                 f"({gate['chars']} characters, {gate['section_markers_found']} English section names, "
          f"{gate['numbered_sections']} numbered sections). "
                 "Scoring it would measure the wrong thing. --force runs anyway.")
    if too_large_to_reopen(f, cfg) and not args.force:
        sys.exit(f"Nothing was run. {too_large_to_reopen(f, cfg)} --force runs anyway.")
    prices = load_prices()
    sess_model = args.answer_model or f["session_model"]
    if not sess_model:
        sys.exit("The session model could not be read from the transcript; pass --answer-model.")
    sess_effort = args.answer_effort or f["session_effort"]
    judge = judge_model(cfg, sess_model)
    override = Path(args.summary_override).read_text() if args.summary_override else None
    label = args.label or ("planted" if override is not None else "real")
    strip = override is not None and not args.keep_reattached
    do_cf = args.counterfactual == "yes"
    if strip and do_cf:
        sys.exit("The self-test scrubs the user's message that turn 1 replies to, so it runs the probe only: "
                 "use --counterfactual no.")
    validated_by = None
    if override is None:
        # A real score is trusted only once a gutted summary has scored low on the same compaction.
        _, logged = load_log(cfg, args.results_dir)
        passes = fair_passes(logged, cfg["self_test_max_retention_pct"], path.stem, a["boundary_line"])
        if pair and not passes:
            passes = pair_passes(logged, cfg["self_test_max_retention_pct"], pair)
        if passes:
            validated_by = passes[-1].get("run_dir")
        elif not args.unvalidated:
            sys.exit(f"No fair self-test has passed on this compaction ({path.stem[:8]}, line "
                     f"{a['boundary_line']}), so its real score could not be trusted. Run the self-test first "
                     "(plant --mode gut, then run --summary-override <file> --counterfactual no), then this "
                     "run with --reuse <the self-test's folder>. --unvalidated runs anyway; the log marks it.")
    n_turns = min(args.turns or cfg["turns"], len(a["turns"])) if do_cf else 0
    noise_mode = args.noise or cfg["noise"]
    rng = random.Random(args.seed)

    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M")
    run_dir = Path(args.results_dir or cfg["results_dir"]) / "runs" / \
        f"{stamp}_{path.stem[:8]}_L{a['boundary_line']}_{label}"
    run_dir.mkdir(parents=True, exist_ok=False)
    call = Caller(cfg, run_dir, prices)
    est = estimate(cfg, a, prices, counterfactual=do_cf, turns=args.turns, noise=noise_mode,
                   reuse=bool(args.reuse))
    run = {"started": now_iso(), "label": label, "transcript": str(path), "session_id": path.stem,
           "lines_read": t.prefix_lines, "md5_read": t.prefix_md5, "boundary_line": a["boundary_line"],
           "facts": f, "summary_gate": gate, "summary_override": args.summary_override,
           "answer_model": sess_model, "answer_effort": sess_effort,
           "extractor_model": cfg["extractor_model"], "extractor_effort": cfg["extractor_effort"],
           "judge_model": judge, "judge_effort": cfg["judge_effort"],
           "replay_claude_code_version": claude_version(cfg), "settings": settings_in_force(),
           "at_compaction": at_compaction(t, a), "cost_side": cost_side(t, a, prices),
           "reuse": args.reuse, "estimate": est, "copies": [],
           "reattached": [{k: r[k] for k in ("line", "file", "chars")} for r in a["reattached"]],
           "kept": [{k: r[k] for k in ("line", "type", "chars")} for r in a["kept"]],
           "session_attachments": [{k: r[k] for k in ("line", "type")} for r in a["session_attachments"]],
           "reattached_stripped": strip, "validated_by": validated_by, "pair": pair_tag}
    write_json(run_dir / "run.json", run)
    print(f"Run folder: {run_dir}")

    def refuse(why, where, reusable, **more):
        """End the run with no score and no log line: what is missing would otherwise read as a result."""
        spent = round(sum(c["cost_usd_table"] or 0 for c in call.ledger), 2)
        run.update({"finished": now_iso(), "refused": why, "calls": call.ledger, **more,
                    "cost": {"actual_usd_table": spent, "failed_calls": [c["label"] for c in call.ledger if c["is_error"]]}})
        write_json(run_dir / "run.json", run)
        sys.exit(f"No score: {why}. Nothing was logged; ${spent} at API prices was spent. See {where}. "
                 + (f"The same command with --reuse \"{run_dir}\" asks again without paying for the questions and the "
                    "full-history answers a second time." if reusable else "Run it again"
                    + (" without this --reuse folder, whose answers are incomplete." if args.reuse else ".")))

    def refuse_unanswered(answers):
        missing = unanswered(items, answers)
        if missing:
            refuse("; ".join(f"{len(ids)} of {len(items)} questions got no answer from {SIDE_NAMES[side]}"
                             for side, ids in missing.items())
                   + ", so its reply was cut or could not be read, and a score would count that as forgotten",
                   run_dir / "calls", not {"full", "null"} & set(missing))
    for line in unknown_model_lines(cfg, [sess_model, cfg["extractor_model"], judge]):
        print(line)

    # The two copies. Full side: everything before the compaction, plus the real post-compaction
    # turns needed by the counterfactual, re-attached after the last pre-compaction message.
    need = a["turns"][:n_turns]
    splice = need[-1]["splice"] if need else []
    full_sid = sum_sid = None
    try:
        if not args.reuse or n_turns:
            full_sid, p, _, _ = make_copy(cfg, t, a["bi"] - 1, splice=splice, reparent_to=a["pre_leaf_uuid"])
            run["copies"].append(p)
        cuts = [t.by[x["summary_cut"]] for x in need] + [a["setup_end_idx"]]
        sum_upto = max(cuts + [a["summary_idx"] or 0])
        # Self-test: every route by which the session's own content reaches the summary side is scrubbed,
        # not only the summary: the kept messages, and every non-generic attachment up to the cut.
        to_scrub = self_test_scope(t, a)[2] if strip else []
        sum_sid, p, n_scrubbed, removed = make_copy(cfg, t, sum_upto, summary_idx=a["summary_idx"],
                                                    override=override, scrub=to_scrub)
        run["copies"].append(p)
        run["scrubbed"] = [{"line": t.lineno[i], "type": t.recs[i].get("type"),
                            "attachment": (t.recs[i].get("attachment") or {}).get("type")} for i in to_scrub]
        run["reattached_blanked"] = n_scrubbed
        if strip and n_scrubbed != len(to_scrub):
            sys.exit(f"Self-test: scrubbed {n_scrubbed} of {len(to_scrub)} records; a record held no text "
                     "where scrub_record looks, so the format may have changed and the self-test would not "
                     "be a fair control. Fix scrub_record first.")
        write_json(run_dir / "run.json", run)
        sum_cut1 = t.recs[a["setup_end_idx"]]["uuid"]

        # The free leak check, before anything is spent. Claude Code builds the summary-side request three
        # times and a local catcher keeps it: from a copy that is NOT scrubbed (the positive control: the
        # removed text must be found there), from the scrubbed copy (it must be gone), and with no session
        # (text the setup itself carries, which is not a leak).
        if strip:
            check, req_sum, req_null = leak_check(cfg, t, a, sum_upto, sum_cut1, override, sum_sid, removed,
                                                  sess_model, run["copies"])
            run["leak_check"] = check
            write_json(run_dir / "run.json", run)
            if check["verdict"] != "clean":
                sys.exit(f"Leak check: {check['verdict']}. Nothing was spent.")

        # Station 1: probe.
        print("Probe")
        if args.reuse:
            src = Path(args.reuse)
            items = json.loads((src / "items.json").read_text())
            answers = json.loads((src / "answers.json").read_text())
            answers = {"full": answers["full"], "null": answers["null"]}
        else:
            rec = call("extract", prompt("extract"), cfg["extractor_model"], cfg["extractor_effort"],
                       session=full_sid, cut=a["pre_leaf_uuid"])
            try:
                items = clean_items(parse_json(rec["result"]))
            except Exception as e:
                sys.exit(f"The extractor's reply could not be read ({e}); see calls/extract.json")
            answers = {"full": ask_answers(call, "probe_full", items, sess_model, sess_effort,
                                           session=full_sid, cut=a["pre_leaf_uuid"])}
        write_json(run_dir / "items.json", items)
        refuse_unanswered(answers)
        if strip:
            # A literal answer still in the scrubbed request is a route the scrub does not cover: it is
            # reported, and it fails the verdict when the item is scored.
            excused = []
            reach = answers_reachable(items, req_sum, req_null, working_folders(t, sum_upto),
                                      setup_strings(t, a, sum_upto), excused)
            run["leak_check"]["answers_reachable"] = reach
            run["leak_check"]["answers_in_setup"] = excused
            write_json(run_dir / "run.json", run)
            print(f"  item answers still in the scrubbed request: {', '.join(reach) or 'none'}")
            if excused:
                print(f"  item answers found only in setup records (not a leak): {', '.join(excused)}")

        # Counterfactual, full side, while the full copy is warm in the cache.
        replies = {}
        if do_cf:
            print("Counterfactual (full side)")
            for tr in need:
                replies[(tr["n"], "full")] = call(f"cf{tr['n']}_full", prompt("replay"), sess_model, sess_effort,
                                                  session=full_sid, cut=tr["full_cut"])["result"]
                if tr["n"] == 1 or noise_mode == "all":
                    replies[(tr["n"], "noise")] = call(f"cf{tr['n']}_full_noise", prompt("replay"), sess_model,
                                                       sess_effort, session=full_sid, cut=tr["full_cut"])["result"]

        print("Probe (summary side)")
        answers["summary"] = ask_answers(call, "probe_summary", items, sess_model, sess_effort,
                                         session=sum_sid, cut=sum_cut1)
        if do_cf:
            print("Counterfactual (summary side)")
            for tr in need:
                replies[(tr["n"], "summary")] = call(f"cf{tr['n']}_summary", prompt("replay"), sess_model,
                                                     sess_effort, session=sum_sid, cut=tr["summary_cut"])["result"]
        if "null" not in answers:
            answers["null"] = ask_answers(call, "probe_null", items, sess_model, sess_effort)
        write_json(run_dir / "answers.json", answers)
        refuse_unanswered(answers)
    finally:
        if not args.keep_copies:
            for p in run["copies"]:
                try:
                    os.remove(p)
                except FileNotFoundError:
                    pass
            run["copies_deleted"] = True
        write_json(run_dir / "run.json", run)

    # Judging.
    print("Judging")
    grades = run_probe_judge(call, items, answers, judge, cfg["judge_effort"], rng)
    rows, probe = score_probe(items, grades)
    write_json(run_dir / "probe_scores.json", {"summary": probe, "items": rows})
    if probe["items_ungraded"]:
        refuse(f"{probe['items_ungraded']} of {probe['items_extracted']} questions were not graded, so a score would "
               "describe the others only", run_dir / "calls" / "judge_probe.json", True, probe=probe)
    lost = [r for r in rows if r["status"] == "scored" and r["summary"] != "kept"]
    kept = [r for r in rows if r["status"] == "scored" and r["summary"] == "kept"]
    note = None
    if probe["items_scored"]:
        fmt = lambda rs: "\n".join(f"- ({r['category']}, severity {r['severity']}, {r['summary']}) "
                                   f"{r['question']} -> {r['answer']}" for r in rs) or "(none)"
        note = call("note", prompt("note", LOST=fmt(lost), KEPT=fmt(kept)), judge, cfg["judge_effort"])["result"]

    cf = []
    if do_cf:
        for tr in need:
            msg = tr["text"][:6000]
            v = judge_pair(call, f"judge_cf{tr['n']}", items, msg, replies.get((tr["n"], "full")),
                           replies.get((tr["n"], "summary")), judge, cfg["judge_effort"], rng, "full", "summary")
            entry = {"turn": tr["n"], "line": tr["line"], "gap": v}
            if (tr["n"], "noise") in replies:
                entry["noise"] = judge_pair(call, f"judge_cf{tr['n']}_noise", items, msg,
                                            replies.get((tr["n"], "full")), replies.get((tr["n"], "noise")),
                                            judge, cfg["judge_effort"], rng, "full", "full (second run)")
            cf.append(entry)
        write_json(run_dir / "counterfactual.json",
                   {"turns": cf, "replies": {f"{k[0]}_{k[1]}": v for k, v in replies.items()}})

    incidents = None
    if a["incident_msgs"] and not args.reuse_incidents_skip:
        msgs = a["incident_msgs"][:40]
        block = "\n\n".join(f"[{n}] {(text_of(t.recs[i]) or typed_while_working(t.recs[i]))[:1500]}" for n, i in enumerate(msgs, 1))
        rec = call("judge_incidents", prompt("incidents", ITEMS=render_items(items), MESSAGES=block),
                   judge, cfg["judge_effort"])
        try:
            flags = parse_json(rec["result"]).get("messages", [])
            n_inc = sum(1 for x in flags if x.get("incident") in ("restate", "correct"))
            incidents = {"messages": len(msgs), "incidents": n_inc,
                         "rate": round(n_inc / len(msgs), 3), "flags": flags}
        except Exception as e:
            print(f"    ! could not read the incident count: {e}")

    # Headline.
    gaps = [c["gap"]["divergence"] for c in cf if c["gap"].get("divergence") is not None]
    noises = [c["noise"]["divergence"] for c in cf if c.get("noise", {}).get("divergence") is not None]
    mean_gap = round(sum(gaps) / len(gaps), 2) if gaps else None
    noise_floor = round(sum(noises) / len(noises), 2) if noises else None
    actual_usd = round(sum(c["cost_usd_table"] or 0 for c in call.ledger), 4)
    tokens = {k: sum((c["usage"] or {}).get(k) or 0 for c in call.ledger)
              for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")}
    headline = {
        "retention_pct": probe["retention_pct"], "critical_losses": probe["critical_losses"],
        "items_scored": probe["items_scored"], "items_extracted": probe["items_extracted"],
        "divergence_mean": mean_gap, "noise_floor": noise_floor,
        "divergence_minus_noise": round(mean_gap - noise_floor, 2) if mean_gap is not None and noise_floor is not None else None,
        "turns_scored": len(cf), "incident_rate": incidents["rate"] if incidents else None,
    }
    full_compacted = compacted_full_calls(call.ledger, f["context_before_tokens"] or f["preTokens"],
                                          cfg["full_side_min_context_ratio"])
    if full_compacted:
        print(f"  ! The full side was not full: {full_compacted[0]['label']} carried {full_compacted[0]['context']:,} "
              f"tokens where the session had {f['context_before_tokens'] or f['preTokens']:,}.")
    self_test = None
    if label == "planted":
        r, n = probe["retention_pct"], probe["items_scored"]
        reasons = []
        if not strip:
            reasons.append("the session's other routes were kept (--keep-reattached), so this is not the fair control")
        # Unreadable answers and grades end the run before this point; a failed call further on still counts here.
        failed = [c["label"] for c in call.ledger if c["is_error"]]
        if failed:
            reasons.append("model calls failed, so the score cannot be trusted: " + ", ".join(failed))
        if full_compacted:
            reasons.append("the full side compacted when reopened, so it did not have the session's history: "
                           + ", ".join(c["label"] for c in full_compacted))
        reach = (run.get("leak_check") or {}).get("answers_reachable") or []
        scored_ids = {x["id"] for x in rows if x["status"] == "scored"}
        if strip and set(reach) & scored_ids:
            reasons.append("answers of scored items still reach the summary side by another route: "
                           + ", ".join(sorted(set(reach) & scored_ids)))
        if n < cfg["self_test_min_items"]:
            reasons.append(f"only {n} scored items (minimum {cfg['self_test_min_items']})")
        if r is None or r > cfg["self_test_max_retention_pct"]:
            reasons.append(f"retention {r}% is above {cfg['self_test_max_retention_pct']}%")
        self_test = {"passed": not reasons, "retention_pct": r, "items_scored": n,
                     "max_retention_pct": cfg["self_test_max_retention_pct"],
                     "reattached_stripped": strip, "records_scrubbed": run.get("reattached_blanked"),
                     "leak_check": run.get("leak_check"), "reasons": reasons}
    run.update({"finished": now_iso(), "headline": headline, "probe": probe, "counterfactual": cf,
                "self_test": self_test, "full_side_compacted": full_compacted,
                "incidents": incidents, "note": note, "calls": call.ledger,
                "cost": {"estimate_usd": est["total_usd"], "actual_usd_table": actual_usd,
                         "actual_usd_claude_code": round(sum(c["cost_usd_claude_code"] or 0 for c in call.ledger), 4),
                         "tokens": tokens, "prices_taken": prices["taken"],
                         "failed_calls": [c["label"] for c in call.ledger if c["is_error"]]}})
    write_json(run_dir / "run.json", run)
    write_report(run_dir, run, rows)

    log_line = {
        "date": run["started"][:10], "label": label, "session_id": path.stem, "boundary_line": a["boundary_line"],
        "trigger": f["trigger"], "kind": f["kind"], "eval_started_line": f["eval_started_line"],
        "idle_signature": f["idle_signature"], "cache_cold": f["cache_cold"],
        "preTokens": f["preTokens"], "postTokens": f["postTokens"], "compression_ratio": f["compression_ratio"],
        "context_before_tokens": f["context_before_tokens"], "context_after_tokens": f["context_after_tokens"],
        "session_model": f["session_model"], "session_effort": f["session_effort"],
        "claude_code_version": f["claude_code_version"], "replay_claude_code_version": run["replay_claude_code_version"],
        "settings": run["settings"], "at_compaction": run["at_compaction"], "cost_side": run["cost_side"],
        "extractor_model": cfg["extractor_model"], "judge_model": judge,
        **headline, "by_category": probe["by_category"],
        "cost_estimate_usd": est["total_usd"], "cost_actual_usd": actual_usd, "tokens": tokens,
        "prices_taken": prices["taken"], "run_dir": str(run_dir),
        "reattached_files": f["reattached_files"], "reattached_stripped": strip,
        "kept_messages": f["kept_messages"], "kept_reply_chars": f["kept_reply_chars"],
        "comes_back": f["comes_back"] + ([INSTRUCTED] if has_heading(a["summary_text"], cfg.get("instructions_heading")) else []),
        "boundary_at": f["boundary_at"],
        "in_fork": bool(f["forked_from"] and (f["fork_line"] or 0) < a["boundary_line"]),
        "records_scrubbed": run.get("reattached_blanked") if strip else 0,
        "full_side_compacted": bool(full_compacted),
    }
    if override is None:
        log_line["validated_by"] = validated_by
    if self_test is not None:
        log_line["self_test_passed"] = self_test["passed"]
    if pair_tag:
        log_line["pair"] = pair_tag
    log = Path(args.results_dir or cfg["results_dir"]) / "log.jsonl"
    with open(log, "a") as fh:
        fh.write(json.dumps(log_line, ensure_ascii=False) + "\n")
    print(f"\nReport: {run_dir / 'report.md'}\nLog: {log}")
    print(json.dumps(headline, indent=2))
    if self_test is not None:
        print("Self-test: " + ("PASSED" if self_test["passed"] else "FAILED: " + "; ".join(self_test["reasons"])))


def write_report(run_dir, run, rows):
    f, h, c = run["facts"], run["headline"], run["cost"]
    L = [f"# Compaction eval: {run['session_id'][:8]}, line {run['boundary_line']} ({run['label']})", ""]
    L += [f"Run {run['started']}. Transcript `{run['transcript']}`, {run['lines_read']} lines read "
          f"(md5 {run['md5_read']}).", ""]
    if run["summary_override"]:
        st = run.get("self_test") or {}
        blanked = (f"{run.get('reattached_blanked')} records of the session's other routes scrubbed: kept "
                   "messages, re-attached files, file notes, invoked skills" if run.get("reattached_stripped")
                   else "the other routes kept, so this is not the fair control")
        L += [f"**Self-test run:** the summary was replaced by `{run['summary_override']}` ({blanked}). "
              f"Verdict: **{'PASSED' if st.get('passed') else 'FAILED'}**"
              + (f" ({'; '.join(st.get('reasons', []))})" if st.get("reasons") else "")
              + f". It passes at {st.get('max_retention_pct')}% retention or below.", ""]
        lc = run.get("leak_check")
        if lc:
            L += [f"**Leak check (free):** {lc['canaries']} distinctive lines removed; found in the request built "
                  f"from the unscrubbed copy: {lc['found_unscrubbed']} (the control); in the scrubbed request: "
                  f"{lc['found_scrubbed']}. Item answers still reachable: "
                  f"{', '.join(lc.get('answers_reachable') or []) or 'none'}.", ""]
    if not run["summary_override"]:
        L += [(f"**Validated:** a fair self-test passed on this compaction (`{Path(run['validated_by']).name}`)."
               if run.get("validated_by") else "**Not validated:** no fair self-test had passed on this "
               "compaction when this run was made, so its score is not trusted."), ""]
    if run.get("full_side_compacted"):
        L += [f"**Full side not full:** {run['full_side_compacted'][0]['label']} carried "
              f"{run['full_side_compacted'][0]['context']:,} tokens where the session had "
              f"{f['context_before_tokens'] or f['preTokens']:,}. The copy compacted when reopened, so what the "
              "full-history agent answered or replied does not reflect the session's history.", ""]
    if run.get("kept"):
        reply = sum(k["chars"] for k in run["kept"] if k["type"] == "assistant")
        L += [f"**Kept messages:** Claude Code kept {len(run['kept'])} record(s) from before the compaction word "
              f"for word after the summary, among them the agent's last reply ({reply} characters). "
              + ("They were scrubbed for this self-test." if run.get("reattached_stripped") else
                 "The compacted agent had them, so retention counts what they carry, not only the summary's."), ""]
    if run.get("reattached"):
        L += [f"**Re-attached files:** Claude Code re-attached {len(run['reattached'])} file(s) after the "
              "compaction. " + ("They were blanked for this self-test." if run.get("reattached_stripped") else
                                "The compacted agent had them, so retention counts facts they carry, not only "
                                "the summary's.")]
        L += [f"- line {r['line']}: `{r['file']}` ({r['chars']} characters)" for r in run["reattached"]]
        L += [""]
    if run.get("cost_side"):
        L += ["## What this compaction lost, and what it saved", "",
              f"**Lost:** retention {h['retention_pct']}% of {h['items_scored']} scored items, "
              f"{h['critical_losses']} critical loss(es).", "",
              "**Saved:** " + " ".join(cost_lines(run["cost_side"])), ""]
    L += ["## Headline", "", "| Measure | Value |", "|---|---|",
          f"| Weighted retention | {h['retention_pct']}% of {h['items_scored']} scored items "
          f"({h['items_extracted']} extracted) |",
          f"| Critical losses (severity 2, lost or distorted) | {h['critical_losses']} |",
          f"| Divergence, full vs summary (0–3) | {h['divergence_mean']} over {h['turns_scored']} turn(s) |",
          f"| Noise floor, full vs full (0–3) | {h['noise_floor']} |",
          f"| Divergence minus noise | {h['divergence_minus_noise']} |",
          f"| Incident rate | {h['incident_rate']} |", ""]
    if run.get("note"):
        L += ["## Note", "", str(run["note"]).strip(), ""]
    L += ["## The compaction", "", "| Field | Value |", "|---|---|"]
    L += [f"| {k} | {v} |" for k, v in f.items()]
    L += ["", "## Items", "",
          "| Id | Category | Sev | Summary side | Full | No context | Status | Question | Reference answer |",
          "|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        q = r["question"].replace("|", "/").replace("\n", " ")
        ans = r["answer"].replace("|", "/").replace("\n", " ")
        L.append(f"| {r['id']} | {r['category']} | {r['severity']} | {r['summary']} | {r['full']} | "
                 f"{r['null']} | {r['status']} | {q} | {ans} |")
    if run["counterfactual"]:
        L += ["", "## Counterfactual turns", ""]
        for e in run["counterfactual"]:
            g = e["gap"]
            L.append(f"- Turn {e['turn']} (line {e['line']}): divergence {g.get('divergence')}, "
                     f"better fit: {g.get('better')}. {g.get('why') or ''}")
            if e.get("noise"):
                n = e["noise"]
                L.append(f"  - Noise floor: divergence {n.get('divergence')}. {n.get('why') or ''}")
    if run.get("incidents"):
        i = run["incidents"]
        L += ["", "## Incidents", "", f"{i['incidents']} of {i['messages']} later user messages restate or "
              "correct something established before the compaction."]
    L += ["", "## Cost", "",
          f"Estimate ${c['estimate_usd']}; actual ${c['actual_usd_table']} at API prices taken "
          f"{c['prices_taken']} (Claude Code's own figure: ${c['actual_usd_claude_code']}). "
          f"Tokens: {c['tokens']}.", "", SUBSCRIPTION_NOTE]
    if c["failed_calls"]:
        L += ["", f"Failed calls: {', '.join(c['failed_calls'])}. See `calls/`."]
    L += ["", "## Settings", "", f"Answering agents: {run['answer_model']} ({run['answer_effort']}). "
          f"Extractor: {run['extractor_model']} ({run['extractor_effort']}). Judge: {run['judge_model']} "
          f"({run['judge_effort']}). Replay on {run['replay_claude_code_version']}; the session ran on "
          f"{f['claude_code_version']}.", "",
          f"Known from the transcript about this compaction: `{json.dumps(run.get('at_compaction'))}`", "",
          f"Settings file when the eval ran (it may differ from the compaction's): `{json.dumps(run['settings'])}`"]
    (Path(run_dir) / "report.md").write_text("\n".join(L) + "\n")


# ---------------------------------------------------------------- paired copies

# A pair is one session cut just before one of its compactions, copied twice, and each copy compacted
# headless by `/compact`: arm A with the baseline instructions (none by default), arm B with the ones under
# test. Both arms share every record before their compaction, so one question set and one self-test serve
# both, and the only difference between their scores is the instructions. Measured 2026-12-02 on one session:
# a headless copy compacts like a real session (compact_boundary, summary, kept messages), both arms start
# from the same preTokens and keep the same messages, and `plan` reads either arm.

def prefix_hash(path, n_lines):
    """md5 of a transcript's first n_lines records with the session id blanked: what two arms of a pair share."""
    recs = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                recs.append(line)
            if len(recs) == n_lines:
                break
    if len(recs) < n_lines:
        sys.exit(f"{path} holds {len(recs)} records, fewer than the {n_lines} the pair was made from.")
    h = hashlib.md5()
    for line in recs:
        d = json.loads(line)
        if "sessionId" in d:
            d["sessionId"] = ""
        h.update(json.dumps(d, sort_keys=True, ensure_ascii=False).encode())
    return h.hexdigest()


def load_pair(pair_dir):
    p = Path(pair_dir).expanduser()
    f = p / "pair.json" if p.is_dir() else p
    try:
        return json.loads(f.read_text())
    except (OSError, ValueError) as e:
        sys.exit(f"Could not read the pair at {pair_dir}: {e}")


def pair_arm(pair, session_id):
    for name, arm in pair["arms"].items():
        if arm["session_id"] == session_id:
            return name, arm
    sys.exit(f"Session {session_id[:8]} is not an arm of pair {pair['id']}.")


def pair_passes(lines, bar, pair):
    """Fair self-test passes on any arm of the pair, each on that arm's own compaction. One counts for both
    arms: they share every record before the compaction, the questions come from that shared history, and the
    kept messages are the same (checked when the pair is made)."""
    out = []
    for arm in pair["arms"].values():
        out += [x for x in fair_passes(lines, bar, arm["session_id"], arm["boundary_line"])
                if (x.get("pair") or {}).get("id") == pair["id"]]
    return out


def kept_signature(uuids, by_uuid):
    """What the messages kept after a summary say, as (type, md5 of their text), in order. Compared by content,
    not by id: Claude Code may re-write a kept message as a new record with a new id (2026-12-02)."""
    out = []
    for u in uuids or []:
        r = by_uuid.get(u)
        if r is None:
            out.append(("missing", u))
            continue
        # The whole content, not only its text blocks: two kept tool calls differ by their input.
        content = json.dumps((r.get("message") or {}).get("content"), sort_keys=True, ensure_ascii=False)
        out.append((r.get("type"), hashlib.md5(content.encode()).hexdigest()))
    return out


def compare_arms(items_a, items_b):
    """Item by item, on the same question set: where arm B kept more, kept less, or the same as arm A.
    Only items scored on both arms are compared (an item dropped as a bad question on one is not a result)."""
    ids_a, ids_b = [x["id"] for x in items_a], [x["id"] for x in items_b]
    if ids_a != ids_b:
        return {"error": "the two arms were not scored on the same question set"}
    rank = {"lost": 0, "distorted": 1, "kept": 2}
    better, worse, same = [], [], 0
    for x, y in zip(items_a, items_b):
        if x.get("status") != "scored" or y.get("status") != "scored":
            continue
        d = {"id": x["id"], "severity": x.get("severity"), "category": x.get("category"),
             "question": x.get("question"), "a": x["summary"], "b": y["summary"]}
        if rank[y["summary"]] > rank[x["summary"]]:
            better.append(d)
        elif rank[y["summary"]] < rank[x["summary"]]:
            worse.append(d)
        else:
            same += 1
    return {"b_better": better, "b_worse": worse, "same": same, "compared": len(better) + len(worse) + same}


def compact_copy(cfg, sid, text, model, effort):
    """Resume a copy headless and send it `/compact [instructions]`. Tools, MCP servers and hooks are off;
    the copy is kept (no --no-session-persistence), since the compaction must be written into it."""
    wd, _ = work_project_dir(cfg)
    cmd = [cfg["claude_bin"], "-p", "--resume", sid, "--tools", "", "--strict-mcp-config",
           "--settings", '{"disableAllHooks":true}', "--autocompact", "1M", "--output-format", "json",
           "--model", model] + (["--effort", effort] if effort else []) + [text]
    p = subprocess.run(cmd, capture_output=True, text=True, cwd=str(wd), stdin=subprocess.DEVNULL,
                       timeout=cfg["call_timeout_s"])
    try:
        d = json.loads(p.stdout)
    except json.JSONDecodeError:
        d = {}
    return {"returncode": p.returncode, "cost_usd_claude_code": d.get("total_cost_usd"),
            "is_error": d.get("is_error", p.returncode != 0), "stderr": (p.stderr or "")[-2000:]}


def cmd_pair(args, cfg):
    if args.remove:
        pair = load_pair(args.remove)
        for arm in pair["arms"].values():
            try:
                os.remove(arm["transcript"])
                print(f"removed {arm['transcript']}")
            except FileNotFoundError:
                print(f"already gone: {arm['transcript']}")
            # Claude Code keeps a folder named after the copy beside it; only a folder in the eval's own project goes.
            side = Path(arm["transcript"]).with_suffix("")
            if side.name == arm["session_id"] and side.parent == work_project_dir(cfg)[1] and side.is_dir():
                shutil.rmtree(side)
                print(f"removed {side}")
        pair["copies_removed"] = now_iso()
        write_json(Path(args.remove).expanduser() / "pair.json", pair)
        return
    if not args.instructions:
        sys.exit("pair needs --instructions <file>: the instructions arm B compacts with.")
    path = find_transcript(args.transcript, args.session)
    t = Transcript(path)
    a = analyze(t, args.boundary_line)
    f = a["facts"]
    model = args.model or f["session_model"]
    if not model:
        sys.exit("The session model could not be read from the transcript; pass --model.")
    effort = args.effort or f["session_effort"]
    texts = {"A": Path(args.baseline_instructions).read_text().strip() if args.baseline_instructions else "",
             "B": Path(args.instructions).read_text().strip()}
    stamp = dt.datetime.now().strftime("%Y-%m-%d_%H%M")
    pid = f"{stamp}_{path.stem[:8]}_L{a['boundary_line']}_{args.name}"
    pdir = Path(args.results_dir or cfg["results_dir"]).expanduser() / "pairs" / pid
    pdir.mkdir(parents=True, exist_ok=False)
    pair = {"id": pid, "made": now_iso(), "source_session": path.stem, "source_boundary_line": a["boundary_line"],
            "source_md5_read": t.prefix_md5, "model": model, "effort": effort, "name": args.name,
            "instructions": {"A": args.baseline_instructions, "B": args.instructions},
            "instructions_text": texts, "marker": args.marker, "replay_claude_code_version": claude_version(cfg),
            "arms": {}}
    print(f"Pair folder: {pdir}")
    for name in ("A", "B"):
        sid, dest, _, _ = make_copy(cfg, t, a["bi"] - 1)
        n_prefix = sum(1 for line in open(dest, encoding="utf-8") if line.strip())
        print(f"  arm {name}: compacting copy {sid[:8]} ({'with ' + str(pair['instructions'][name]) if texts[name] else 'default /compact'})",
              flush=True)
        res = compact_copy(cfg, sid, "/compact" + (" " + texts[name] if texts[name] else ""), model, effort)
        arm = {"session_id": sid, "transcript": dest, "n_prefix": n_prefix, "prefix_md5": prefix_hash(dest, n_prefix),
               "compact": res}
        t2 = Transcript(dest)
        if not t2.boundaries or t2.boundaries[-1] < n_prefix - 1:
            pair["arms"][name] = arm
            write_json(pdir / "pair.json", pair)
            sys.exit(f"Arm {name}: the copy gained no compaction ({res['stderr'][-300:] or 'no error printed'}). "
                     f"The copy is kept for inspection: {dest}")
        a2 = analyze(t2)
        arm.update({"boundary_line": a2["boundary_line"], "preTokens": a2["facts"]["preTokens"],
                    "postTokens": a2["facts"]["postTokens"], "summary_chars": len(a2["summary_text"] or ""),
                    # The messages Claude Code kept after the summary, as the boundary records them, and what they say.
                    "kept": ((t2.recs[t2.boundaries[-1]].get("compactMetadata") or {})
                             .get("preservedMessages") or {}).get("uuids"),
                    "marker_found": (args.marker.lower() in (a2["summary_text"] or "").lower()) if args.marker else None})
        arm["kept_signature"] = kept_signature(arm["kept"], {r["uuid"]: r for r in t2.recs if r.get("uuid")})
        pair["arms"][name] = arm
        write_json(pdir / "pair.json", pair)
    A, B = pair["arms"]["A"], pair["arms"]["B"]
    problems = []
    if A["prefix_md5"] != B["prefix_md5"]:
        problems.append("the two arms do not share the same history before their compaction")
    if A["preTokens"] != B["preTokens"]:
        problems.append(f"the arms compacted from different sizes ({A['preTokens']} vs {B['preTokens']})")
    if A["kept_signature"] != B["kept_signature"]:
        problems.append("Claude Code kept different messages after each summary, so one self-test cannot serve both")
    if args.marker and A["marker_found"] == B["marker_found"]:
        problems.append(f"the marker '{args.marker}' is {'in both' if A['marker_found'] else 'in neither'} summary, "
                        "so it does not show the instructions reached arm B only")
    pair["problems"] = problems
    write_json(pdir / "pair.json", pair)
    cost = sum(x["compact"]["cost_usd_claude_code"] or 0 for x in (A, B))
    print(f"\nBoth arms compacted from {A['preTokens']:,} tokens: A to {A['postTokens']:,} ({A['summary_chars']:,} characters "
          f"of summary), B to {B['postTokens']:,} ({B['summary_chars']:,}). Cost ${cost:.2f} (Claude Code's own figure).")
    if args.marker:
        print(f"Marker '{args.marker}': A {'found' if A['marker_found'] else 'absent'}, B {'found' if B['marker_found'] else 'absent'}.")
    if problems:
        print("Problems:\n  - " + "\n  - ".join(problems))
    print(f"""
Next, one question set for both arms (each step spends; plan prints the price):
  1. self-test on arm A:  plant --session {A['session_id']} --out <file>, then
                          run --pair {pdir} --session {A['session_id']} --summary-override <file> --counterfactual no
  2. score arm A:         run --pair {pdir} --session {A['session_id']} --reuse <the self-test's folder>
  3. score arm B:         run --pair {pdir} --session {B['session_id']} --reuse <the self-test's folder>
  4. compare (free):      pair-report --pair {pdir}
  5. remove the copies:   pair --remove {pdir}""")


def cmd_pair_report(args, cfg):
    pair = load_pair(args.pair)
    _, lines = load_log(cfg, args.results_dir)
    bar = cfg["self_test_max_retention_pct"]
    passes = pair_passes(lines, bar, pair)
    roots = {run_root(p.get("run_dir")) for p in passes}
    latest = {}
    for x in lines:
        pr = x.get("pair") or {}
        if pr.get("id") == pair["id"] and not is_self_test(x):
            latest[pr.get("arm")] = x
    print(f"Pair {pair['id']}: session {pair['source_session'][:8]}, compaction at line {pair['source_boundary_line']}, "
          f"{pair['model']}. Arm A: {pair['instructions']['A'] or 'default /compact'}. Arm B: {pair['instructions']['B']}.")
    for p in pair.get("problems") or []:
        print(f"  ! {p}")
    if set(latest) != {"A", "B"}:
        sys.exit(f"Scored so far: {', '.join(sorted(latest)) or 'neither arm'}. Score both arms before comparing.")
    xa, xb = latest["A"], latest["B"]
    ra, rb = run_root(xa.get("run_dir")), run_root(xb.get("run_dir"))
    if ra != rb:
        sys.exit("The two arms were scored on different question sets (their --reuse leads to different runs), "
                 "so they do not compare. Score both with --reuse of the same self-test.")
    if ra not in roots:
        print("  ! No fair self-test on this pair vouches for that question set: read the comparison as unvalidated.")
    items = {}
    for name, x in (("A", xa), ("B", xb)):
        items[name] = json.loads((Path(x["run_dir"]) / "probe_scores.json").read_text())["items"]
    cmp_ = compare_arms(items["A"], items["B"])
    if cmp_.get("error"):
        sys.exit(cmp_["error"])
    print(f"\n| Arm | Score | Critical losses | Summary (tokens after) |\n|---|---|---|---|")
    for name, x in (("A", xa), ("B", xb)):
        print(f"| {name} | {x.get('retention_pct')}% | {x.get('critical_losses')} | {pair['arms'][name].get('postTokens')} |")
    print(f"\nOn the {cmp_['compared']} items scored on both: B kept more on {len(cmp_['b_better'])}, less on "
          f"{len(cmp_['b_worse'])}, the same on {cmp_['same']}.")
    for title, rows in (("B better", cmp_["b_better"]), ("B worse", cmp_["b_worse"])):
        if rows:
            print(f"\n{title}:")
            for d in rows:
                print(f"  - [{d['id']}, severity {d['severity']}, {d['category']}] A {d['a']} -> B {d['b']}: {d['question']}")
    print("\nOne pair is one session at one moment: read it as an indication, and the pairs together as the evidence.")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", help="config file (default ~/.claude/compaction-evals/config.json)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def target(p):
        p.add_argument("--transcript", help="path to a session transcript (.jsonl)")
        p.add_argument("--session", help="session id; its transcript is looked up under ~/.claude/projects")
        p.add_argument("--boundary-line", type=int, help="which compaction (default: the latest)")
        p.add_argument("--turns", type=int, help="counterfactual window (default from config: 3)")
        p.add_argument("--noise", choices=["first", "all"], help="noise floor on the first turn or all turns")

    p = sub.add_parser("list", help="recent sessions that have compactions")
    p.add_argument("--limit", type=int, default=200)
    p = sub.add_parser("plan", help="facts, gate, turns and a priced estimate; spends nothing")
    target(p)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("run", help="score a compaction")
    target(p)
    p.add_argument("--counterfactual", choices=["yes", "no"], default="no")
    p.add_argument("--summary-override", help="file whose text replaces the summary (self-test)")
    p.add_argument("--reuse", help="earlier run folder: reuse its items and full/no-context answers")
    p.add_argument("--label", help="run label (default real, or planted with --summary-override)")
    p.add_argument("--answer-model")
    p.add_argument("--answer-effort")
    p.add_argument("--results-dir")
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--keep-copies", action="store_true")
    p.add_argument("--force", action="store_true", help="run even if the summary gate fails or the session is too large to reopen")
    p.add_argument("--reuse-incidents-skip", action="store_true", help=argparse.SUPPRESS)
    p.add_argument("--from-evaluated-session", action="store_true",
                   help="run even though this is the session being evaluated (adds turns to the transcript it measures)")
    p.add_argument("--unvalidated", action="store_true",
                   help="real run without a fair self-test on this compaction; the log and report mark it")
    p.add_argument("--keep-reattached", action="store_true",
                   help="self-test only: keep the session's other routes (kept messages, re-attached files, "
                        "file notes, invoked skills); not the fair control, never passes")
    p.add_argument("--pair", help="pair folder: score one arm of a pair (see the pair command)")
    p = sub.add_parser("pair", help="copy a session before one compaction twice and compact each copy with "
                                    "different instructions; spends two compactions")
    target(p)
    p.add_argument("--instructions", help="file: the instructions arm B compacts with")
    p.add_argument("--baseline-instructions", help="file: arm A's instructions (default: plain /compact)")
    p.add_argument("--name", default="pair", help="short name for the pair folder")
    p.add_argument("--marker", help="a heading the instructions ask for: checks they reached arm B and not arm A")
    p.add_argument("--model", help="compaction model (default: the session's)")
    p.add_argument("--effort", help="compaction effort (default: the session's)")
    p.add_argument("--results-dir")
    p.add_argument("--remove", metavar="PAIR_DIR", help="delete a pair's two copies (the pair folder and log stay)")
    p = sub.add_parser("pair-report", help="free: compare the two arms of a pair, item by item")
    p.add_argument("--pair", required=True)
    p.add_argument("--results-dir")
    p = sub.add_parser("leak-check", help="free: would a gutted self-test still let session content through?")
    target(p)
    p.add_argument("--summary-override", help="planted summary (default: the gutted one)")
    p.add_argument("--items", help="items.json of an earlier run: also list answers still reachable")
    p.add_argument("--answer-model")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("self-test-status", help="has a fair self-test passed on this compaction? exit 0 if yes")
    target(p)
    p.add_argument("--results-dir")
    p = sub.add_parser("history", help="every logged run, with what each result can be trusted for today")
    p.add_argument("--results-dir")
    p = sub.add_parser("tradeoff", help="free: one compaction, what it lost beside what it saved")
    target(p)
    p.add_argument("--results-dir")
    p = sub.add_parser("overview", help="free: a plain-language report across every logged compaction")
    p.add_argument("--results-dir")
    p.add_argument("--out", help="write the report to this file instead of printing it")
    p = sub.add_parser("plant", help="write a damaged copy of the summary for the self-test")
    target(p)
    p.add_argument("--mode", choices=["gut", "drop"], default="gut")
    p.add_argument("--drop", action="append", help="regex; summary lines matching it are removed")
    p.add_argument("--out", required=True)
    sub.add_parser("check-pricing", help="compare the price table with the live pricing page")

    args = ap.parse_args()
    cfg = load_config(args.config)
    {"list": cmd_list, "plan": cmd_plan, "run": cmd_run, "plant": cmd_plant,
     "check-pricing": cmd_check_pricing, "self-test-status": cmd_self_test_status,
     "leak-check": cmd_leak_check, "history": cmd_history, "tradeoff": cmd_tradeoff, "overview": cmd_overview,
     "pair": cmd_pair, "pair-report": cmd_pair_report}[args.cmd](args, cfg)


if __name__ == "__main__":
    main()
