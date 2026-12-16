"""
Motet - Terms tests: the index tokenizer, handles and BM25 are stored format

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-20

Description:
    Pins what the sealed term index stores: the tokenizer's output for a
    fixed text (joined identifiers kept whole and split, stopwords and
    one-character tokens dropped, alphabetic words stemmed), the handle of
    a fixed term under a fixed key (HKDF salt and info, HMAC, 22 chars),
    the key changing with project and surface, and BM25's ranking and its
    constants. A change here is a change to every project's postings and
    ships as a data migration.

Dependencies:
    - motet.core.retrieval.terms

Usage:
    pytest tests/unit/core/retrieval/test_terms.py -q
"""

from __future__ import annotations

import pytest

from motet.core.retrieval import terms

pytestmark = pytest.mark.unit

TENANT_KEY = bytes(range(32))


def test_the_tokenizer_output_is_pinned() -> None:
    text = "Serial number KX7-004418-B; registration YT71 KBX. PLC firmware 3.8.2 and the X-HF-Signature of the encoders' policies, a 2nd time"
    assert terms.tokenize(text) == [
        "serial", "number", "kx7-004418-b", "kx7", "004418", "registr", "yt71", "kbx", "plc", "firmwar", "3.8.2",
        "x-hf-signature", "hf", "signatur", "encod", "polici", "2nd", "time",
    ]
    assert terms.tokenize("") == [] and terms.tokenize("a an the of") == []
    assert terms.tokenize("CC-3 cc-3") == ["cc-3", "cc", "cc-3", "cc"]  # repeats kept: they are the counts


def test_the_stemmer_is_porters_published_algorithm() -> None:
    """Stored format: these are the reference algorithm's outputs (nltk's ORIGINAL_ALGORITHM mode agrees on 234,289 words)."""
    from motet.core.retrieval.porter import stem

    assert [stem(w) for w in ("caresses", "ponies", "ties", "caress", "cats", "feed", "agreed", "plastered", "bled",
                              "motoring", "sing", "conflated", "troubled", "sized", "hopping", "tanned", "falling",
                              "hissing", "fizzed", "failing", "filing", "happy", "sky", "relational", "conditional",
                              "rational", "valenci", "hesitanci", "digitizer", "conformabli", "radicalli", "differentli",
                              "vileli", "analogousli", "vietnamization", "predication", "operator", "feudalism",
                              "decisiveness", "hopefulness", "callousness", "formaliti", "sensitiviti", "sensibiliti",
                              "triplicate", "formative", "formalize", "electriciti", "electrical", "hopeful", "goodness",
                              "revival", "allowance", "inference", "airliner", "gyroscopic", "adjustable", "defensible",
                              "irritant", "replacement", "adjustment", "dependent", "adoption", "homologou", "communism",
                              "activate", "angulariti", "homologous", "effective", "bowdlerize", "probate", "rate",
                              "cease", "controll", "roll")] == [
        "caress", "poni", "ti", "caress", "cat", "feed", "agre", "plaster", "bled", "motor", "sing", "conflat",
        "troubl", "size", "hop", "tan", "fall", "hiss", "fizz", "fail", "file", "happi", "sky", "relat", "condit",
        "ration", "valenc", "hesit", "digit", "conform", "radic", "differ", "vile", "analog", "vietnam", "predic",
        "oper", "feudal", "decis", "hope", "callous", "formal", "sensit", "sensibl", "triplic", "form", "formal",
        "electr", "electr", "hope", "good", "reviv", "allow", "infer", "airlin", "gyroscop", "adjust", "defens",
        "irrit", "replac", "adjust", "depend", "adopt", "homolog", "commun", "activ", "angular", "homolog", "effect",
        "bowdler", "probat", "rate", "ceas", "control", "roll"]


def test_a_handle_is_pinned_and_differs_by_project_and_surface() -> None:
    key = terms.index_key(TENANT_KEY, project_id="default", surface="chunk")
    assert terms.handle(key, "kx7-004418-b") == "dNp1Iy4_1c71fkmXAMi4HE"
    assert len(terms.handle(key, "x")) == terms.HANDLE_CHARS == 22
    other_project = terms.index_key(TENANT_KEY, project_id="staging", surface="chunk")
    other_surface = terms.index_key(TENANT_KEY, project_id="default", surface="exchange")
    other_tenant = terms.index_key(bytes(32), project_id="default", surface="chunk")
    handles = {terms.handle(k, "kx7-004418-b") for k in (key, other_project, other_surface, other_tenant)}
    assert len(handles) == 4
    assert terms.INDEX_KEY_SALT == b"motet.term_index.v1"
    with pytest.raises(ValueError):
        terms.index_key(TENANT_KEY, project_id="", surface="chunk")


def test_term_counts_are_handles_to_counts() -> None:
    key = terms.index_key(TENANT_KEY, project_id="default", surface="chunk")
    counts = terms.term_counts(key, "form CC-3, the CC-3 form")
    assert counts == {terms.handle(key, "form"): 2, terms.handle(key, "cc-3"): 2, terms.handle(key, "cc"): 2}


def test_bm25_ranks_the_rarer_term_and_the_shorter_document_higher() -> None:
    postings = {"rare": {"d1": 1}, "common": {"d1": 1, "d2": 1, "d3": 1, "d4": 1}}
    lengths = {"d1": 100, "d2": 50, "d3": 100, "d4": 100}
    ranked = terms.bm25(["rare", "common"], postings, lengths, doc_count=5)
    assert [doc for doc, _ in ranked] == ["d1", "d2", "d3", "d4"]  # d1 has the rare term; d2 is shorter than d3, d4
    assert ranked[0][1] == pytest.approx(1.5815, abs=1e-3)  # pinned: k1 1.2, b 0.75
    assert (terms.BM25_K1, terms.BM25_B) == (1.2, 0.75)
    assert terms.bm25([], postings, lengths, doc_count=5) == [] and terms.bm25(["rare"], postings, lengths, doc_count=0) == []


def test_a_term_in_most_of_a_large_surfaces_documents_is_not_scored() -> None:
    everywhere = {f"d{i}": 1 for i in range(40)}
    postings = {"everywhere": everywhere, "rare": {"d1": 1}, "half": {f"d{i}": 1 for i in range(20)}}
    assert terms.informative(["everywhere", "rare", "half", "absent"], postings, doc_count=40) == ["rare"]
    # A small surface keeps every term that has a posting; a query of only common terms keeps its rarest.
    assert terms.informative(["everywhere", "rare", "absent"], postings, doc_count=10) == ["everywhere", "rare"]
    assert terms.informative(["everywhere", "half"], postings, doc_count=40) == ["half"]
    assert terms.informative(["absent"], postings, doc_count=40) == []
