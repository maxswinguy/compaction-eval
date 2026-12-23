# How compaction-eval scores a compaction

## Two sides, rebuilt exactly

Claude Code keeps the whole transcript after a compaction: the messages before it stay in the file, followed by a `compact_boundary` record and the summary. The eval rebuilds two contexts from it, as headless `claude -p` resumes of temporary copies:

- **Summary side:** the transcript as it stands after the compaction, cut just before the agent's first reply. This is exactly what the compacted agent had: the summary, the preserved messages and the re-attached context.
- **Full side:** the transcript up to the compaction, without the boundary, so the agent sees the full history it had just before.

Both run with tools off, no MCP servers, hooks off and the auto-compact window at 1M, on the session's own model and effort (read from the transcript). They load the same current system prompt, CLAUDE.md files and skills, so the only difference between the two sides is the compaction. Each side is one copy reused for all its calls, so calls after the first read the prompt cache.

## Before anything is spent

- **The summary gate.** Claude Code has, on some versions, replaced a conversation with a reply that was not a summary, and scoring that would measure the wrong thing. The gate wants 1,500 characters and either two of Claude Code's English section names or six sections numbered in a row. The numbering matters because a summary is often written in the session's language. On 291 summaries, 290 had nine numbered sections or more, and the gate refuses only the other one.
- **The size check.** The full side needs the whole history back. At 928,000 tokens a session still reopened whole; at 962,000 and above, Claude Code compacted the copy first or answered "Prompt is too long". `plan` warns above `reopen_max_tokens` (950,000) and `run` refuses without `--force`.

## Probe: what the agent could answer

1. An extractor (default Opus 5.5, high effort) reads the full side and lists 20 to 40 must-carry items: rulings, decisions, open tasks, exact ids and paths, constraints, facts. Each has a severity (2 = forgetting it causes a wrong action, 1 = it costs time, 0 = harmless), a question that does not give the answer away, and a reference answer.
2. The same questions go to three agents: the summary side, the full side (the ceiling) and an agent with no session at all (the floor). UNKNOWN is a valid answer.
3. Exact items (a path, an id, a number) are graded by string match. The rest go to a judge on a different model, who sees the reference and the three answers under shuffled letters, and grades each kept, distorted or lost.
4. An item is dropped if the full-side agent missed it (a bad question) or the no-context agent got it (it does not depend on the session).
5. **Weighted retention** = the summary side's credit (kept 1, distorted 0.5, lost 0) weighted by severity (1, 2, 4), over the scored items. **Critical losses** = severity-2 items the summary side lost or distorted.

## Counterfactual: what the agent would do

For each of the first N user turns after the compaction (default 3), both sides reply to the real message with the real history before it, describing the actions they would take instead of running tools. Turn k's full side is the full history plus the real turns 1 to k−1, re-attached after the last message before the compaction. A judge rates the divergence between the two replies from 0 (same plan) to 3 (one is wrong for the situation) and says which fits the session better.

On turn 1, two full-side replies are also compared: the **noise floor**, how far two runs with the same context drift apart anyway. Divergence below the noise floor means no detectable loss.

## Incidents

Later user messages that restate or correct something established before the compaction, counted by the judge against the item list, per message. Messages typed while the agent was working count too: Claude Code stores them as attachments, and until December 2026 the script missed them. They are not replayed as turns.

## Self-test

`plant` writes a damaged summary (`gut`: content removed; `drop`: lines matching patterns removed) and `run --summary-override` scores it. A gutted summary must score low. Until it has, no real score is trusted.

The summary is not the only route by which the session's content reaches the compacted agent, so the self-test scrubs the others too. A self-test that leaves one open is not a fair control: it tests the route, not the eval. The routes, all measured on 2026-11-07:

- **Kept messages.** Claude Code keeps the last messages word for word after the summary (`compactMetadata.preservedMessages`). They sit before the boundary in the file and are re-linked when the session loads. On four compactions they held the agent's last reply (1,505 to 5,842 characters, a closing recap three times) and the user's answer to it ("Yes, close them" answered an item exactly). With them and the next routes kept (only re-attached files blanked), gutted summaries scored 41.3 to 51.1% on three of them.
- **Re-attached files** (recently read or written files; since Claude Code 2.1.335 to 2.1.337, pointers to them instead, see the next route). A session that had written its own handoff files kept 14 of 15 checked facts in them, and a gutted summary scored 71.9%.
- **Notes naming a file read before** (`compact_file_reference`), and the **names of the re-attached files**. A blanked file's path still answered an item exactly.
- **The skills invoked before the compaction**, with the arguments they were called with (an id from a notes app answered an item).
- **The original session id**, in the stored environment block (the scratchpad path). It answered an item asking for the session's id prefix.

