# Building your first command

You will build a command end to end: a text analyser that counts words, guesses at sentiment and keeps a history of what it saw. You write it, test it with no stack, run it on your machine, publish it and call it. It takes about twenty minutes.

A command is the unit of work in Motet: a function that an agent, a schedule, a workflow, the API or another command runs by name. Yours go in a bundle. You need `motet` installed, and for step 6 a stack you may publish to; [Your first bundle](./your-first-bundle.md) has both.

## 1. Scaffold a bundle

```bash
motet bundle init text-tools
cd text-tools
```

The bundle's namespace, its name unless you choose another, prefixes everything in it. This command will be `text-tools.text_analysis`.

## 2. Write the command

Save this as `commands/text_analysis.py`:

```python
"""
Text Analysis Command

Analyzes text and keeps a short per-user history in the bundle's state.
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from typing import Any, Dict

from pydantic import Field

from motet_sdk import BaseCommandData, MotetContext, motet

logger = logging.getLogger(__name__)

class TextAnalysisData(BaseCommandData):
    """Input for the text analysis command."""

    text: str = Field(..., description="Text to analyze")
    keep_history: bool = Field(
        default=True,
        description="Keep a short history of this user's analyses in the bundle's state",
    )

@motet.command(timeout_seconds=60)
def text_analysis(data: TextAnalysisData, motet: MotetContext) -> Dict[str, Any]:
    """Analyze text for length, word frequency, and rough sentiment."""
    if not data.text.strip():
        raise ValueError("Text cannot be empty")
    if len(data.text) > 100_000:
        raise ValueError("Text too long (max 100KB)")

    logger.info("text_analysis started: %d characters", len(data.text))

    words = re.findall(r"\b\w+\b", data.text.lower())

    positive = {"good", "great", "excellent", "wonderful", "amazing"}
    negative = {"bad", "terrible", "awful", "horrible", "worst"}
    hits_positive = sum(1 for w in words if w in positive)
    hits_negative = sum(1 for w in words if w in negative)

    if hits_positive > hits_negative:
        sentiment = "positive"
    elif hits_negative > hits_positive:
        sentiment = "negative"
    else:
        sentiment = "neutral"

    word_count = len(data.text.split())
    results: Dict[str, Any] = {
        "word_count": word_count,
        "char_count": len(data.text),
        "sentence_count": len(re.split(r"[.!?]+", data.text)),
        "most_common_words": [
            {"word": w, "count": c} for w, c in Counter(words).most_common(5)
        ],
        "sentiment": sentiment,
        "sentiment_scores": {"positive": hits_positive, "negative": hits_negative},
    }

    if data.keep_history:
        history = motet.state.get("analyses", scope="user") or []
        results["previous_analyses"] = len(history)
        history.append({"excerpt": data.text[:100], "word_count": word_count, "sentiment": sentiment})
        motet.state.set("analyses", history[-20:], scope="user")

    logger.info("text_analysis done: %d words, %s", word_count, sentiment)
    return results
```

Three things carry over to every command you write:

- **The input is a model.** The runtime validates a payload against it before your function is called, so `data` already has the types you asked for. Write each field's description as though a model will read it, because one will: the descriptions and the first line of the docstring are [indexed for discovery](./tool-ecosystem.md#descriptions-are-indexed-for-discovery), which is how an agent searching the catalog finds your command.
- **Return plain data, and raise on failure.** The decorator wraps the result so every command answers in the same shape, and it records an exception with the command id and worker attached. Do not catch an exception only to log it and raise it again. Catch when you can do something about it: a fallback, a retry, a partial result.
- **`motet` is how a command reaches everything else:** the bundle's state, memory, tools, the vault, models and other commands. Nothing is imported and nothing is constructed, which is what lets the same function run in a worker, in a test, and for a different organization without changing.

The history is the bundle's own data, so it goes in `motet.state`, a key-value store only this bundle sees. `scope="user"` keeps one history for each person in the project, and the context supplies which person: the command passes no organization, no person and no conversation id. [Bundle state](./sdk-reference.md#bundle-state) covers the scopes. `motet.memory` is something else: the person's long-term memory, facts about them that the agent recalls in later conversations. A command's reports and progress do not belong there.

## 3. Declare what it reaches

A bundle's code reaches only its own parts unless the manifest names more. `motet.state` is one of its own parts, so this command needs no declaration. Anything beyond them takes a line under `permissions` in `manifest.yaml`. A command that also read the person's facts with `motet.memory.recall` would say:

```yaml
permissions:
  memory: read
```

Without it, the first `motet.memory` call is refused with a message that names the area and the level to declare. [Permissions and credentials](./sdk-permissions-and-credentials.md) lists every area.

## 4. Test it

Call the function directly and hand it `MockMotetContext`: no worker and no stack. It gives a command only the helpers you pass it, and one you leave out is `None`, so a command that reaches for it fails in the test. `state` is the exception: an in-memory store that behaves as the runtime's does, so the test reads back what the command kept.

Save this as `tests/test_text_analysis.py`:

```python
import pytest
from motet_sdk.testing import MockMotetContext

from commands.text_analysis import TextAnalysisData, text_analysis

def test_counts_words():
    motet = MockMotetContext()
    result = text_analysis(
        data=TextAnalysisData(text="This is a test sentence."),
        motet=motet,
    )
    assert result["word_count"] == 5
    assert result["sentiment"] == "neutral"
    assert result["previous_analyses"] == 0
    assert motet.state.get("analyses", scope="user")[0]["word_count"] == 5

def test_rejects_empty_text():
    with pytest.raises(ValueError, match="Text cannot be empty"):
        text_analysis(
            data=TextAnalysisData(text="   "),
            motet=MockMotetContext(),
        )
```

`pytest` does not come with the SDK; install it in the same environment as the CLI first (`pip install pytest`).

```bash
python -m pytest tests/test_text_analysis.py -v
```

Both tests pass.

## 5. Run it on your machine

```bash
motet bundle lint .
motet bundle run text_analysis . --in-process --data '{"text": "A great day."}'
```

```text
✅ command text-tools.text_analysis (0.001 s)
{
  "word_count": 3,
  "char_count": 12,
  ...
  "sentiment": "positive",
```

## 6. Publish and call it

```bash
motet deploy dir-deploy .
motet command run text-tools.text_analysis --data '{"text": "This is a wonderful day! The weather is great."}' --json
```

The answer carries the same fields, with `previous_analyses` counting up on each call you make as the same person.

## What you have

A command that agents, schedules, workflows and the API can run by name, with a test that needs no stack. A passing unit test shows the logic is right; only the publish showed the command is reachable.

Next: [Compose commands](./command-composition-patterns.md) calls commands from commands, in sequence and at the same time.

Also from here:

- [From your machine to production](./from-your-machine-to-production.md): `motet bundle check`, CI, staging and rollback
- [See what your agent did](./see-what-it-did.md): the record of each run
- [Test a bundle](./testing-strategies.md): testing beyond one function
- [The commands routes](./api-reference.md#commands-api): list, describe and run a command over HTTP
