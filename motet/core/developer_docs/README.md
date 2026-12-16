## Package: developer_docs

Product-owned developer onboarding corpus. Same filesystem root as
`GET /api/v1/developer-docs` (`docs/developer_onboarding/`, override
`MOTET_DEVELOPER_DOCS_DIR`).

### Purpose

- Give the HTTP docs API and `core.docs_read` one path-resolution and id-safety
  implementation.
- Give agents the same corpus through `core.docs_read`: the catalog by
  section, search, and windowed reads, without indexing docs as tenant
  artifacts. Reading hints (`hints.py`) say where to start on the pages
  that need it.
- Search it two ways (`search.py`):
  - **By meaning**, for an agent (`core.docs_read` with `query`, and
    `core.help`): the question is embedded and compared with one vector per
    section of the documentation, so "how do I invite a teammate" finds the
    page on adding people. A term written as code (`monthly_limit`,
    `core.spawn_agents`) lifts the pages that hold it as written.
  - **By words**, for `GET /api/v1/developer-docs/search` (Manage's
    Documentation search box, `motet docs search`) and whenever the meaning
    half is not available: pages ranked by the words they share with the
    question, stems compared, rare words and title and heading words
    counting for more. A page is a hit when it holds at least half of the
    question's words; a question's small words are not counted.
- A hit names the section to read (`heading`) and carries a plain-text
  snippet of it.
- `core.help` uses the same search to name the pages that answer a how-to
  question, with `core.docs_read` to read them.
- Serve the screenshots the pages embed (`../images/<name>.png`, the folder
  beside the pages): `read_doc_image` /
  `GET /api/v1/developer-docs/images/{name}`. Manage's Documentation page
  loads them from there.

### What this is not

- Not artifact RAG. Do not merge this corpus into the artifact store.
- Not tenant data. The documentation is the same for every organization:
  the platform builds one index and every tenant holds a copy.

### The meaning index

- The platform worker's `imf.docs.index` job (every minute) calls
  `vector_index.build_pass`: it embeds the sections the platform holds no
  vector for, 32 a pass, and when every section has one it stores the index
  (`motet:docs_index:data`, `motet:docs_index:current`) and copies it into
  each tenant (`{tenant}:docs_index`, through `tenancy/platform_copies.py`).
  The version is a digest of the pages, the embedding model and its
  dimension, so a release with changed pages builds a new index and embeds
  only the changed sections. Until it is published a seat ranks with the
  last release's index: a page that is gone is skipped, a renamed section
  is read from the page's start, and a new page is found only by its words.
- A seat reads its tenant's copy on its first docs search and ranks in
  memory (`tenant_index`, `DocsIndex.nearest`); it reads the copy's version
  again at most once a minute.
- What it costs: a first build embeds every section (1,189 on 2026-12-10,
  about 26 minutes of one embedding worker on a laptop's CPU, spread over 38
  passes); the index is 1.8 MB in the platform's Valkey and in each
  tenant's, and about 3.7 MB in each worker process that has searched the
  docs; each agent search embeds the question once (`core.help` reuses the
  vector its tool search made).
- The search ranks by words, and its result says so (`ranked_by`), until the
  first index is published, when the embedding service does not answer, and
  when no section is near the question. In that last case a page is a hit
  only when it holds every word of the question, so a question the
  documentation does not cover finds nothing.
- Not built: search by meaning for `GET /api/v1/developer-docs/search`. The
  route is public and the API process holds no index, so Manage's search box
  and `motet docs search` rank by words.

### Measuring a change

`tests/unit/core/developer_docs/docs_questions.json` holds 70 questions
people ask in their own words, by reader, each with the pages that answer
it. Found in the first three results on 2026-12-10: 62 by meaning with
words, 46 by words alone (the unit suite holds the word ranking to a floor,
`test_search_quality.py`).

### Layout

- `hints.py` — reading hints: summary and suggested headings for the workflow authoring pair
- `corpus.py` — docs root, list/read, section windows, char windows, and the pages' screenshots by file name
- `taxonomy.py` — exclusive nav groups for the human HTTP list (Home, Understand, Build agents, Guides for builders, Add agents to your app, Run your organization, Reference, Run it yourself, How it works). Home is the landing page, `home`. A page's id is its filename stem.
- `sections.py` — the pages cut at their second- and third-level headings into plain-text sections, with a digest of the corpus
- `lexical.py` — the word ranking: stems, BM25 over the body, title and heading weights, terms written as code
- `vector_index.py` — the meaning index: its wire format, the platform's build pass, the copy a seat reads
- `search.py` — the search: by meaning with the word ranking's lift, or by words; `search_on_worker` for the agent's tools
- `seat_check.py` — the check that a worker seat lists every page this build ships (`python -m motet.core.developer_docs.seat_check`)
- Built-in tool: `motet/core/tools/builtin/docs_read.py` (`core.docs_read`)
- HTTP: `motet/interfaces/api/v1/developer_docs.py` (the full corpus, grouped by taxonomy, plus product version; `/search` and `/images/{name}` are registered before `/{doc_id}`)

### Usage

```python
from motet.core.developer_docs import read_agent_facing, list_all_docs, group_docs, search_docs, search_on_worker

catalog = read_agent_facing()                       # every page, by section
page = read_agent_facing(doc_id="memory-management", section="Memory layers")
humans = group_docs(list_all_docs())
hits = search_docs("worker targeting")              # by words
found = search_on_worker("how do I invite a teammate", limit=5)   # on a worker: by meaning
print(found.ranked_by, [(hit.id, hit.heading) for hit in found.hits])
```

Workers need the markdown beside Motet's source, at `/app/docs/developer_onboarding`
(or a bind mount). The worker, platform, media, slim worker and seat runtime
images carry it, as the API image does, and on a Firecracker host it is part
of the code tree every seat's `/app` is made from. A seat without it answers
"Developer docs not available" and its searches find nothing.

`python -m motet.core.developer_docs.seat_check` asks a real seat. Run in the
platform container, it lists the pages there, runs `core.docs_read` with no
arguments on a worker seat of the operator organization (starting one when
none runs), and passes when the seat lists every one of them. It prints one
JSON line after `DOCS_SEAT_CHECK` (`ok`, `pages_here`, `pages_on_seat`, the
first missing pages, `problem` in words) and exits 0, 1 (pages missing) or 2
(the check could not run). The API image also needs `docs/images` beside it to serve the
screenshots; without the folder the image route answers 404 and the pages
still read.
