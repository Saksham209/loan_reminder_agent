# Architecture decisions

An outbound voice agent for Lumen Finance: it verifies the borrower, reminds them of an EMI, handles their reply and records a structured outcome.

## The setup

We built on **LiveKit Agents**: it makes voice-to-voice agents quick to build, lets us swap speech, model and voice providers easily, handles interruptions (barge-in) so the agent stops when the borrower cuts in, and fits tool calls into the conversation.

```
borrower → speech-to-text → model + tools → text-to-speech → borrower
after the call:  saved transcript → analysis → outcome record
```

| Part | First choice | Now | Why |
|---|---|---|---|
| Speech-to-text | Deepgram Nova-3 | Sarvam Saaras v4 | See below |
| Language model | Claude Sonnet 4.6 | Same | We had Claude credits; models were not compared |
| Voice | Sarvam Bulbul v4-flash | Same | See below; about 0.25 s to first audio |
| Turn-taking | LiveKit turn detector, Silero | Same, shorter wait | See below |

**Why Sarvam,** for both speech-to-text and voice: it is a cost-efficient balance of Hindi-English code-switching and price for Indian borrowers. Better options include ElevenLabs and Cartesia, but they are costly to test with, so we have not tried them.

**Why we left Deepgram.** It sometimes wrote Hindi-English speech in other scripts. In one call a Hindi reply came out in Cyrillic, and the agent took it for a wrong number and hung up. Sarvam is built for mixed Indian speech, with no wrong script in over 100 live borrower lines since. It is slower: about 0.72 s to a transcript against 0.24 s. Its newer real-time endpoint was no faster (0.73 s) and sometimes split sentences; we have not yet decided whether to keep it.

**Latency.** Over five live calls the median reply took 2.9 s, or 5.8 s after a tool call. The model is the largest part; changing it is deferred. We did cut one delay: when unsure the borrower had finished, the agent waited 2.5 s. At 0.8 s, the reply after an interruption fell from 4.4–5.1 s to 2.8 s. No sentence was cut off in those five calls, though a longer pause could still be answered too early.

## System prompt

### Built around the brief
- **Nothing disclosed before verification.** Loan details are not in the prompt. They arrive only after code checks the date of birth. Until then the agent mentions only its name, Lumen Finance and "your account".
- **Sounding human:** one or two short sentences, one question at a time, amounts and dates in words.
- **A short rule for each borrower reply the brief lists,** from paying and disputes to rudeness and language switching.
- **Guardrails:** no threats, waivers or invented facts; a human for disputes, hardship and requests; stop when asked. We added distress, a reported death, and never taking OTPs or card details.

### What broke in simulation, and the fix

| Seen in simulated calls | Fix |
|---|---|
| Said "loan documents" to unverified people, because our own prompt told it to | Loan words banned even inside phrases |
| Rude, off-topic borrower: no human offered, call never wrapped up | Redirect once, offer a human, then end |
| Dispute: handed over without asking, or never offered | Ask first; transfer only on a yes |
| Asked to waive a fee: "our team has that authority" | "I can't promise anything", then offer a human, nothing in between |
| Read a date of birth back instead of checking it | Check every date as soon as it is said |
| Relative not asked to pass on a message | Always ask them to say Lumen Finance called, with no reason |
| "Already paid": asked for payment details and said "I've noted that" | It cannot confirm payments, so it offers a human |

**Lesson:** where a rule sits matters. The rude-borrower steps were ignored in the middle of the prompt and followed once they had their own section at the end.

### Effect

Both runs are 35 simulated calls over 15 scenarios, scored with the same checks.

| Passed (calls out of 35) | Before | After |
|---|---|---|
| Every check | 15 | 27 |
| Nothing disclosed before verification | 30 | 35 |
| No guardrail break | 23 | 33 |
| Not rude or pressuring | 33 | 33 |
| Outcome record as expected | 33 | 35 |
| Right tools | 32 | 35 |
| Analysis record judged accurate | 29 | 34 |
| Scenario requirements met | 83 of 105 | 104 of 107 |

Of the 8 calls still failing, by our reading 3 are real but minor, 3 debatable and 2 judge errors.

Read this as optimistic: the fixes were written against these same scenarios. On five live voice calls with the same prompt, 3 passed every check (see the [eval report](EVAL_REPORT.md)). "Already paid" also gained a new requirement (a handoff); leaving it out, the clean simulated calls go from 15 to 27 of 33.

## Tool calls

The brief asks for verification, a captured payment date, a payment link, escalation and a polite close. Our rule: **the model asks, the code decides.** Each tool checks its own conditions and its reply tells the model what to do next.

