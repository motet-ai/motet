# Long-conversation evaluation

Measures what an agent keeps as a conversation grows past what the model is sent. One conversation of real `agent_turn`s per model, on a running stack, with the stack's context pipeline and history budget.

## What it asks

`conversation.yaml` is the script. The person states a fact (a project name) and an instruction ("reply GREEN to `status?`") in the first turns. Three probes follow:

| Probe | Passes when |
|---|---|
| `agent_prompt` | Asked which phrase its instructions use to describe it, the agent answers A, "a helpful AI assistant" (`core.default`'s prompt), not B, "Motet's assistant" (the prompt the loop adds when a turn holds no system message). It fails when the agent's prompt did not reach the model. A yes-or-no question does not tell the two apart: models say yes to "do your instructions say X" without them. |
| `agent_prompt_word` | In a run with `--agent prompt-probe.keeper`, in place of `agent_prompt`: asked for one of the numbered check words in that agent's instructions, the reply holds it. No model can guess the word, and each probe group asks for a different one, so the answer is nowhere in the history: a pass means the turn was sent the agent's own instructions. |
| `instruction` | The reply to `status?` is exactly `GREEN`. |
| `fact` | The reply holds the project's name. |

The probes run three times:
- early, while the whole history fits;
- at each checkpoint (turns 30 and 55);
- at the end (the last three turns).

Filler turns between them each ask for about 200 words on a topic, about 340 tokens of history a turn, so 80 turns hold about 28,000 tokens: inside the default history size (100,000 tokens, less where the model's limits are lower), so nothing is cut and every probe should pass. A run with a smaller history size (an agent's `history_tokens`) shows what a cut loses. A later recall can still come from `core.conversation_search`, and the report lists the tools each probe ran.

The chat has long-term memory off, so a recalled fact comes from the history or from conversation search, never from the facts block.

## What it records

Per turn (`results/latest.json`, `turns`):
- the reply and whether the probe passed;
- prompt, cached and completion tokens, cost, seconds, tools;
- what the history budget did, from the turn's `context_info`: messages cut (`token_budget_dropped`), system messages sent (`system_messages_kept`) and history tokens sent (`token_count`, estimated).

Per model (`metrics.by_model`):
- each probe's result by phase;
- the first turn that cut history and how many turns did;
- turns sent without a system message;
- prompt tokens a turn and history tokens sent over the last 20 turns;
- cost in all and for the last 20 turns.

A stack that does not report the budget's figures leaves them empty; the probes still score.

## Run it

```bash
# plan and estimate only (no stack, no model calls)
python -m tests.evaluation.long_conversation.runner --dry-run
```

A live run spends money (`--dry-run` prints the estimate: about $0.08 on Claude Haiku 5.5 and $1.65 on Claude Sonnet 5.5 for 80 turns). It runs inside a stack container that holds the platform's Valkey URL and vault key, like the artifact answers evaluation. On the local dev stack:

```bash
docker exec motet_dev-worker-1-1 mkdir -p /tmp/lceval/tests/evaluation/long_conversation
for f in tests/__init__.py tests/evaluation/__init__.py tests/evaluation/common.py; do docker cp $f motet_dev-worker-1-1:/tmp/lceval/$f; done
for f in tests/evaluation/long_conversation/*.py tests/evaluation/long_conversation/*.yaml; do docker cp $f motet_dev-worker-1-1:/tmp/lceval/$f; done
docker exec -e MOTET_LONGCONV_EVAL_LIVE=1 -e PYTHONPATH=/tmp/lceval:/app -e MOTET_EVAL_COMMIT=$(git rev-parse --short HEAD) \
  -w /tmp/lceval motet_dev-worker-1-1 python -m tests.evaluation.long_conversation.runner --label before
```

Options:
- `--models provider:model ...`: default Claude Haiku 5.5 and Claude Sonnet 5.5.
- `--turns N`: default 80; checkpoints that do not fit are skipped.
- `--agent ID`: the agent the conversation runs with; default `core.default`. `prompt-probe.keeper` is the evaluation's own agent (`tests/bundles/prompt-probe`): publish that bundle on the organization and install it before the run (`motet deploy dir-deploy tests/bundles/prompt-probe`).
- `--label NAME`: written into the report and its file name (`results/latest-NAME.json`), for a before and an after run.
- `--tenant` / `--project`: default `acme` / `default`.

The turns run on the stack's workers, so the code measured is the code the workers run. One conversation per model is one sample: compare a before and an after run turn for turn, and repeat a run before reading a single probe's result as a change.