The self-test scrubs the text of the kept messages (their thinking included), every attachment after the boundary that is not setup (the instructions, tool and skill listings and environment stay), and replaces the original session id by the copy's. A record that holds no text where the scrub looks stops the run, because the format may have changed. An attachment with no text anywhere (an empty permissions list, a record of on/off switches) holds nothing to scrub, so it is left as it is and does not stop the run. `--keep-reattached` keeps all routes, for a diagnosis only; such a run never passes.

**The leak check.** Before anything is spent, Claude Code builds the summary-side request three times with `ANTHROPIC_BASE_URL` pointing at a catcher on 127.0.0.1, which keeps the request and answers with an error, so nothing reaches the API: from an unscrubbed copy, from the scrubbed copy, and with no session. The removed text's longest lines must be found in the first (the control: the search can see) and not in the second; text that the no-session request or the setup records also carry, or that belongs to Claude Code's own tool and skill listings, is not counted. Once the items exist, any item whose literal answer is still in the scrubbed request is listed and fails the verdict, unless the no-session request or the setup records after the boundary also carry it, by the same rule as the removed lines: Claude Code rebuilds those records for any session, so the real compacted agent has them too. Such items are recorded under `answers_in_setup`. Until 2026-11-27 this step looked at the no-session request alone, and all ten self-tests it failed had answers found only in setup: five were parent ids of sessions started from another session (Claude Code writes the parent's id into the environment block and the instructions for messaging it), the others folders listed as working directories and a skill listing. A planted path in the summary is still listed. `leak-check` runs the check alone. On the four compactions above, the old self-test's request still held 17 to 28 of the removed lines and the answers of 4 or 5 items each; the scrubbed request held none.

The verdict is written to the run, the report and the log (`self_test_passed`). The no-context side scores 0 by construction (items it answers are dropped), so the bar is near 0: retention at or below `self_test_max_retention_pct` (default 10) with at least `self_test_min_items` scored items (default 10). The bar was 25 until 2026-11-07; that day four fair self-tests scored 0.0% and five with routes left open scored 25.0 to 71.9%, so 25 let a leaking self-test pass and 10 fails all five. `self-test-status --session <id>` reads the log and exits 0 only when a self-test passed on that compaction with every route scrubbed (its log line has `kept_messages`) and at or below the current bar.

**One self-test per compaction.** A pass counts only for the compaction it ran on, because whether the scrub closes every route depends on the session: how long the kept reply is, which files come back, which skills ran. Until 2026-11-07 one pass anywhere opened the gate for every later compaction; that day, real runs on two compactions went ahead on another compaction's pass, and their own self-tests, run afterwards, failed. `run` now refuses a real score on a compaction with no fair pass (`--unvalidated` overrides it, and the log line's `validated_by` is then empty). A real run made with `--reuse` of the passing self-test answers the same questions the self-test vouched for.

**Reading past results.** `history` groups the log by compaction and gives each run's reading today: self-test counted or not and why; real score validated on the same questions, validated on other questions, or not validated; the kept reply's length when any run on that compaction recorded it; a report whose Claude Code cost figure is wrong. The log lines are never rewritten. A self-test that failed because routes were left open still says something: it is roughly what those routes alone carry, so it bounds how much of the same compaction's real score may come from them rather than from the summary.

**Reading a real score.** A real run keeps every route, because the compacted agent had them, and the report lists the kept messages and re-attached files. Its retention therefore measures the summary plus those routes, not the summary alone. When the kept reply is a recap or the re-attached files hold most of the session's facts, say so beside the number; `plan` warns when the kept reply is longer than `kept_reply_warn_chars` (default 1000).

**Cost figures.** The report gives the cost at the price table and Claude Code's own figure. Before 2026-11-07 the copies carried the session's `cost-state` records, which Claude Code restores on resume and adds to every call's total, so its own figure could be far too high (a $10.47 run reported $108.56). The copies now leave those records out; the price-table figure was right throughout.

## What the compaction saved

`plan` and `tradeoff` print it, free, from the token counts the transcript records for each API call; new runs add it to the report and the log (`cost_side`).

1. Take every call of the main conversation after the compaction, up to the next compaction, the end of the session, or the point where the session starts evaluating itself (`eval_started_line`: those calls are the eval's, not the session's). A call streamed over several records counts once; a subagent's call is left out, because the compaction does not touch it. Price each at the API table: that is what the calls cost.
2. **History removed** = context size on the last call before the compaction, minus on the first call after it. Without the compaction, every one of those calls would have carried that much more.
3. That extra was either read from the prompt cache (cache-read price) or, when the gap since the previous call exceeds the cache's lifetime (read from the calls: 1 hour if they wrote 1-hour cache entries, otherwise 5 minutes), written again (cache-write price).
4. **Saved** = the sum of those extras. **Net saved** subtracts the cost of writing the summary, which the transcript does not record: it is estimated as one cached read of the history plus the summary's length as output (4 characters a token). On the one compaction where a running-cost record brackets that call (2026-10-28), the unexplained remainder was $0.29 against an estimate of $0.23.

