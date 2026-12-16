"""
Motet - Tool search evaluation: the skills the questions are asked against

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-26

Description:
    The skills ``core.tools_search`` ranks in its skill group, published
    the way a bundle publish writes them: each set of ``SKILL.md`` files is
    read into a bundle catalog (``bundle_catalog._extract_bundle_catalog``)
    and turned into ``skill`` descriptors (``catalog_descriptors.skill_descriptors``).

    - **The real skills**: the vendor fixtures
      (``tests/bundles/skills-vendor-demo/skills``: pdf, docx, xlsx, pptx and
      thirteen more) as bundle ``vendor``, and the ``skills-demo`` example
      bundle's skills whose names the vendor set lacks, as ``skills-demo``.
      Their descriptions are the shipped ones.
    - **The distractors** (``FICTION_SKILLS``): skills written for the
      evaluation in the Agent Skills style (what it does, then "use when"),
      as bundle ``eval-skills``. They fill the catalog to the sizes the
      skill catalog run measures, across development, data, business,
      writing, design, media and personal work, with a few near neighbours
      of the real skills (an invoice PDF generator, a CSV profiler, speaker
      notes, release notes) because an installed catalog has those.

    ``queries.yaml`` names skills by their ``name``; the unit test holds
    every expectation to a skill that exists here.

Dependencies:
    - motet.core.bundles.bundle_catalog: the catalog a publish stores (SKILL.md frontmatter)
    - motet.core.bundles.catalog_descriptors: skill_descriptors (the publish's descriptors)
    - motet.core.skills.registry: RegisteredSkill, the record the prompt catalog renders

Usage:
    from tests.evaluation.tools_search.skills import skill_descriptors, skill_records

    descriptors = skill_descriptors()   # [{"kind": "skill", "name": "vendor.pdf", "title": "pdf", ...}, ...]
    records = skill_records()           # the same skills as RegisteredSkill, for the prompt catalog

Notes:
    - The fiction descriptions are written for the evaluation; no product's
      text is copied.
    - Order is stable: real skills first (vendor, then skills-demo), then the
      fiction in the order written. The catalog run draws its subsets from a
      seeded shuffle of this order.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO = Path(__file__).resolve().parents[3]
VENDOR_SKILLS = REPO / "tests" / "bundles" / "skills-vendor-demo" / "skills"
DEMO_SKILLS = REPO / "motet-sdk" / "examples" / "bundles" / "skills-demo" / "skills"
SKILL_SOURCE_ID = "tools-search-eval-skills"

# (name, description)
FICTION_SKILLS: List[Tuple[str, str]] = [
    # development
    ("code-review-checklist", "Review a pull request or diff against a checklist: correctness, error handling, naming, tests and security. Use when the user asks for a code review or wants feedback on a change before merging."),
    ("sql-query-tuner", "Explain and speed up slow SQL queries: read the query plan, suggest indexes and rewrite joins. Use when a database query is slow or the user shares an EXPLAIN output."),
    ("database-migration-writer", "Write safe schema migrations (Alembic, Flyway, Rails) with a rollback, batched backfills and no table locks. Use when the user needs to change a production database schema."),
    ("git-history-surgeon", "Untangle git history: interactive rebase plans, splitting commits, recovering lost work from the reflog. Use when the user's branch history is messy or a commit went missing."),
    ("dockerfile-optimizer", "Shrink and speed up Docker images: multi-stage builds, layer order, cache mounts and slim bases. Use when an image is too large or builds are slow."),
    ("kubernetes-troubleshooter", "Diagnose failing Kubernetes workloads: CrashLoopBackOff, pending pods, OOM kills, failing probes. Use when the user pastes kubectl output or a pod will not start."),
    ("terraform-module-author", "Write and refactor Terraform modules with variables, outputs, remote state and a plan review. Use when the user is defining cloud infrastructure as code."),
    ("ci-pipeline-fixer", "Read a failed CI run (GitHub Actions, GitLab CI, CircleCI), find the failing step and propose a fix. Use when a build or test pipeline is red."),
    ("unit-test-generator", "Write unit tests for existing functions: edge cases, mocks and fixtures in the project's test framework. Use when the user wants tests added for code that has none."),
    ("log-investigator", "Search and summarize application logs to find the first error, its cause and the requests it affected. Use when the user is debugging an incident from log files."),
    ("regex-builder", "Build and explain regular expressions with test strings and the edge cases they miss. Use when the user needs a pattern to match or extract text."),
    ("api-contract-designer", "Design REST or GraphQL APIs: resources, status codes, pagination, versioning and an OpenAPI document. Use when the user is planning a new HTTP API."),
    ("dependency-upgrader", "Plan a dependency upgrade: read changelogs for breaking changes, bump versions and fix the call sites. Use when the user wants to update packages or a framework version."),
    ("security-audit", "Audit code for common vulnerabilities: injection, broken auth, secrets in source and unsafe deserialization. Use when the user asks whether code is secure."),
    ("performance-profiler", "Profile slow Python or Node programs, read flame graphs and point at hot paths. Use when code is slower than expected."),
    ("shell-script-hardener", "Make bash scripts robust: strict mode, quoting, traps and shellcheck fixes. Use when the user writes or reviews a shell script."),
    ("commit-message-writer", "Write clear conventional commit messages from a staged diff. Use when the user asks for a commit message."),
    ("code-documentation", "Write docstrings, inline comments and module READMEs that explain intent. Use when code lacks documentation."),
    ("architecture-diagrammer", "Draw system architecture as Mermaid or PlantUML diagrams from a description or code. Use when the user wants a diagram of services and data flow."),
    ("incident-postmortem", "Write a blameless incident postmortem: timeline, impact, root cause and action items. Use after an outage or production incident."),
    ("feature-flag-planner", "Plan a feature-flag rollout with cohorts, kill switches and clean-up. Use when shipping a risky change gradually."),
    ("mobile-release-checklist", "Prepare an iOS or Android release: version bumps, store screenshots, release notes and review guidelines. Use before submitting a mobile app update."),
    ("accessibility-audit", "Audit a web page for accessibility: contrast, labels, keyboard focus and screen-reader text, against WCAG. Use when the user asks whether a site is accessible."),
    ("browser-extension-builder", "Scaffold a Chrome or Firefox extension: manifest v3, content scripts, background workers and permissions. Use when the user wants to build a browser extension."),
    ("cli-tool-scaffolder", "Scaffold a command-line tool with subcommands, flags, help text and packaging. Use when the user wants to build a CLI."),
    ("data-pipeline-builder", "Build batch ETL pipelines with Airflow or Dagster: extract, transform, load and retries. Use when the user moves data between systems on a schedule."),
    ("graphql-schema-reviewer", "Review a GraphQL schema for naming, nullability, pagination and N+1 risks. Use when the user shares a GraphQL schema."),
    ("openapi-client-generator", "Generate a typed API client from an OpenAPI document and show how to call it. Use when the user wants an SDK for an HTTP API."),
    ("web-scraper-builder", "Write a scraper that fetches pages, follows pagination and parses fields into rows, politely rate limited. Use when the user wants to collect data from websites."),
    ("chrome-devtools-debugger", "Debug front-end issues with the browser's devtools: network waterfalls, console errors, layout shifts. Use when a web page misbehaves in the browser."),
    # data and analysis
    ("csv-profiler", "Profile a CSV file: column types, null counts, distinct values and outliers, as a short report. Use when the user wants to understand an unfamiliar dataset."),
    ("chart-maker", "Make clear charts (bar, line, scatter) from a table with matplotlib or Vega-Lite, with labelled axes. Use when the user wants data visualized as an image."),
    ("statistical-test-advisor", "Pick and run the right statistical test (t-test, chi-square, Mann-Whitney) and explain the result. Use when the user asks whether a difference is significant."),
    ("ab-test-analyzer", "Analyze an A/B experiment: conversion lift, confidence intervals, sample ratio mismatch. Use when the user shares experiment results."),
    ("sales-forecaster", "Forecast revenue or demand from historical data with seasonality and a confidence band. Use when the user needs a projection for the next months."),
    ("jupyter-notebook-cleaner", "Tidy a Jupyter notebook: reorder cells, remove dead code, add markdown explanations. Use before sharing a notebook."),
    ("survey-analyzer", "Summarize survey responses: tallies, cross-tabs and themes in free-text answers. Use when the user has survey results to analyze."),
    ("cohort-retention-analysis", "Build cohort retention tables and curves from signup and activity events. Use when the user asks how many customers stay over time."),
    ("dashboard-designer", "Design a metrics dashboard: which KPIs, which charts, layout and refresh. Use when the user is planning a dashboard for a team."),
    ("geo-data-mapper", "Plot locations and regions on maps from addresses or coordinates, with choropleths. Use when the user wants data on a map."),
    ("data-anonymizer", "Remove or mask personal data in datasets (names, emails, phone numbers) before sharing. Use when a dataset must be de-identified."),
    ("sql-report-builder", "Write SQL reports for business questions against a warehouse schema. Use when the user asks a question their database can answer."),
    # business and operations
    ("invoice-pdf-generator", "Generate branded invoice PDFs from billing line items with tax and totals. Use when the user needs to bill a customer."),
    ("expense-report-helper", "Turn receipts into an expense report with categories, totals and policy flags. Use when the user files expenses after a trip."),
    ("okr-planner", "Draft objectives and key results for a team or quarter, with measurable targets. Use when the user is setting goals."),
    ("meeting-notes-summarizer", "Turn a meeting transcript into notes: decisions, action items with owners and open questions. Use after a meeting."),
    ("job-description-writer", "Write an inclusive job description: role, responsibilities, requirements and benefits. Use when hiring for a position."),
    ("interview-question-bank", "Prepare structured interview questions and a scoring rubric for a role. Use before interviewing candidates."),
    ("employee-onboarding-plan", "Build a 30-60-90 day onboarding plan for a new hire. Use when someone joins the team."),
    ("sales-email-sequencer", "Write a cold outreach email sequence with follow-ups personalised to a prospect. Use for sales prospecting."),
    ("support-macro-writer", "Write customer-support reply templates for common tickets, in the brand's tone. Use when the support team needs canned responses."),
    ("customer-churn-interview", "Plan and summarize interviews with customers who cancelled. Use when investigating why customers leave."),
    ("pricing-strategy", "Compare pricing models (per seat, usage, tiers) and model revenue for each. Use when the user is deciding how to price a product."),
    ("competitor-analysis", "Research competitors' features, pricing and positioning into a comparison table. Use when the user wants to know the competitive landscape."),
    ("business-plan-writer", "Write a business plan: market, model, go-to-market, financials. Use when starting a company or applying for funding."),
    ("contract-clause-explainer", "Explain contract clauses in plain language and flag unusual terms. Use when the user asks what a clause in an agreement means."),
    ("vendor-security-questionnaire", "Answer vendor security questionnaires (SOC 2, ISO 27001) from existing policies. Use when a customer sends a security review."),
    ("procurement-rfp-responder", "Draft responses to an RFP from past answers and product facts. Use when responding to a request for proposal."),
    ("board-update-writer", "Write an investor or board update: metrics, wins, challenges and asks. Use for monthly investor updates."),
    ("project-retrospective", "Run a project retrospective: what went well, what did not, and changes to make. Use at the end of a sprint or project."),
    ("risk-register", "Build a project risk register with likelihood, impact, owners and mitigations. Use when planning a project."),
    ("customer-journey-mapper", "Map a customer journey: stages, touchpoints, pains and opportunities. Use when improving a product experience."),
    ("press-release-writer", "Write a press release with headline, dateline, quotes and boilerplate. Use when announcing news publicly."),
    ("grant-proposal-writer", "Write a grant proposal: need, aims, methods, budget justification. Use when applying for research or nonprofit funding."),
    # writing and language
    ("blog-post-writer", "Write a blog post with a hook, structure and a call to action, in a given voice. Use when the user wants an article for their site."),
    ("seo-optimizer", "Improve a web page for search: keywords, titles, meta descriptions and internal links. Use when the user wants more search traffic."),
    ("translation-reviewer", "Review a translation for accuracy, tone and terminology against the source. Use when checking translated text."),
    ("proofreader", "Proofread text for grammar, spelling, punctuation and clarity, with tracked suggestions. Use when the user wants writing checked."),
    ("tone-rewriter", "Rewrite text in another tone: friendlier, more formal, shorter or simpler. Use when the user wants the same message said differently."),
    ("newsletter-composer", "Compose an email newsletter from links and updates, with sections and subject lines. Use for a weekly or monthly newsletter."),
    ("social-media-planner", "Plan a month of social media posts across channels with copy and hashtags. Use when the user manages social accounts."),
    ("release-notes-writer", "Write user-facing release notes from a list of merged changes, grouped by feature and fix. Use when shipping a new version."),
    ("speech-writer", "Write a speech or toast for an occasion with a clear arc and a memorable close. Use when the user has to speak at an event."),
    ("keynote-speaker-notes", "Write speaker notes and timing for an existing talk, slide by slide. Use when the user rehearses a presentation."),
    ("resume-tailor", "Tailor a resume and cover letter to a specific job posting. Use when the user applies for a job."),
    ("academic-citation-formatter", "Format references in APA, MLA, Chicago or BibTeX and check in-text citations. Use when writing a paper."),
    ("literature-review", "Summarize and compare research papers on a question, with gaps and themes. Use when surveying academic work."),
    ("story-outliner", "Outline fiction: premise, characters, three-act structure and scene list. Use when the user is planning a story or novel."),
    ("poetry-workshop", "Write and critique poems in a requested form (sonnet, haiku, free verse). Use when the user wants poetry."),
    ("legal-plain-language", "Rewrite legal or policy text in plain language a customer can read. Use when simplifying terms of service or policies."),
    ("faq-builder", "Turn support tickets and docs into a FAQ page with grouped questions. Use when a help center needs answers to common questions."),
    ("knowledge-base-article", "Write a help-center article with steps, screenshots placeholders and troubleshooting. Use when documenting how to do something in a product."),
    # design and media
    ("logo-concept-sketcher", "Sketch logo concepts as SVG with a rationale for shape and type. Use when the user wants ideas for a logo."),
    ("icon-set-designer", "Design a consistent set of SVG icons with a shared grid and stroke. Use when a product needs icons."),
    ("color-palette-generator", "Generate accessible color palettes from a seed color with contrast ratios. Use when the user picks colors for a design."),
    ("ux-copy-writer", "Write interface microcopy: buttons, empty states, errors and onboarding hints. Use when designing UI text."),
    ("wireframe-sketcher", "Sketch low-fidelity wireframes of screens as simple SVG layouts. Use when planning a page layout before visual design."),
    ("photo-batch-resizer", "Resize, crop and compress a batch of images for web or social formats. Use when the user has many photos to prepare."),
    ("video-subtitle-maker", "Create SRT subtitles from a video transcript with timing. Use when a video needs captions."),
    ("podcast-show-notes", "Write podcast show notes: summary, timestamps, guest bio and links. Use after recording an episode."),
    ("audio-transcriber", "Transcribe audio recordings to text with speaker labels. Use when the user has a recording to turn into text."),
    ("storyboard-creator", "Create a storyboard for a short video: shots, framing, voice-over lines. Use when planning a video."),
    ("meme-generator", "Make meme images from a template and caption. Use when the user wants a meme."),
    ("infographic-builder", "Design an infographic that tells a story with numbers, icons and a layout. Use when presenting statistics visually."),
    ("email-template-designer", "Design responsive HTML email templates that render in common mail clients. Use when building marketing or transactional emails."),
    ("3d-model-viewer", "Prepare and preview 3D models (glTF, OBJ) in a web viewer with lighting. Use when the user works with 3D assets."),
    # personal and everyday
    ("travel-itinerary-planner", "Plan a trip day by day: routes, bookings to make, opening hours and budget. Use when the user is planning travel."),
    ("recipe-scaler", "Scale recipes up or down and convert units and oven temperatures. Use when cooking for a different number of people."),
    ("meal-planner", "Plan a week of meals with a shopping list for a diet or budget. Use when the user wants help with meal planning."),
    ("workout-coach", "Write a training plan for a fitness goal with progression and rest days. Use when the user wants an exercise program."),
    ("personal-budget-planner", "Build a monthly household budget with categories, savings goals and a debt plan. Use when the user wants to manage personal finances."),
    ("tax-prep-checklist", "Make a checklist of documents and deductions for a personal tax return. Use before filing taxes."),
    ("home-renovation-planner", "Plan a renovation: scope, materials, contractor questions and a budget. Use when the user remodels a room."),
    ("garden-planner", "Plan a garden bed by climate zone: plants, spacing and a planting calendar. Use when the user is gardening."),
    ("event-planner", "Plan an event: venue checklist, timeline, invitations and budget. Use for parties, offsites and conferences."),
    ("language-tutor", "Teach a language with graded exercises, vocabulary drills and corrections. Use when the user is learning a language."),
    ("study-flashcards", "Turn notes into spaced-repetition flashcards (Anki format). Use when the user is studying for an exam."),
    ("math-tutor", "Explain math problems step by step and check the user's working. Use for homework help in algebra, calculus or statistics."),
    ("gift-recommender", "Suggest gifts from a person's interests and a budget. Use when the user needs a present idea."),
    ("wedding-planner", "Plan a wedding: guest list, vendors, timeline and seating. Use when the user is organizing a wedding."),
    ("pet-care-advisor", "Advise on pet care routines, diet and when to see a vet. Use for questions about looking after a pet."),
]


def _bundle_catalog(bundle_id: str, files: Dict[str, bytes]) -> Dict[str, Any]:
    from motet.core.bundles.bundle_catalog import _extract_bundle_catalog

    return _extract_bundle_catalog(bundle_id, files)


def _skill_files(root: Path, skip_names: set) -> Dict[str, bytes]:
    files: Dict[str, bytes] = {}
    for skill_md in sorted(root.glob("*/SKILL.md")):
        if skill_md.parent.name not in skip_names:
            files[f"skills/{skill_md.parent.name}/SKILL.md"] = skill_md.read_bytes()
    return files


def _fiction_files() -> Dict[str, bytes]:
    return {
        f"skills/{name}/SKILL.md": f"---\nname: {name}\ndescription: {description}\n---\n\n# {name}\n".encode("utf-8")
        for name, description in FICTION_SKILLS
    }


def skill_descriptors() -> List[Dict[str, Any]]:
    """Every skill as the publish's ``skill`` descriptor: vendor, then skills-demo's others, then the fiction."""
    from motet.core.bundles.catalog_descriptors import skill_descriptors as publish_skill_descriptors

    vendor = publish_skill_descriptors(_bundle_catalog("vendor", _skill_files(VENDOR_SKILLS, set())))
    taken = {d["title"] for d in vendor}
    demo = publish_skill_descriptors(_bundle_catalog("skills-demo", _skill_files(DEMO_SKILLS, taken)))
    fiction = publish_skill_descriptors(_bundle_catalog("eval-skills", _fiction_files()))
    # A bundle catalog lists its skills by id; keep each set in the order written.
    order = {name: pos for pos, (name, _) in enumerate(FICTION_SKILLS)}
    fiction.sort(key=lambda d: order[d["title"]])
    return vendor + demo + fiction


def skill_records() -> List[Any]:
    """The same skills as ``RegisteredSkill`` records, as a worker's registry holds them (for the prompt catalog)."""
    from motet.core.skills.registry import RegisteredSkill

    return [
        RegisteredSkill(skill_id=d["name"], bundle_id=d["name"].rsplit(".", 1)[0], name=d["title"],
                        description=d["description"], skill_md_path=Path(f"/eval/{d['title']}/SKILL.md"))
        for d in skill_descriptors()
    ]


__all__ = ["FICTION_SKILLS", "SKILL_SOURCE_ID", "skill_descriptors", "skill_records"]