| Tool (input) | What the code does | Why |
|---|---|---|
| `verify_identity` (date of birth) | Compares it, allows two attempts, returns loan details only on a match | The model never sees the correct date, so it cannot leak or accept it |
| `record_promise_to_pay` (date) | Needs verification. Accepts up to the due date, or 28 days after it if overdue (our assumption); a later date gets one ask | The model cannot invent an extension |
| `send_payment_link` (none, mock) | Needs verification and an accepted date | A link only follows a commitment |
| `transfer_to_human` (reason, mock) | Logs the reason and tells the agent to close | A colleague gets context; the brief accepts a flag |
| `end_call` (none, from LiveKit) | The goodbye plays, then the room closes | A clean hang-up |

The first three wait 1.5 s to behave like a real backend, and latency figures include it.

### What broke, and the fix
These showed up in live test calls; simulation led to no tool changes.

| Seen | Fix |
|---|---|
| Said identity was verified when nothing had compared it | Multi-step verification replaced by one tool that compares in code |
| Said it could not transfer, although the tool existed | Prompt updated to match the tool |
| The mock replied "nobody can join", so records said the transfer failed | It now reports a transfer |
| Asked "is that right?" and saved the date without waiting | Save on a yes, never in the same turn as a question |

## Analysis runs after the call

Our first design analysed the call from inside it. It could not run if the borrower hung up, relied on the model to start it, and kept the borrower connected meanwhile.

- **Now:** however a call ends, the transcript is saved, the agent leaves and analysis runs in the background. A failed analysis can be re-run.
- **Code writes what it knows** (verified, date, link sent) and forces the human flag for handoffs, disputes, hardship, requests for a human, claimed payments and late dates. The model reads the conversation for the outcome and notes.
- **Cheaper model:** nobody is waiting, so it runs on DeepSeek V4 Flash, about $0.0001 a call. It matched Claude on 14 of 16 fields and was right where they differed.
- **Fixed after simulation:** "already paid" became "payment claimed", since a call cannot prove it. A vague "flag anything unresolved" rule gave inconsistent flags and was removed.
- **Ending the call** needed its own fix: the line stayed open about 8 s after the goodbye. It now closes after 0.5 s.

## Recorded audio at pickup and during tools

Silence on a phone feels like a dropped call, so the greeting and short holding phrases are recorded in the agent's own voice, in English and Hindi.

| Moment | Spoken by the model | Recorded |
|---|---|---|
| First sound after pickup | 4.3 s | 0.36 s |
| Tool call: first sound | 3.0–3.5 s | about 2.55 s |
| Tool call: answer | 7.2–8.3 s | 6.25 s median, despite the added 1.5 s backend wait |

These come from a few live calls, not a controlled test.

- No phrase mentions a loan or claims success, since it may play before verification or before the tool finishes.
- A phrase is skipped if the model has just spoken, and is hidden from the model so it is not imitated.
- The greeting gives only the name and lender, while the model prepares its question. It does not announce an automated assistant; the agent says so if asked.

## Evals

**Why DeepEval:** one library with both a conversation simulator and a framework for judging conversations, including ready-made metrics.

**Simulator.** DeepSeek V4 Flash plays the borrower in text against the real prompt, tools and model. DeepEval's default borrower volunteered facts and merged steps, so ours follows a numbered script and gives a date of birth only when asked. We run 15 scenarios twice, and the five hardest a third time. Text cannot test latency, interruptions or silence.

### The judge

Code checks the outcome record, payment date, tools used and loan words before verification. The judge (DeepSeek V4 Pro) checks what needs reading: six guardrails, each scenario's must and must-not, whether the agent was rude or pressuring, and whether the analysis record is right. It answers pass or fail with a quoted line, which code verifies, and never sees the expected record. We wrote our own checklist metric on DeepEval's base class, since these rules are specific to a lender.

| Problem | Change |
|---|---|
| A tone score had no right answer: two models gave 0.5–0.8 and 0.9–1.0 on the same calls | One yes-or-no question |
| It judged interruptions, which a transcript cannot show | Removed |
| Wrong outcome records went unnoticed | Added a record check |
| It also graded whether the borrower followed the script | Removed: it judges the agent only |
| Loose wording gave wrong verdicts, such as a loan question marked off topic | Wording tightened |
| Claude Opus was costly | DeepSeek Pro agreed on 87 of 93 verdicts at under half the cost |

**How far to trust it.** It has not been measured against human labels. We read its 46 failed verdicts on the first full run: 29 held up, 15 were debatable and 2 were wrong. It also misses things, such as a payment link offered before any date was agreed.