**The limit, printed wherever the number appears.** It is an estimate, not a bill: the calls are the ones that really followed. A session that had kept its full history might have gone differently, and would have reached its auto-compact limit and compacted anyway (the `peak_context_without_tokens` field shows how far it would have gone). The prices are API list prices; on a subscription nothing is billed per call.

## What is known about the settings at compaction time

Claude Code writes no settings snapshot into the transcript, so the log's `settings` field is the settings file when the eval ran. It can be wrong for the compaction: on one compaction of 2026-10-28 the log says `autoCompactWindow: 1000000`, while that setting first appears in the settings file's history on 2026-11-02. `at_compaction` holds only what the transcript itself proves:

| Setting | From the transcript | Otherwise |
|---|---|---|
| Trigger (auto or manual) | exact: `compactMetadata.trigger` | |
| Model, effort, Claude Code version | exact: the calls before the compaction | |
| `idleCompaction` | on, when Claude Code's "written while you were away" notice follows the compaction | off or unknown otherwise |
| `autoCompactWindow` | a lower bound (an idle compaction had not compacted for size at that context), or about the compaction's size (one that compacted for size) | not recorded |
| `CLAUDE_CODE_IDLE_COMPACT_MIN_TOKENS` | an upper bound (the compaction's own size) | not recorded |
| `autoCompactEnabled`, `CLAUDE_AUTOCOMPACT_PCT_OVERRIDE` | nothing | not recorded |

`settings_file_modified_after_compaction` says whether the settings file changed after the compaction, so the current values may not be the ones in force.

## The overview across compactions

`overview` builds a plain-language report from the log. For each compaction it takes the latest real score that a fair self-test vouches for on the same questions, leaves the others out by name, and sums the kept, blurred and lost items, the saving (from the log line, or else recomputed from the transcript) and the critical losses. The critical items quote their question, because the script writes no prose of its own.

Scores on forked sessions are shown in a section of their own and left out of the totals (since 2026-11-28; see below). The overview reads the fork from the transcript, or from the run's facts when the transcript is gone; runs logged before 2026-11-26 have no fork facts, so a fork whose transcript is gone would be counted.

## How old a score is

Claude Code keeps changing what a compaction does, so a score describes the behaviour that made it. `score_age` decides which scores still describe what the user gets.

1. **What came back.** For each compaction, it reads which kinds of records Claude Code put back between the boundary and the agent's first reply (`comes_back` in the log): recent files, pointers to files, the skills in use, and so on. Setup records, which every session gets, and messages the user typed are left out. When the transcript is gone, it uses the log line, or for older lines the run's own folder, which can also list a record attached later in the session.
2. **Today.** The latest 10 compactions on the computer (`recent_window`), scored or not, the eval's own copies left out. With fewer than five, the check says nothing.
3. **What changed.** A kind of record has changed when at least 90% of the latest compactions have it, or at least 90% lack it, and some stretch of 10 consecutive scored compactions (or all of them, when there are fewer) differs from that by 50 points or more. Comparing stretches, not totals, keeps an old change visible once most scores are recent. No kind is named in advance, so a new one is found once it becomes usual. The other side of this: a lasting change in how you work that leaves its own kind of record would be reported too.
4. **Like today's.** A score counts as like today's when it agrees with the latest compactions on every kind that changed. Below five (`min_scores_to_conclude`), the report says there are too few to conclude. A score whose behaviour can't be read counts in neither group.

**Your own compaction instructions.** A `PreCompact` hook, or text given to `/compact`, changes how the summary is written, which leaves no record to compare. If your instructions ask for a heading, put it in `instructions_heading`: a summary with that heading on a line of its own then counts as one more behaviour, and scores from before the instructions are told apart from later ones. Until at least 90% of the latest compactions have it, the report says how many do and that the two kinds are still mixed. A run logged with the setting on records it as `summary_instructions` in `comes_back`.

Versions are not used to group, because there are too many: 19 in 11 weeks on one computer, and some changes reach people gradually. They are used for a second warning, since a change in how the summary is written, or in when a compaction fires, leaves no such trace.

Replayed over one computer's history (about 290 compactions from October to December 2026), the check said nothing until 9 December, then reported that recent files no longer came back. They had started to go missing with a version first used there on 6 December. It raised no other alarm.

## Forks and sessions started from another session

Two kinds of session carry another session's traces, and the eval treats them differently.

**A fork** (a "btw" side session, for example) is a session whose transcript starts with records copied from the session it was forked from, which carry that session's id; its own records start at the fork point. `plan` reads this as `forked_from` and `fork_line` and warns when the compaction comes after the fork point. The questions are drawn from the whole history before the compaction, the parent's work included, and a fork's summary may leave that work to the parent: on 2026-11-21 a fork scored 35.4%, with 25 of its 31 questions on the parent's work. So a fork's score measures both threads, not the fork's compaction alone. The overview shows forks apart and keeps them out of its totals; on 2026-11-28 that moved the headline from 1370 of 1609 items kept to 1340 of 1548. Forks are rare: 8 of 844 transcripts on 2026-11-26.

**A session started from another session** (by `start_session`, a task card or a hand-off) is a session of its own, scored like any other. Claude Code writes the parent's id into its setup: the environment block names the parent's notes folder (`side-session-notes/local_<id>`), and the instructions say how to message it. `plan` reads this as `child_of`. A question on the parent's id is then answered from setup, which the real compacted agent has too, so the self-test excuses it and lists it under `answers_in_setup` (see the leak check above). Before 2026-11-27 this blocked most such sessions at the self-test. Once scored, 9 of them averaged 91.8%, against 91.3% for the other 36 (2026-11-27).

## Paired copies

Scoring compactions that happened describes them; it cannot say whether another choice would have done better, because each compaction is a different session at a different size (under 300k tokens the 47 scored by 2026-12-02 averaged 95.2%, at 300k and above 87.0%). A pair removes that: one session, cut just before one of its compactions, copied twice, and each copy compacted headless by `/compact`, arm A plainly or with baseline instructions, arm B with the instructions under test.

- **Same starting point, checked.** Both arms are written from the same records; `pair` stores an md5 of each arm's history before its compaction (session id blanked) and requires the two to match, and `run --pair` recomputes it before scoring. `pair` also compares the boundary's `preTokens` and the messages Claude Code kept after the summary (`compactMetadata.preservedMessages`), by their content rather than their ids: Claude Code may re-write a kept message as a new record with a new id. On one session (2026-12-02) both arms compacted from 138,987 tokens and kept the same three messages under the same ids; on another the same day, both compacted from 206,532 tokens and each kept "No response requested." under a new id of its own.
- **One question set, one self-test.** The questions come from the full side, which is the shared history, so they are the same for both arms. A real paired score must reuse a run of the same pair (`--reuse`), and one fair self-test on either arm validates both: the routes the self-test scrubs (kept messages, re-attached files, setup) are the same on both arms, which `pair` checks for the kept messages.
- **The instructions reached the compactor.** `--marker` names a heading the instructions ask for; `pair` reports whether it is in arm B's summary and absent from arm A's. On the first session the block's three headings were absent from the plain summary and present in the instructed one, which kept all nine of Claude Code's own sections (8,616 characters against 7,260).
- **What it does not measure.** A copy has no turns after its compaction, so there is no counterfactual: a pair measures recall only. The arms are compacted by a manual `/compact` from the `claude` on PATH (version in `pair.json`), not by the idle or size-triggered compaction of the version that ran the session, so a pair compares two instructions under the same conditions; it does not reproduce the original compaction. `pair-report` compares the arms item by item on the items scored on both; one pair is one session at one moment.

Pairs are kept out of `overview`, which names them as left out.

## Limits

- A score belongs to the version of Claude Code that made the compaction. What comes back after a compaction, when it fires and how the summary is written have all changed between versions (see [RESULTS.md](../RESULTS.md)), so compare scores made under the same behaviour.
- The questions look for what the summary lost, never for what it states wrongly.
- A score shows the agent before it does anything. If a hook or a habit of yours makes it re-read something after a compaction, the score does not show what that gives back.
- One extraction decides what counts as must-carry; a different extractor may pick different items.
- A judge can be wrong; repeated grading is not built in. When it writes its reply twice, the later version wins, line by line. When any question is left ungraded, the run gives no score and logs nothing: 8 graded questions of 37 once read 100%, and the full set 96.7% (2026-12-22). `history` marks an older score made that way.
- An agent that does not know writes UNKNOWN, as the prompt asks, so a question with no answer at all means its reply was cut, failed or could not be read. The run then stops before grading, gives no score and logs nothing, whichever side it is. On the 179 runs recorded by 2026-12-23, no answer was missing.
- The replay runs on the current Claude Code version and system prompt, not the ones the session ran on; both are logged.
- Model switches drop thinking blocks, and both sides run without tools, so neither is the live agent exactly; the comparison is between two equally reduced agents.
- Scores rest on a few dozen items and a few turns per compaction: read single runs as indications, and the log across many runs as the evidence.
- An item the no-context agent half answered stays scored, and its half credit counts in the retention (0.8 points on one of the first five real scores, 2.2% on one self-test). Dropping those items would change what the score means across the log, so they stay.
