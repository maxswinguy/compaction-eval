# Results, with their dates

Everything here comes from one person's sessions. Read it as an example of what the skill can tell you, not as a rating of compaction.

> **These results have an age.** They were measured from November to December 2026, on compactions made by Claude Code 2.1.286 to 2.1.347. Compaction has changed several times over those versions and will change again. Before relying on a figure below, score a few of your own recent compactions.

## The scores: 58 compactions from 40 sessions

| | |
|---|---|
| Things that mattered, kept | 1,744 of 2,004 (87%) |
| Blurred or lost | 135 and 125 |
| Of those, would have led to a wrong action | 59 |
| Weighted retention | 75.3% to 100%, average 91.8% |
| Emptied summaries, on the self-tests | 0% to 9.6% |
| Estimated saving on the calls that followed, net of writing the summaries | about $319 in all, at API list prices |

54 of the 58 are idle compactions. 53 ran on Opus 5.5, 3 on Sonnet 5.5 and 2 on Fable 5.2. One session accounts for 12 of them. Two side sessions are left out, because their questions covered another session's work.

### By size of the session before the compaction

| Tokens before | Compactions | Average retention | Critical losses each |
|---|---|---|---|
| Under 300,000 | 22 | 95.0% | 0.50 |
| 300,000 and above | 36 | 89.8% | 1.33 |

### By kind of compaction

| Kind | Compactions | Average retention |
|---|---|---|
| Idle, the user came back | 40 | 92.0% |
| Idle, nobody came back | 14 | 93.0% |
| Session grew too large | 3 | 85.8% |
| Asked for by hand | 1 | 83.0% |

The last two are too few to compare with the others.

### By kind of information

| Kind | Kept | Critical losses |
|---|---|---|
| Rulings | 275 of 296 (93%) | 10 |
| Exact ids and paths | 403 of 446 (90%) | 5 |
| Constraints ("never do X") | 268 of 301 (89%) | 21 |
| Open tasks | 193 of 221 (87%) | 11 |
| Decisions | 148 of 176 (84%) | 2 |
| Facts | 457 of 564 (81%) | 10 |

## What changed in compaction along the way

Claude Code used to put recently used files back into the conversation after a compaction. Counting all 282 compactions on this computer on 18 December, scored or not: before version 2.1.335, 217 of 239 got at least one file back; on 2.1.335, 5 of 13; from 2.1.337 on, none of 30. Claude gets pointers to the files instead, and can read them again.

Of the 58 scores, 45 had at least one file put back and 13 had pointers only.

| Tokens before | Files put back | Pointers only |
|---|---|---|
| 200,000 to 300,000 | 95.4%, 0.39 critical losses each (18) | 92.8%, 1.00 (4) |
| 300,000 to 400,000 | 90.6%, 0.64 (11) | 92.8%, 1.50 (4) |
| 400,000 to 600,000 | 91.0%, 1.33 (9) | 83.6%, 2.20 (5) |

Critical losses are higher without files at all three sizes, while the average score goes both ways. The groups are small and nothing was controlled, so this is a lead, not a finding. The 7 sessions above 600,000 tokens all had files put back.

## Two small tests

**Does re-reading give back what was lost?** (19 December 2026, six sessions on versions 2.1.330 to 2.1.347, 207 questions.) The compacted agent answered the same questions again after re-reading something. The summaries had blurred or lost 37 answers.

| Re-read after the compaction | Tokens added | Recovered, of 37 | Critical losses left (9 at first) |
|---|---|---|---|
| Nothing, asked again | 0 | 5 | 7 |
| Kickoff, plan and status files | about 14,000 | 13 | 6 |
| The conversation, without tool calls or results | about 6,000 | 25 | 2 |
| The conversation, with tool calls and the start of their results | about 51,000 | 28 | 2 |

One run each. It tests recall, not what the agent does next. These conversations were short: over the 291 compactions on this computer a day later, the median is about 13,000 tokens.

**Do compaction instructions help?** (2 December 2026, one session, compacted twice with the `pair` command.) Asking the summary to keep prohibitions, next steps and exact ids took retention from 66.7% to 85.9%, and critical losses from 5 to 1. One session, so an example of what `pair` shows and nothing more.

## What these results cannot say

- **Which setting is better.** No setting was varied between the 58.
- **Whether a loss cost anything in practice.** The score counts what the agent could no longer answer.
- **What a summary states wrongly.** The questions look for what is missing. By a text search, 196 of the 282 summaries said a closing message still had to be sent. In 193 of those, Claude Code had kept a full last reply right beside the summary, so it had very likely been sent. No score counts that.
- **How compaction does on your work.**
