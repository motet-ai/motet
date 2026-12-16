"""
Motet - Memory constants

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-01

Description:
    Shared constants for memory tagging, scoping and recall. Used by the
    memory manager, the memory commands, orchestration, conversation
    commands and builtin tools so conversation tags, the kinds of rows that
    are never facts, and the recall thresholds are the same everywhere.

Dependencies:
    - None (plain values)

Usage:
    from motet.core.memory.constants import (
        CONVERSATION_SCOPE_TAG_PREFIX, EPISODE_MEMORY_TYPES, RECALL_MIN_SIMILARITY,
    )
    tag = f"{CONVERSATION_SCOPE_TAG_PREFIX}{conversation_id}"
    facts = [m for m in items if m.type not in EPISODE_MEMORY_TYPES]

Notes:
    - Episode rows (the agent's replies, transcript rows, tool invocations,
      raw user messages) belong to their conversation. They are never
      indexed into the long-term vector store and never returned by
      long-term recall or memory search.
    - The cosine floors (recall, forget and its margin, the weak match,
      conversation search, the event anchor) are the embedding model's and
      live in ``motet.core.memory.floors``, set by the memory evaluation;
      this module holds the counts, budgets and keyword floors, which do
      not move with the model.
    - Forget by description uses stricter bars than recall: the model's
      forget floor keeps a loosely related fact, and the margin below the
      best match keeps a sibling fact ("my favourite fruit is the
      persimmon" leaves "My favourite fruit is mango" in place).
    - The turn's fact budget: at most ``FACTS_PER_TURN`` recalled facts in
      ``FACT_TOKENS_PER_TURN`` tokens (characters / 4), plus up to
      ``PINNED_FACTS_PER_TURN`` pinned facts in ``PINNED_TOKENS_PER_TURN``.
      Pinned facts are read from their own indexes (newest first, at most
      ``PINNED_FACTS_READ`` per owner), however many newer facts the owner
      has, and injected safety-critical first, then explicitly pinned, then
      automatic pins (stated, confirmed or admin profile facts), newest
      first within each. A fact whose line does not fit is skipped, never
      cut. A question about the past adds the facts the injected ones replaced, within
      ``HISTORY_FACTS_PER_TURN`` / ``HISTORY_TOKENS_PER_TURN``.
    - Standing instructions (current ``instruction`` facts from a trusted
      source) come before the facts, from their own indexes (at most
      ``INSTRUCTIONS_READ`` per owner), the project's then the person's,
      newest first, at most ``INSTRUCTIONS_PER_TURN`` in
      ``INSTRUCTION_TOKENS_PER_TURN``; they never take a pinned slot.
    - A weak match (some fact clears ``RECALL_MIN_SIMILARITY``, but the
      best fused score among them is under ``WEAK_MATCH_BELOW``: broad,
      combined and indirect questions such as "Plan my week" or "What
      should I cook tonight?") admits facts down to cosine
      ``WEAK_MATCH_MIN_SIMILARITY``, at most ``WEAK_MATCH_FACTS_PER_TURN``
      in ``FACT_TOKENS_PER_TURN``. Measured over 200 facts of one person,
      it took needed recall from 0.71 to 0.85 for about 38 tokens a turn;
      the facts such questions need score 0.20 to 0.30 and share no word
      with them. A question no fact clears is not relaxed: unrelated
      questions score up to about 0.27 against a person's facts, so
      relaxing it would give them a fact.
    - Forget by subject matches the decrypted subjects, not embeddings: a
      bare description scored "where I live" 0.46 against the subject "home
      city" and 0.55 against "hometown", and "my favourite food" 0.65
      against "favourite fruit", so no similarity bar separates a match from
      a miss. A forget that matches nothing returns the
      ``FORGET_CANDIDATES`` closest current facts instead, so the model can
      pick one by id.
"""

# Tag prefix for scoping memories/vector items to a conversation.
CONVERSATION_SCOPE_TAG_PREFIX = "conversation:"
#: A transcript record: one turn of a conversation, indexed for conversation search; never a fact.
EXCHANGE_TYPE = "exchange"
# The stored type of a fact row (``core.memory_store`` writes facts with it).
FACT_ROW_TYPE = "fact"
# How many facts the sealed term index names for a question beside the KNN's hits and the newest rows.
FACT_TERM_CANDIDATES = 20

