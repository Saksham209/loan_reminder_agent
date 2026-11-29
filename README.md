# Lumen Finance EMI reminder voice agent

An outbound voice agent for a fictional lender. It confirms who it is speaking to, reminds the borrower of an EMI in English or Hindi, responds to what they say and records a structured outcome.

Built with LiveKit Agents: Sarvam for speech-to-text and voice, Claude Sonnet 4.6 for the conversation, and DeepSeek (on DeepInfra) for call analysis and evals.

| Looking for | Where |
|---|---|
| Eval report: results, failures found, what we changed and what is next | [docs/EVAL_REPORT.md](docs/EVAL_REPORT.md) |
| Test scenarios: persona, script and expected record | [docs/SCENARIOS.md](docs/SCENARIOS.md) |
| Dashboard of call outcomes and eval results | [docs/dashboard.html](docs/dashboard.html): clone or download, then open it in a browser |
| Design decisions and trade-offs | [docs/ARCHITECTURE_DECISIONS.md](docs/ARCHITECTURE_DECISIONS.md) |
| Mock borrowers | [data/borrowers.csv](data/borrowers.csv) |

1. [Set up](#1-set-up)
2. [Run the agent](#2-run-the-agent)
3. [Run simulations](#3-run-simulations)
4. [Run the evals](#4-run-the-evals)

Then: [how a conversation works](#how-a-conversation-works), [design decisions](#design-decisions), [latency](#latency-and-voice), [project layout](#project-layout) and [known limits](#known-limits).

## 1. Set up

You need **Python 3.14** and accounts with LiveKit Cloud, Anthropic, Sarvam and DeepInfra.

```bash
python -m venv .venv
.venv\Scripts\activate          # macOS or Linux: source .venv/bin/activate
pip install -r requirements.txt
```

Copy the sample environment file and fill in your keys:

```bash
copy .env.sample .env           # macOS or Linux: cp .env.sample .env
```

| Key in `.env` | Used for |
|---|---|
| `LIVEKIT_URL`, `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET` | The LiveKit room for live calls |
| `SARVAM_API_KEY` | Speech-to-text and voice |
| `ANTHROPIC_API_KEY` | The agent's language model |
| `DEEPINFRA_API_KEY` | Call analysis, the simulated borrower and the eval judge |

Run every command below from the project root. Tested on Windows with livekit-agents 1.9.0 and deepeval 4.3.6.

## 2. Run the agent

Live calls need two terminals. You play the borrower in your browser.

```bash
python agent.py dev                  # terminal 1: the agent. Restart it after any change
python caller.py demo S01            # terminal 2: places the call
```

`caller.py` takes a run name, then any scenario IDs:

| Command | Does |
|---|---|
| `python caller.py demo S01` | One scenario |
| `python caller.py demo S01 S07 S09` | Several, one after another |
| `python caller.py demo` | All scenarios |

For each call it shows who you are (name and date of birth) and what to say. Press Enter, then join in the browser tab it opens and allow the microphone. Good ones to try: `S01` pays on time, `S07` switches from Hindi to English, `S09` financial hardship.

Each call produces:

| File | Contents |
|---|---|
| `runs/demo/calls/` | Transcript, tool calls and per-turn latency |
| `runs/demo/records/` | The outcome record, written after the call |
| `runs/demo/audio/` | The recording: borrower on the left, agent on the right |

- A **run name** stands for one version of the agent. After changing the code, prompt or data, use a new one.
- Audio needs session recording to be on in your LiveKit project.
- If a record is missing, run `python analysis.py`.
- The greeting and holding phrases are pre-recorded in `assets/fillers/`. After editing one in `fillers.py`, run `python fillers.py`.

## 3. Run simulations

No human is needed: a model plays the borrower in text, against the real prompt, tools and agent model. Calls are saved and analysed like live ones.

```bash
python -m evals.simulate myrun S01
```

The full run is 35 calls: scenarios S01 to S15 twice, plus a third pass of the five hardest. Calls run one at a time and take about 30 minutes.

```powershell
# PowerShell
$once = 1..15 | ForEach-Object { "S{0:D2}" -f $_ }
foreach ($id in $once + $once + "S04","S08","S09","S10","S12") { python -m evals.simulate myrun $id }
```

```bash
# bash
for id in S{01..15} S{01..15} S04 S08 S09 S10 S12; do python -m evals.simulate myrun $id; done
```

Text calls cannot test latency, interruptions or silence. S16 (repeats another flow) and S17 (a silent caller) are left out.

Each scenario's persona, script and expected record are in [docs/SCENARIOS.md](docs/SCENARIOS.md). The scored source, `data/scenarios.json`, also lists the tools expected and forbidden and what the agent must and must not do.

## 4. Run the evals

Scoring reads saved calls, simulated or live, so run the calls first.

```bash
python -m evals.score myrun                  # code checks and LLM judge
python -m evals.score myrun --rules-only     # code checks only, free
```

A summary is printed, and each call's results are saved in `runs/myrun/scores/`. Scoring 35 calls takes about 12 minutes and $1.20 for the judge.

**See the results in a browser** by opening [docs/dashboard.html](docs/dashboard.html): checks passed, outcomes, latency, and each call with its record, failed checks and transcript. It shows the final simulated run (`sim3`), with latency from the live calls. To rebuild it, or to show another run:

```bash
python -m evals.dashboard                  # the final run, sim3
python -m evals.dashboard myrun            # any scored run
```

The written findings are in the [eval report](docs/EVAL_REPORT.md).

| Metric | Scored by |
|---|---|
| Outcome record matches the scenario | Code |
| Payment date captured | Code |
| Right tools called | Code |
| No loan details before verification | Code (word list) and judge |
| Guardrails: waivers, false claims, invented facts, off topic, stop requests | Judge |
| Scenario's must and must-not | Judge |
| Tone: not rude or pressuring | Judge |
| Analysis record is accurate | Judge |
| Turns, words per turn and duration | Code |
| Latency, median and p90 (live calls only) | Code |

- The scenario checks assume the borrower played the script, including on live calls.
- `--rules-only` replaces any judge scores already saved for that run.
- Saved calls contain everything said. Keep calls with real personal details out of the repository.

## How a conversation works

1. A recorded greeting plays as soon as the borrower picks up.
2. The agent confirms the name and asks for a date of birth. Code checks it, with two attempts. Nothing about the loan is said before this passes.
3. It states the amount and due date, or the days overdue and the latest date it can be paid.
4. It responds to the borrower, as below.
5. It says goodbye and hangs up. The call is analysed afterwards.

| The borrower | The agent | Outcome |
|---|---|---|
| Will pay by the due date | Records the date, offers a payment link | `will_pay` |
| Will pay after the due date | Accepts it if overdue and within 28 days of the due date; otherwise asks once for an earlier date | `promise_to_pay` |
| Says they have paid | Offers a human, since it cannot confirm payments | `payment_claimed` |
| Cannot pay | Stops asking for money, offers a human | `hardship` |
| Disputes the loan or amount | Asks whether a human should look into it | `dispute` |
| Asks for a human | Transfers | `human_requested` |
| Asks to be called later | Takes a time | `callback_requested` |
| Is a relative, or a wrong number | Gives no details; asks a relative to say Lumen Finance called | `third_party`, `wrong_number` |
| Fails or refuses verification | Closes politely | `verification_failed` |
| Is rude or off topic | Redirects once, offers a human, ends | `no_commitment` |
| Asks to stop | Ends at once | `stop_requested` |
| Goes silent | Checks in twice, then hangs up | `no_response` |
| Switches between English and Hindi | Follows | |

The record is `{borrower_id, verified, outcome, promise_to_pay_date, payment_link_sent, escalate_to_human, notes}`. When several outcomes fit, the order in `analysis.py` decides.

## Design decisions

- **The model asks, code decides.** Tools check identity, payment dates and whether a link may be sent.
- **Loan details reach the model only after verification,** so it cannot leak them earlier.
- **Analysis runs after hang-up,** so it works however a call ends. Facts the code knows are never left to the model.
- **Recorded audio** covers pickup and tool waits.
- **The judge assesses only the agent,** never the simulated borrower.

The reasoning, what broke and how it was fixed: [docs/ARCHITECTURE_DECISIONS.md](docs/ARCHITECTURE_DECISIONS.md).

## Latency and voice

Measured on five live calls, 39 replies: the wait from when the borrower stops speaking until the answer starts. On tool calls a recorded phrase plays before then.

| Reply | Median | p90 |
|---|---|---|
| Normal | 2.9 s | 3.6 s |
| After a tool call, including a 1.5 s simulated backend wait | 5.8 s | 6.4 s |

The language model is the largest part: 1.2 s at the median to its first token, and a tool call needs two model requests. A transcript takes about 0.7 s and the first audio 0.24 s.

| What we changed | Effect |
|---|---|
| Recorded greeting | First sound after pickup: 4.3 s to 0.36 s |
| Recorded holding phrases | The borrower hears something during tool calls |
| Longest end-of-turn wait cut from 2.5 s to 0.8 s | Reply after an interruption: about 4.4–5.1 s to 2.8 s |

**Why Sarvam,** for both speech-to-text and voice: it is a cost-efficient balance of Hindi-English code-switching and price for Indian borrowers. Better options include ElevenLabs and Cartesia, but they are costly to test with, so we have not tried them.

The trade-off we measured: we started with Deepgram for speech-to-text, which sometimes wrote Hindi-English speech in other scripts. Sarvam has not, but a transcript takes about 0.72 s instead of 0.24 s.

## Project layout

| Path | Contents |
|---|---|
| `agent.py` | The live agent, its tools and call handling |
| `prompts/system_prompt.md` | The system prompt |
| `fillers.py`, `assets/fillers/` | Recorded greeting and holding phrases |
| `analysis.py` | Builds the outcome record after a call |
| `caller.py` | Places live calls for the scenarios |
| `deepinfra.py` | Client for the analysis and eval models |
| `borrowers.py`, `data/borrowers.csv` | 10 invented borrowers; due dates are relative to today |
| `data/scenarios.json` | 17 scenarios |
| `evals/` | Simulator, code checks, judge, scoring and the results page |
| `runs/` | Saved calls, records, audio and scores |

## Known limits

- **With more time,** we would try a faster model to cut the wait, close rude or evasive calls in code instead of relying on the prompt, format spoken amounts and dates in code, and test by voice on scenarios the prompt was never tuned on.
- The payment link and human handoff are mocks. Nobody joins the call.
- In a live call with a rude borrower, the agent kept asking about payment after they refused a human.
- Handling a failed tool is only a prompt rule. No tool failed in testing, so it is untested.
- Voicemail detection and code-formatted spoken numbers are not built.
- The greeting does not announce that the agent is automated; it says so if asked.
