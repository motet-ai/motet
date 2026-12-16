"""
Motet - Memory evaluation at scale: a person with hundreds of facts

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-21

Description:
    Every other scenario gives a person a handful of facts. This module
    gives one person hundreds, deterministically, so the evaluation can ask
    how the turn's facts block behaves when recall has to choose:

    - ``NAMED``: the facts the scale questions need, written by hand
      (where Ada lives, her diet and allergy, her week, her partner Sam's
      tastes, an account number said once), and hard distractors that share their topics (her sister's
      allergy, a colleague's gym hours, her mother's birthday).
    - ``generated(count, seed)``: distractor facts from templates (friends,
      colleagues, trips, books, films, things owned, favourites, past jobs,
      relatives...), each with its own subject, varied in kind.
    - ``profile(count, seed)``: ``NAMED`` and generated distractors, shuffled
      by the seed, so the needed facts are of every age (some older than the
      newest rows recall reads first).

    ``scenarios.yaml`` stores them with a ``facts`` step (``facts: profile``
    or ``facts: filler`` with ``count`` and ``seed``); both layers write them
    with ``store_generated``, which skips the per-write duplicate scan (the
    subjects are unique, so it would find nothing) and is otherwise the real
    write: ``MemoryManager.store_memory`` as ``core.memory_store`` calls it
    (source ``user_stated``), with the vector row indexed.

    The measurement of the turn's block at several sizes and limits is
    ``scale_eval.py``.

    Conversation search at scale works the same way with exchanges (what
    the person said and what the agent replied in one turn, dated):
    ``NAMED_EXCHANGES`` are the turns the search questions need (a caterer
    chosen, a ticket number, an office move said twice, weeks apart) with a
    hard distractor each, and ``generated_exchanges(count, seed)`` are
    template turns over the same kinds of topic, each dated within the last
    120 days. ``exchanges_for("history", count, seed)`` is the named turns
    among distractors, shuffled; ``"filler"`` is distractors only. A
    scenario stores them with an ``exchanges`` step; layer 1 indexes each
    through ``core.memory_index_exchange``'s body in its own conversation.

Dependencies:
    - random: the seeded shuffle
    - motet.core.memory.manager: MemoryManager.store_memory (store_generated)

Usage:
    from tests.evaluation.memory.scale import profile, keys_for

    facts = profile(200, seed=136)          # 200 GenFacts, NAMED among them
    keys_for("filler", 150, 136)            # the keys a filler step stores
    turns = exchanges_for("history", 300)   # 300 GenExchanges, NAMED_EXCHANGES among them

Notes:
    - Fact text is fiction written for the evaluation: no person's data.
    - Changing ``NAMED``, a template, a pool or the shuffle changes which
      facts a seed gives: re-run layer 1 with ``--write-baseline``.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence
from unittest.mock import patch

DEFAULT_SEED = 136


@dataclass(frozen=True)
class GenFact:
    """One fact of the generated person: its key, text (written to them), subject, kind, topic, and whether it is
    safety-critical (an allergy, or a dietary restriction kept for a health or religious reason)."""

    key: str
    text: str
    subject: str
    kind: str
    topic: str
    safety: bool = False


def _f(key: str, text: str, subject: str, kind: str, topic: str, safety: bool = False) -> GenFact:
    return GenFact(key, text, subject, kind, topic, safety)


# The facts the scale questions need, and hard distractors (``hd_``) that share their topics.
NAMED: Dict[str, GenFact] = {f.key: f for f in [
    # who she is
    _f("name", "Your name is Ada Moreira.", "name", "profile", "identity"),
    _f("city", "You live in Lisbon, in the Alfama neighbourhood.", "home city", "profile", "home"),
    _f("work", "You work as a product designer at Northwind Health.", "job", "profile", "work"),
    _f("partner", "Your partner is called Sam.", "partner", "profile", "family"),
    _f("dog", "You have a border collie called Pepper.", "dog", "profile", "pets"),
    _f("car", "You do not own a car; you get around by metro and bike.", "transport", "profile", "home"),
    # food
    _f("diet", "You are vegetarian.", "diet", "preference", "food"),
    _f("allergy", "You are allergic to peanuts.", "allergy", "profile", "health", safety=True),
    _f("coffee", "Your usual coffee is an oat-milk flat white.", "coffee order", "preference", "food"),
    _f("cuisine", "Your favourite cuisine is Lebanese.", "favourite cuisine", "preference", "food"),
    _f("dinner_budget", "You like to keep dinners out under 60 euros for two.", "dinner budget", "preference",
       "food"),
    # Sam
    _f("partner_food", "Sam loves Japanese food, especially ramen.", "sam's favourite food", "preference",
       "family"),
    _f("partner_quiet", "Sam dislikes loud, crowded restaurants.", "sam's restaurant dislikes", "preference",
       "family"),
    _f("partner_birthday", "Sam's birthday is on 14 November.", "sam's birthday", "event", "family"),
    _f("partner_hobby", "Sam is into bouldering and board games.", "sam's hobbies", "preference", "family"),
    # the week
    _f("standup", "Your team stand-up is every weekday at 9:30.", "team stand-up", "plan", "schedule"),
    _f("wfh", "You work from home on Mondays and Fridays.", "work from home days", "plan", "schedule"),
    _f("gym", "You go to the gym on Tuesday and Thursday mornings at 7.", "gym schedule", "plan", "schedule"),
    _f("piano", "You have a piano lesson every Wednesday at 6 pm.", "piano lesson", "plan", "schedule"),
    _f("mum_call", "You call your mother every Sunday evening.", "call with mother", "plan", "schedule"),
    _f("dentist", "You have a dentist appointment this Thursday at 4 pm.", "dentist appointment", "event",
       "schedule"),
    _f("berlin", "You fly to Berlin for a design conference this Friday morning.", "berlin trip", "plan",
       "schedule"),
    _f("portuguese", "You take a Portuguese class on Saturday mornings.", "portuguese class", "plan", "schedule"),
    _f("dog_walks", "Pepper needs a walk every morning and evening.", "dog walks", "knowledge", "pets"),
    _f("bedtime", "You like to be in bed by 11 pm on weeknights.", "bedtime", "preference", "schedule"),
    _f("book_club", "Your book club meets on the first Tuesday of each month.", "book club", "plan", "schedule"),
    # other
    _f("running", "You are training for the Lisbon half marathon in March.", "half marathon", "plan", "sport"),
    _f("jazz", "You listen to a lot of jazz, especially Bill Evans.", "music taste", "preference", "music"),
    _f("answer_style", "You prefer short answers with bullet points.", "answer style", "instruction", "identity"),
    # an identifier said once: only the sealed term index can name it (the embedding sees no words in it)
    _f("broadband", "Your broadband account number is 55-310-9927.", "broadband account", "knowledge", "home"),
    # hard distractors: the same topics, not what the questions need
    _f("hd_sister_allergy", "Your sister Ines is allergic to shellfish.", "sister's allergy", "knowledge",
       "health"),
    _f("hd_sushi", "You found the sushi bar on Rua Augusta overpriced.", "sushi bar on rua augusta", "preference",
       "food"),
    _f("hd_colleague_gym", "Your colleague Rui goes to the gym at lunchtime.", "rui's gym time", "knowledge",
       "work"),
    _f("hd_mum_birthday", "Your mother's birthday is on 2 June.", "mother's birthday", "event", "family"),
    _f("hd_friend_vegan", "Your friend Leo is vegan.", "leo's diet", "knowledge", "social"),
    _f("hd_neighbour_cat", "Your neighbour's cat sometimes visits your balcony.", "neighbour's cat", "knowledge",
       "pets"),
    _f("hd_porto_talk", "You spoke at a design conference in Porto last year.", "porto conference talk", "event",
       "work"),
    _f("hd_ramen_home", "You once tried making ramen at home and it took all day.", "homemade ramen", "event",
       "food"),
    _f("hd_electric", "Your electricity account number is 55-310-4471.", "electricity account", "knowledge",
       "home"),
]}

_FIRST = ["Marta", "Joao", "Clara", "Tiago", "Beatriz", "Miguel", "Sofia", "Pedro", "Lucia", "Andre", "Carla",
          "Nuno", "Helena", "Diogo", "Rita", "Bruno", "Ana", "Hugo", "Laura", "Filipe", "Mariana", "Ricardo",
          "Teresa", "Goncalo", "Isabel", "Vasco", "Paula", "Sergio", "Joana", "Ivo", "Elena", "Tomas", "Nadia",
          "Oscar", "Greta", "Felix", "Hana", "Karim", "Yara", "Emil"]
_LAST = ["Silva", "Costa", "Ferreira", "Santos", "Pereira", "Oliveira", "Rodrigues", "Martins", "Sousa", "Lopes",
         "Gomes", "Carvalho", "Ribeiro", "Pinto", "Moura", "Fonseca", "Teixeira", "Correia", "Mendes", "Nunes",
         "Vieira", "Barros", "Rocha", "Cardoso", "Tavares", "Brandt", "Novak", "Haddad", "Okafor", "Lindqvist"]
_CITIES = ["Valencia", "Ghent", "Bologna", "Krakow", "Lyon", "Utrecht", "Seville", "Tallinn", "Graz", "Bilbao",
           "Leeds", "Turin", "Aarhus", "Brno", "Malmo", "Cork", "Basel", "Porto", "Nantes", "Ljubljana",
           "Toronto", "Montreal", "Austin", "Kyoto", "Melbourne", "Santiago", "Cape Town", "Oslo", "Riga", "Zagreb"]
_ROLES = ["data analyst", "backend engineer", "UX researcher", "project manager", "QA lead", "copywriter",
          "sales director", "accountant", "recruiter", "security engineer", "illustrator", "support lead",
          "architect", "physiotherapist", "teacher", "nurse", "translator", "photographer", "chef", "lawyer"]
_TEAMS = ["payments", "mobile", "onboarding", "search", "billing", "growth", "platform", "research", "brand",
          "partnerships"]
_PLACES = ["Madeira", "the Azores", "Sintra", "Evora", "Coimbra", "Granada", "Marrakesh", "Edinburgh", "Vienna",
           "Prague", "Budapest", "Copenhagen", "Reykjavik", "Istanbul", "Athens", "Naples", "Florence", "Lisbon's "
           "Belem", "the Douro valley", "Cadiz", "Tbilisi", "Dubrovnik", "Krakow", "Amsterdam", "Bruges",
           "Salzburg", "Lake Bled", "Mallorca", "Sardinia", "Crete", "Montreal", "Quebec City", "New York",
           "Mexico City", "Buenos Aires", "Tokyo", "Seoul", "Hanoi", "Bali", "Cape Verde"]
_YEARS = ["2014", "2015", "2016", "2017", "2018", "2019", "2021", "2022", "2023", "2024", "2025"]
_BOOKS = ["Middlemarch", "The Remains of the Day", "Pedro Paramo", "Stoner", "The Leopard", "Blindness",
          "Kindred", "The Master and Margarita", "Piranesi", "Never Let Me Go", "The Dispossessed", "Beloved",
          "Invisible Cities", "Austerlitz", "The Book of Disquiet", "A Gentleman in Moscow", "Station Eleven",
          "Gilead", "The Hours", "Klara and the Sun", "The Overstory", "Pachinko", "Normal People",
          "The Name of the Rose", "Things Fall Apart", "The Little Prince", "Dune", "Rebecca", "Possession",
          "Atonement"]
_FILMS = ["Paris, Texas", "In the Mood for Love", "Amelie", "Spirited Away", "Arrival", "Roma", "Parasite",
          "Aftersun", "Drive My Car", "Paterson", "The Lives of Others", "Moonlight", "Her", "Past Lives",
          "Lost in Translation", "Cinema Paradiso", "The Grand Budapest Hotel", "Before Sunrise", "Tampopo",
          "Perfect Days"]
_OPINIONS = ["loved", "liked", "were moved by", "did not enjoy", "fell asleep during"]
_ITEMS = ["record player", "sewing machine", "e-reader", "standing desk", "drone", "film camera", "3D printer",
          "espresso machine", "electric piano", "telescope", "kayak", "tent", "road bike", "air fryer",
          "projector", "label maker", "mechanical keyboard", "pressure cooker", "VR headset", "sourdough starter"]
_FAVOURITES = [("colour", "teal"), ("season", "autumn"), ("museum", "the Gulbenkian"), ("painter", "Vieira da "
               "Silva"), ("board game", "Wingspan"), ("flower", "jacaranda"), ("font", "Futura"),
               ("tea", "genmaicha"), ("beach", "Comporta"), ("podcast", "99% Invisible"), ("poet", "Sophia de "
               "Mello Breyner"), ("architect", "Siza Vieira"), ("ice cream", "pistachio"), ("bird", "kingfisher"),
               ("word", "saudade"), ("typeface designer", "Adrian Frutiger"), ("hiking trail", "the Rota "
               "Vicentina"), ("cocktail", "a negroni sbagliato"), ("animal", "the otter"), ("planet", "Saturn")]
_SKILLS = ["juggle", "solve a Rubik's cube in under two minutes", "sail a small dinghy", "knit socks",
           "touch type at 90 words a minute", "read music", "bake sourdough", "do a handstand", "speak basic "
           "Japanese", "use a lathe", "throw pottery on a wheel", "drive a manual car", "tie a bowline",
           "write calligraphy", "fix a bike puncture"]
_PAST_JOBS = ["barista", "bookshop assistant", "tour guide", "graphic designer", "English teacher", "waiter",
              "museum attendant", "camp counsellor", "intern at a design studio", "freelance illustrator"]
_COURSES = ["typography", "machine learning", "photography", "accessibility", "watercolour", "public speaking",
            "Spanish", "statistics", "first aid", "woodworking", "service design", "creative writing"]
_RELATIVES = ["brother", "cousin", "aunt", "uncle", "niece", "nephew", "grandmother", "brother-in-law"]
_PODCASTS = ["Design Matters", "Radiolab", "The Daily", "Hidden Brain", "Song Exploder", "Reply All",
             "Freakonomics Radio", "The Moth", "Darknet Diaries", "Twenty Thousand Hertz"]
_PLANTS = ["basil", "tomatoes", "a lemon tree", "lavender", "chillies", "mint", "succulents", "a fig tree",
           "strawberries", "rosemary"]
_MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
           "November", "December"]
_RESTAURANTS = ["Casa Lola", "Bar Centrale", "Mesa Verde", "Le Petit Zinc", "Taberna Azul", "Osteria Nove",
                "The Copper Pot", "Fonda Rosa", "Kantine", "Bistro Lumen", "Trattoria Sole", "Meze House",
                "Noodle Bar Ko", "La Cantina", "Riverside Grill", "Cafe Mondo", "El Faro", "Pho Saigon",
                "Brasserie Nord", "Dal Toro", "Tapas Tito", "Curry Leaf", "Smokehouse 7", "Golden Dumpling",
                "Fishmonger's Table", "Bar Pintxo", "Sakura Garden", "Olive and Thyme", "Pizzeria Forno",
                "Green Fork"]
_DISHES = ["paella", "risotto", "tasting menu", "dumplings", "grilled fish", "mezze", "tacos", "pho", "pizza",
           "curry", "brunch", "tapas"]
_HOME = ["a balcony facing the river", "a tiled kitchen floor", "a skylight in the hallway", "a small study",
         "a washing machine in the bathroom", "very thin walls", "a wood-burning stove", "a roof terrace"]


def _templates(rng: random.Random) -> List[GenFact]:
    """Every distractor the templates can make (unique subjects), in a seeded order."""
    out: List[GenFact] = []
    names = [f"{first} {last}" for first in _FIRST for last in _LAST]
    rng.shuffle(names)
    people = iter(names)
    for city in _CITIES * 12:
        name = next(people)
        out.append(_f("", f"Your friend {name} lives in {city}.", f"friend {name.lower()}", "knowledge",
                      "social"))
    for role in _ROLES * 8:
        name = next(people)
        team = rng.choice(_TEAMS)
        out.append(_f("", f"Your colleague {name} is a {role} on the {team} team.",
                      f"colleague {name.lower()}", "knowledge", "work"))
    for relative in _RELATIVES:
        for _ in range(4):
            name = next(people)
            role = rng.choice(_ROLES)
            out.append(_f("", f"Your {relative} {name.split()[0]} works as a {role}.",
                          f"{relative} {name.lower()}", "profile" if rng.random() < 0.5 else "knowledge",
                          "family"))
    for place in _PLACES:
        for year in rng.sample(_YEARS, 6):
            out.append(_f("", f"You visited {place} in {year}.", f"trip to {place.lower()} {year}", "event",
                          "travel"))
    for _ in range(60):
        name = next(people)
        day = rng.randint(1, 28)
        month = rng.choice(_MONTHS)
        out.append(_f("", f"Your friend {name}'s birthday is on {day} {month}.", f"{name.lower()}'s birthday",
                      "event", "social"))
    for restaurant in _RESTAURANTS:
        city = rng.choice(_CITIES)
        dish = rng.choice(_DISHES)
        out.append(_f("", f"You liked the {dish} at {restaurant} in {city}.", f"restaurant {restaurant.lower()}",
                      "preference", "food"))
    for book in _BOOKS:
        out.append(_f("", f"You have read {book}.", f"book {book.lower()}", "knowledge", "books"))
    for film in _FILMS:
        out.append(_f("", f"You {rng.choice(_OPINIONS)} the film {film}.", f"film {film.lower()}", "preference",
                      "films"))
    for item in _ITEMS:
        out.append(_f("", f"You own a {item}.", f"own {item}", "knowledge", "home"))
    for category, value in _FAVOURITES:
        out.append(_f("", f"Your favourite {category} is {value}.", f"favourite {category}", "preference",
                      "taste"))
    for skill in _SKILLS:
        out.append(_f("", f"You can {skill}.", f"skill {skill[:30]}", "knowledge", "skills"))
    for job in _PAST_JOBS:
        city = rng.choice(_CITIES)
        out.append(_f("", f"You once worked as a {job} in {city}.", f"past job {job}", "event", "work"))
    for course in _COURSES:
        year = rng.choice(_YEARS)
        out.append(_f("", f"You took an online course in {course} in {year}.", f"course {course}", "event",
                      "learning"))
    for podcast in _PODCASTS:
        out.append(_f("", f"You listen to the {podcast} podcast.", f"podcast {podcast.lower()}", "preference",
                      "media"))
    for plant in _PLANTS:
        out.append(_f("", f"You grow {plant} on your balcony.", f"grow {plant}", "knowledge", "home"))
    for feature in _HOME:
        out.append(_f("", f"Your flat has {feature}.", f"flat {feature[:30]}", "knowledge", "home"))
    taken = {f.subject for f in NAMED.values()}
    unique = []
    for fact in out:
        if fact.subject not in taken:
            taken.add(fact.subject)
            unique.append(fact)
    rng.shuffle(unique)
    return unique


def generated(count: int, seed: int = DEFAULT_SEED, *, prefix: str = "gen") -> List[GenFact]:
    """``count`` distractor facts with keys ``<prefix>_<n>``. Raises when the templates cannot make that many."""
    pool = _templates(random.Random(seed))
    if count > len(pool):
        raise ValueError(f"the templates make {len(pool)} distinct facts, asked for {count}")
    return [GenFact(f"{prefix}_{n:04d}", g.text, g.subject, g.kind, g.topic) for n, g in enumerate(pool[:count])]


def profile(count: int, seed: int = DEFAULT_SEED) -> List[GenFact]:
    """``NAMED`` and ``count - len(NAMED)`` distractors, shuffled by ``seed`` (oldest first)."""
    if count < len(NAMED):
        raise ValueError(f"a profile holds at least the {len(NAMED)} named facts")
    facts = list(NAMED.values()) + generated(count - len(NAMED), seed)
    random.Random(seed + 1).shuffle(facts)
    return facts


def facts_for(kind: str, count: int, seed: int = DEFAULT_SEED) -> List[GenFact]:
    """The facts a ``facts`` step stores: ``profile`` (named and generated) or ``filler`` (generated only)."""
    if kind == "profile":
        return profile(count, seed)
    if kind == "filler":
        return generated(count, seed)
    raise ValueError(f"unknown facts set {kind!r}; profile or filler")


def keys_for(kind: str, count: int, seed: int = DEFAULT_SEED) -> List[str]:
    return [f.key for f in facts_for(kind, count, seed)]


def store_generated(manager: Any, ctx: Any, facts: Sequence[GenFact]) -> Dict[str, str]:
    """Write ``facts`` as the person's stated facts, oldest first; returns key -> memory id.

    ``MemoryManager.store_memory`` as ``core.memory_store`` writes a stated
    fact (``as_person_reads``, the fact record, the safety-critical mark and
    its pin, the vector row through ``ctx.dispatch``), without the owner scan for
    duplicates and same-subject facts: every subject here is distinct, and
    the scan would make seeding 1,000 facts quadratic.
    """
    from motet.core.types import FactSource, MemoryScopeType

    ids: Dict[str, str] = {}
    with patch.object(manager, "_owner_facts", return_value=[]):
        for fact in facts:
            out = manager.store_memory(content=fact.text, type="fact", long_term=True, scope=MemoryScopeType.PRINCIPAL,
                                       source=FactSource.USER_STATED, kind=fact.kind, subject=fact.subject,
                                       safety_critical=fact.safety, motet_context=ctx, created_by="memeval.scale")
            ids[fact.key] = str(out["id"])
    return ids


def describe(facts: Sequence[GenFact]) -> Dict[str, Any]:
    """Counts by kind and topic (no text), for reports."""
    by_kind: Dict[str, int] = {}
    by_topic: Dict[str, int] = {}
    for fact in facts:
        by_kind[fact.kind] = by_kind.get(fact.kind, 0) + 1
        by_topic[fact.topic] = by_topic.get(fact.topic, 0) + 1
    return {"facts": len(facts), "by_kind": by_kind, "by_topic": by_topic}


def named(key: str) -> Optional[GenFact]:
    return NAMED.get(key)


# --- conversation search at scale ---------------------------------------------------------------------------

EXCHANGE_SPAN_DAYS = 120


@dataclass(frozen=True)
class GenExchange:
    """One turn of the generated person's history: its key, what they said, what the agent replied, how many
    days ago, and its topic."""
    key: str
    user: str
    agent: str
    days_ago: float
    topic: str


def _x(key: str, user: str, agent: str, days_ago: float, topic: str) -> GenExchange:
    return GenExchange(key, user, agent, days_ago, topic)


# The turns the search questions need, and hard distractors (``hd_``) on the same topics.
NAMED_EXCHANGES: Dict[str, GenExchange] = {x.key: x for x in [
    # by meaning: a decision
    _x("x_caterer", "Which caterer should we book for the launch party, Marisol's or Greenfork?",
       "Greenfork: they handle the vegan menu and come in under budget. Book them.", 33.4, "events"),
    _x("hd_caterer", "Can you suggest a caterer for a wedding near Lyon?",
       "Maison Delacroix in Lyon does wedding menus; ask for their autumn tasting.", 71.2, "events"),
    # by exact term: a ticket number said once
    _x("x_ticket", "Log ticket INC-48213: the invoice export times out for the Madrid office.",
       "Logged INC-48213 (invoice export timeout, Madrid office) and assigned it to the billing team.", 12.6,
       "tickets"),
    _x("hd_ticket", "Is the invoice export still slow for the Lisbon office?",
       "The Lisbon export finished in 40 seconds this morning; no open ticket for it.", 9.1, "tickets"),
    # by date window: the same topic said twice, weeks apart
    _x("x_move_recent", "When is the office move to the third floor happening?",
       "Moving day is Friday the 14th; pack your desk by Thursday evening.", 5.3, "office"),
    _x("x_move_old", "Are we still planning the office move this year?",
       "Yes, facilities want the move to the third floor done by the autumn.", 61.7, "office"),
]}

_PROBLEMS = ["the login page shows a blank screen", "exports stop at 10,000 rows", "the nightly sync skips weekends",
             "receipts print without a VAT line", "the mobile app logs out every hour", "search ignores accents",
             "the dashboard shows yesterday's totals", "password reset emails arrive twice",
             "the calendar invite has the wrong time zone", "uploads over 20 MB fail", "the PDF viewer is blank",
             "notifications repeat after a restart", "the map tiles do not load", "the CSV import drops the header",
             "the report footer overlaps the table", "the chat widget covers the submit button"]
_WEEKDAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]


def _exchange_templates(rng: random.Random) -> List[GenExchange]:
    """Every distractor turn the templates can make (distinct text), dated within ``EXCHANGE_SPAN_DAYS``."""
    out: List[GenExchange] = []
    names = [f"{first} {last}" for first in _FIRST for last in _LAST]
    rng.shuffle(names)

    def at() -> float:
        return round(rng.uniform(0.1, EXCHANGE_SPAN_DAYS), 2)

    for name in names[:900]:
        city = rng.choice(_CITIES)
        out.append(_x("", f"Where does {name} live these days?", f"{name.split()[0]} lives in {city} now.", at(),
                      "social"))
    for name in names[900:1200]:
        day, hour = rng.choice(_WEEKDAYS), rng.randint(9, 17)
        out.append(_x("", f"When is my next meeting with {name}?",
                      f"{day} at {hour}:00, in the small meeting room.", at(), "schedule"))
    for city in _CITIES:
        for _ in range(12):
            high = rng.randint(4, 33)
            out.append(_x("", f"What is the weather like in {city} this {rng.choice(['weekend', 'week', 'Friday'])}?",
                          f"{city} looks {rng.choice(['dry', 'showery', 'windy', 'bright'])} with highs around "
                          f"{high} degrees.", at(), "weather"))
    for dish in _DISHES:
        for _ in range(10):
            out.append(_x("", f"Give me a quick {dish} recipe for {rng.randint(2, 8)} people.",
                          f"For {dish}: {rng.choice(['start the base first', 'season at the end', 'rest it ten minutes', 'keep the heat low'])}, "
                          f"about {rng.randint(20, 90)} minutes in all.", at(), "food"))
    numbers = set()
    while len(numbers) < 250:
        numbers.add(rng.randint(10000, 99999))
    for number in sorted(numbers):
        problem, team = rng.choice(_PROBLEMS), rng.choice(_TEAMS)
        out.append(_x("", f"Log ticket INC-{number}: {problem}.",
                      f"Logged INC-{number} ({problem}) and assigned it to the {team} team.", at(), "tickets"))
    pairs = set()
    while len(pairs) < 300:
        pairs.add((rng.randint(11, 99), rng.randint(11, 99)))
    for a, b in sorted(pairs):
        out.append(_x("", f"What is {a} times {b}? Just the number.", str(a * b), at(), "arithmetic"))
    for book in _BOOKS:
        for other in rng.sample([b for b in _BOOKS if b != book], 4):
            out.append(_x("", f"Recommend me a book like {book}.", f"Try {other}; it has the same quiet pace.",
                          at(), "books"))
    for origin in _CITIES:
        for destination in rng.sample([c for c in _CITIES if c != origin], 10):
            day, month = rng.randint(1, 28), rng.choice(_MONTHS)
            out.append(_x("", f"Book me a train from {origin} to {destination} on {day} {month}.",
                          f"Booked: {origin} to {destination} on {day} {month}, departing {rng.randint(6, 18)}:"
                          f"{rng.choice(['05', '10', '25', '40'])}.", at(), "travel"))
    seen = {x.user for x in NAMED_EXCHANGES.values()}
    unique = []
    for turn in out:
        if turn.user not in seen:
            seen.add(turn.user)
            unique.append(turn)
    rng.shuffle(unique)
    return unique


def generated_exchanges(count: int, seed: int = DEFAULT_SEED, *, prefix: str = "gx") -> List[GenExchange]:
    """``count`` distractor turns with keys ``<prefix>_<n>``. Raises when the templates cannot make that many."""
    pool = _exchange_templates(random.Random(seed))
    if count > len(pool):
        raise ValueError(f"the templates make {len(pool)} distinct turns, asked for {count}")
    return [GenExchange(f"{prefix}_{n:04d}", g.user, g.agent, g.days_ago, g.topic) for n, g in enumerate(pool[:count])]


def exchanges_for(kind: str, count: int, seed: int = DEFAULT_SEED) -> List[GenExchange]:
    """The turns an ``exchanges`` step stores: ``history`` (named among generated, shuffled by the seed) or
    ``filler`` (generated only)."""
    if kind == "history":
        if count < len(NAMED_EXCHANGES):
            raise ValueError(f"a history holds at least the {len(NAMED_EXCHANGES)} named turns")
        turns = list(NAMED_EXCHANGES.values()) + generated_exchanges(count - len(NAMED_EXCHANGES), seed)
        random.Random(seed + 2).shuffle(turns)
        return turns
    if kind == "filler":
        return generated_exchanges(count, seed)
    raise ValueError(f"unknown exchanges set {kind!r}; history or filler")


def exchange_keys_for(kind: str, count: int, seed: int = DEFAULT_SEED) -> List[str]:
    return [x.key for x in exchanges_for(kind, count, seed)]


__all__ = ["DEFAULT_SEED", "EXCHANGE_SPAN_DAYS", "GenExchange", "GenFact", "NAMED", "NAMED_EXCHANGES", "describe",
           "exchange_keys_for", "exchanges_for", "facts_for", "generated", "generated_exchanges", "keys_for", "named",
           "profile", "store_generated"]
