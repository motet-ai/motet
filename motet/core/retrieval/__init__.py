"""
Motet - Retrieval over sealed text

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    What every index over tenant text shares: the term tokenizer and the
    keyed term handles (``terms``), and the sealed term index that gives
    lexical retrieval a deterministic candidate set without a plaintext term
    anywhere (``term_index``). Artifact chunks and transcript records use
    them; memory facts can.

Dependencies:
    - motet.core.retrieval.terms, motet.core.retrieval.term_index

Usage:
    from motet.core.retrieval.terms import tokenize
    from motet.core.retrieval.term_index import TermIndex
"""
