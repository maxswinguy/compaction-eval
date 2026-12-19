# Results, with their dates

Everything here comes from one person's sessions. Read it as an example of what the skill can tell you, not as a rating of compaction.

> **These results have an age.** They were measured in November and December 2026, on compactions made by Claude Code 2.1.286 to 2.1.352. Compaction changed during those weeks and will change again. The skill tells you when your own scores stop describing what you get; for the ones below, go by the versions.

## The scores: 63 compactions from 43 sessions

In December, Claude Code stopped putting recently used files back into the conversation after a compaction. It leaves pointers to them instead, and Claude can read them again. So the scores are in two groups: the compactions that behaved like today's, with pointers only, and the earlier behaviour, with at least one file put back. Pointers only also happened now and then before December, so the first group spans versions too.

| | Like today's | Earlier behaviour | All |
|---|---|---|---|
| Compactions | 18 | 45 | 63 |
| Things that mattered, kept | 542 of 637 (85%) | 1,359 of 1,542 (88%) | 1,901 of 2,179 (87%) |
| Blurred, lost | 54, 41 | 94, 89 | 148, 130 |
| Of those, would have led to a wrong action | 24 | 38 | 62 |
| Weighted retention, average | 90.8% | 92.5% | 92.0% |
| Weighted retention, range | 79.3% to 97.6% | 75.3% to 100% | 75.3% to 100% |
| Estimated saving on the calls that followed, net of writing the summaries, at API list prices | $89 | $257 | $346 |

Emptied summaries scored 0% to 9.6% on the self-tests behind these scores. 59 of the 63 are idle compactions. 58 ran on Opus 5.5, 3 on Sonnet 5.5 and 2 on Fable 5.2. One session accounts for 12 of them. Two side sessions are left out, because their questions covered another session's work.

### By size of the session before the compaction

| Tokens before | Like today's | Earlier behaviour |
|---|---|---|
| 200,000 to 300,000 | 92.8%, 1.00 critical losses each (4) | 95.4%, 0.39 (18) |
| 300,000 to 400,000 | 93.4%, 1.17 (6) | 90.6%, 0.64 (11) |
| 400,000 to 600,000 | 87.1%, 1.57 (7) | 91.0%, 1.33 (9) |
| 600,000 and above | 92.7%, 2.00 (1) | 90.0%, 1.71 (7) |

Two readings, neither controlled. More of what matters critically is lost as sessions grow, under both behaviours. And critical losses are higher without files in every row, but the gap is uneven, the groups are small, and it narrowed when five more compactions were scored. It may not be there at all.

### By kind of compaction, all scores

| Kind | Compactions | Average retention |
|---|---|---|
| Idle, the user came back | 44 | 92.2% |
| Idle, nobody came back | 15 | 93.3% |
| Session grew too large | 3 | 85.8% |
| Asked for by hand | 1 | 83.0% |

The last two are too few to compare with the others.

### By kind of information

| Kind | Like today's | All | Critical losses, all |
|---|---|---|---|
| Rulings | 83 of 92 (90%) | 307 of 330 (93%) | 10 |
| Exact ids and paths | 135 of 144 (94%) | 437 of 482 (91%) | 6 |
| Constraints ("never do X") | 100 of 114 (88%) | 299 of 333 (90%) | 21 |
| Open tasks | 59 of 71 (83%) | 205 of 236 (87%) | 12 |
| Decisions | 44 of 56 (79%) | 167 of 196 (85%) | 2 |
| Facts | 121 of 160 (76%) | 486 of 602 (81%) | 11 |

## Takeaways, and what would overturn them

| Takeaway | Rests on | Status in December 2026 | What would overturn it |
|---|---|---|---|
| From inside a session, you can't see what a compaction lost | How compaction works: the agent only has the summary | Holds on any version | Compaction that keeps everything |
| A score means nothing until an emptied summary scores near 0 on the same compaction | Self-tests at 41% to 72% while other routes were left open | Holds on any version | Nothing seen so far |
| More is lost critically above about 300,000 tokens | 0.50 critical losses each under it (22 compactions), 1.24 above (41) | Same direction under both behaviours, but less marked in those like today's (1.00 and 1.43, with only 4 under 300,000) | Ten or so recent compactions above 300,000 with few critical losses |
| Rules and prohibitions are the most common critical loss | 21 of 62 | Holds so far: 8 of 24 in compactions like today's | Another kind taking the lead in recent scores |
| Facts survive worst | 81%, and 76% in compactions like today's | Holds so far | Same |
| A compaction nobody came back to keeps about as much | 15 compactions at 93.3% and 0.67 critical losses each, against 44 at 92.2% and 0.80 | Holds so far, both behaviours mixed | A gap of several points with more scores |
| The summary often says the closing message is still to be sent | A text search: 196 of 282 summaries by 18 December | No sign of change, on few cases: 5 of 7 idle compactions from 2.1.347 on | The same search on more compactions by newer versions |
| Re-reading the conversation gives back most of what was lost | The test below: six sessions, one run each | Recent and small | The same test on other sessions |
| Files put back go with better scores | A correlation in the first rounds | **Outdated:** files no longer come back | |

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

- **Which setting is better.** No setting was varied between the 63.
- **Whether a loss cost anything in practice.** The score counts what the agent could no longer answer.
- **What a summary states wrongly.** The questions look for what is missing, so no score counts a false statement such as the one about the closing message.
- **How compaction does on your work.**