# Row types that are conversation episodes, not facts: never indexed into the
# long-term vector store, never returned by long-term recall or search.
EPISODE_MEMORY_TYPES = frozenset(
    {
        "assistant_response",
        "conversation_transcript",
        "tool_invocation",
        "user_message",
    }
)

# Scopes whose rows are facts about a person or a project. They carry no
# conversation tag or conversation id; the conversation they came from is
# provenance in ``metadata["source_conversation_id"]``.
FACT_SCOPE_TYPES = frozenset({"principal", "global"})

# Minimum keyword coverage (``|query ∩ row| / |query|``, head-biased) for a
# row from the principal's recent facts in long-term recall.
RECALL_MIN_KEYWORD_RELEVANCE = 0.5

# Forget by description: a fact is deleted when its cosine similarity to the
# description is at least the model's forget floor and within its forget
# margin of the best match (``motet.core.memory.floors``). A fact recall found
# by keywords only (not indexed yet, or no vector store) needs keyword coverage
# of at least FORGET_MIN_KEYWORD_COVERAGE. At most FORGET_MAX_MATCHES facts per call.
FORGET_MIN_KEYWORD_COVERAGE = 0.8
FORGET_MAX_MATCHES = 10
# A forget that matched nothing names at most this many of the caller's
# closest current facts (id, text, subject) for the model to choose from.
FORGET_CANDIDATES = 5

# The turn's recalled-facts block: at most FACTS_PER_TURN facts in
# FACT_TOKENS_PER_TURN tokens, plus pinned facts within their own cap.
FACTS_PER_TURN = 8
FACT_TOKENS_PER_TURN = 600
PINNED_FACTS_PER_TURN = 5
PINNED_TOKENS_PER_TURN = 200
# The turn's standing instructions (current instructions from a trusted
# source), in their own part of the block before the facts and their own cap.
INSTRUCTIONS_PER_TURN = 20
INSTRUCTION_TOKENS_PER_TURN = 600
# A weak match: some fact clears the model's recall floor, and the best fused
# score among them is under its ``weak_match_below``. The turn then admits
# facts down to the model's ``weak_match_min_similarity``, at most
# WEAK_MATCH_FACTS_PER_TURN in FACT_TOKENS_PER_TURN (one recall at the lower
# floor, filtered).
WEAK_MATCH_FACTS_PER_TURN = 12
# A question about the past: the facts the injected ones replaced, as
# "previously" lines, within their own cap.
HISTORY_FACTS_PER_TURN = 4
HISTORY_TOKENS_PER_TURN = 150

# Facts an explicit write compares against for supersede and duplicates
# (the owner's newest facts in the project).
FACT_SCAN_LIMIT = 500

# Index of every fact row in a project, and of its project (global-scope) facts.
FACTS_INDEX = "idx:facts"
PROJECT_FACTS_INDEX = "idx:project_facts"
# The facts every turn injects as pinned: a principal's current pinned facts from
# a trusted source (one index per principal), and the project's.
PRINCIPAL_PINNED_FACTS_INDEX = "principal:{principal_id}:pinned:idx"
PROJECT_PINNED_FACTS_INDEX = "idx:project_pinned_facts"
# Pinned facts the turn reads per owner before the policy and the pinned budget.
PINNED_FACTS_READ = 50
# A principal's standing instructions (one index per principal), and the project's.
PRINCIPAL_INSTRUCTIONS_INDEX = "principal:{principal_id}:instructions:idx"
PROJECT_INSTRUCTIONS_INDEX = "idx:project_instructions"
# Instructions the turn reads per owner before the policy and the instruction budget.
INSTRUCTIONS_READ = 50

# A bundle's project facts, per bundle and project: at most this many current
# or held at once, and at most this many written in any 24 hours (counted
# from the stored rows, superseded ones included). Writes past either are
# refused and logged.
BUNDLE_PROJECT_FACTS_MAX = 200
BUNDLE_PROJECT_FACT_WRITES_PER_DAY = 50
