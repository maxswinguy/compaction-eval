# Changelog

What changed in compaction-eval, newest first.

## 23 December 2026

### Added

- **Scores before and after your own compaction instructions are told apart.** Set `instructions_heading` in `config.json` to a heading your instructions ask for. The age check then treats summaries written with them as a separate behaviour. Off by default.
- **A warning when the `claude` command is older than the session's model**, in `plan` and `run`.

### Changed

- **Prices** for Opus 5.6 and Sonnet 5.6, read on 22 December 2026. The default question writer and judge stay on Opus 5.5 and Sonnet 5.5, so new scores compare with earlier ones.

### Fixed

- **No score when questions were not graded.** A run whose judge left questions ungraded could still show a score, on the few that were. It now stops, logs nothing, and says how to ask again without paying for everything twice. `history` marks an older score made that way.
- **No score when an agent's answers are missing.** A reply that was cut or could not be read used to count as forgotten in a real score. The run now stops before grading and logs nothing.
- **A reply written twice is read.** When a model repeats its reply with a correction, the later version wins, line by line. A correction that can't be read is refused instead of being ignored.
- **Records with no text no longer stop a self-test.** An empty permissions list, or a record of on/off switches, has nothing to remove.
- `pair --remove` now also removes the folder Claude Code keeps beside each copy.

No earlier score changes, apart from any made with questions left ungraded: `history` marks those.

## 19 December 2026, later the same day

### Added

- **Scores that know their age.** The skill finds what changed in your compactions since the ones you scored, by comparing what Claude Code puts back after them. `overview` now concludes on the scores that behave like your latest compactions and keeps the others for reference. `list` warns when there are too few to conclude, or when your compactions ran on a newer version than any you scored.
- **Takeaways with an expiry**, in [RESULTS.md](RESULTS.md): what each one rests on, whether it still holds, and what would overturn it.

### Changed

- New log lines record what came back after the compaction. Older lines are read from their transcripts, so nothing has to be scored again.

## 19 December 2026

### Added

- **Compare two ways to compact.** `pair` copies a session just before one of its compactions, twice, and compacts each copy with different instructions. Both are scored on the same questions, and `pair-report` shows item by item which kept more.
- **A dated results page**, [RESULTS.md](RESULTS.md), with the Claude Code versions behind every figure. The README no longer carries the details.
- **A warning for sessions too large to reopen.** Above about 950,000 tokens the full history can't be rebuilt, so `plan` says so and `run` stops before spending. `--force` overrides it.
- **A warning for forked sessions.** A "btw" side session starts with its parent's records, so its score covers both. `plan` warns, and `overview` lists forks apart from the totals.
- **Free tests** in `tests/`.

### Changed

- **Files after a compaction.** The text now says that newer versions of Claude Code leave pointers to recent files instead of putting the files back.
- **Reading older scores.** The skill now gives the Claude Code versions when it relays past scores, and suggests scoring a few recent compactions when yours ran on newer ones.

### Fixed

- **Summaries in other languages are accepted.** The check that a summary is one looked for English section names. It now also counts numbered sections.
- **Messages typed while the agent was working are counted** among the later messages that may restate something lost. Claude Code stores them apart, and the script missed them.
- **Sessions started from another session can be tested.** The self-test took the parent session's id, which Claude Code writes into its own setup, for a leak.
- **Claude Code's own tool and skill listings no longer stop a run.** The leak check could take one of their standard sentences for session content.
- **A raw tab in the extractor's reply no longer stops a run.**

No earlier score changes: the scoring itself is the same.

## 17 November 2026

- **Fixed:** a self-test no longer passes when a model call failed, when a reply could not be read, or when the full-history copy had compacted on reopening. A working folder listed by Claude Code no longer counts as a leak.
- **Added:** a clear message when the command-line `claude` is signed out, before anything is spent.
- **Changed:** results updated to 24 compactions; newer models in the price table.

## 8 November 2026, later the same day

- **Fixed:** the saving no longer counts the eval's own calls when a session evaluated itself. Compactions that nobody came back to can be tested.
- **Added:** four kinds of compaction (idle and returned, idle and unattended, too large, by hand).
- **Changed:** the eval must run from a fresh session.

## 8 November 2026

- **Fixed:** the self-test now closes every route by which the session reaches the agent, not only the summary. Earlier self-tests were not fair controls.
- **Added:** `overview`, a plain-language report across all scores; `tradeoff`, what a compaction saved beside what it lost; `history`, what each past result can be trusted for; one self-test per compaction.
- **Changed:** the log no longer suggests that it holds the settings in force at the compaction, which Claude Code does not record.

## 7 November 2026

First public version.
