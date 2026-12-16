"""
Motet - Stored-data migrations

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-11-24

Description:
    Versioned, idempotent migrations of data a stack already stored in
    Valkey, the artifact store and the vault, run once per stack by the
    deploy and recorded in ``catalog.data_migrations``. ``REGISTRY`` is the
    ordered list; ids are append-only and a shipped migration is never
    edited (a fix is a new migration). Each run also rebuilds any tenant
    search index whose schema drifted from the code's.

Dependencies:
    - motet.core.data_migrations.base: DataMigration, MigrationContext
    - motet.core.data_migrations.m0001_project_label: the project label rename
    - motet.core.data_migrations.m0002_fact_record: memory rows become facts
    - motet.core.data_migrations.m0003_fact_second_person: a person's facts are written to them
    - motet.core.data_migrations.m0004_vector_user_tags: memory vector rows hold no tags
    - motet.core.data_migrations.m0005_exchange_index: stored conversations indexed for search
    - motet.core.data_migrations.m0006_pinned_fact_index: pinned facts filed in their owner's pinned index
    - motet.core.data_migrations.m0007_global_surfaces_dropped: the global surface catalog keys deleted
    - motet.core.data_migrations.m0008_discovery_catalog_sources: discovery catalogs hold all their stored sources
    - motet.core.data_migrations.m0009_paused_runs_under_tenant: the paused-run index under its tenant
    - motet.core.data_migrations.m0010_seat_ids_by_role: seats under an id that names no role are retired
    - motet.core.data_migrations.m0011_sealed_chunk_text: artifact chunk text and structured payload sealed in the row
    - motet.core.data_migrations.m0012_sealed_checkpoints: turn and workflow checkpoints sealed in their rows
    - motet.core.data_migrations.m0013_sealed_journal: continuation journal payloads sealed in place
    - motet.core.data_migrations.m0014_working_memory_retired: the working-memory tier's rows and indexes deleted
    - motet.core.data_migrations.m0015_term_index_backfill: every chunk and transcript record given its term postings
    - motet.core.data_migrations.m0016_rechunk_for_embedding_window: artifacts chunked by an earlier text strategy queued for reindex
    - motet.core.data_migrations.m0017_text_model_reembed: vector indexes at the text model's dimension, memory vectors re-embedded
    - motet.core.data_migrations.m0018_fact_term_backfill: sealed term postings for every fact row
    - motet.core.data_migrations.m0019_vector_transform: every stored vector under the project's keyed transform
    - motet.core.data_migrations.m0020_discovery_catalog_model: discovery catalogs at the catalog model's dimension
    - motet.core.data_migrations.m0021_rechunk_builtin_strategies: artifacts chunked by an earlier built-in strategy queued for reindex
    - motet.core.data_migrations.m0022_rechunk_page_numbers: artifacts chunked before the page-number fix queued for reindex
    - motet.core.data_migrations.m0023_sealed_conversation_titles: conversation titles sealed in their registry rows
    - motet.core.data_migrations.m0024_artifact_listing_indexes: artifacts in their person, project and conversation listing sets
    - motet.core.data_migrations.m0025_organization_device_index: live devices in their organization's device index
    - motet.core.data_migrations.m0026_project_shared_files_index: shared files in their project's shared set
    - motet.core.data_migrations.m0027_mcp_manager_sources: MCP managers' own catalog sources tombstoned
    - motet.core.data_migrations.m0028_instruction_index: standing instructions filed in their owner's instruction index
    - motet.core.data_migrations.m0029_mcp_default_installs_retired: default MCP installs pinned and unshared, workflow bundles undeployed
    - motet.core.data_migrations.m0030_tenant_valkey_gateway_on_seat_records: each tenant Valkey seat's record names its host's gateway
    - motet.core.data_migrations.m0031_tenant_valkey_map_slim: tenant Valkey map entries slimmed to the class and the sealed password
    - motet.core.data_migrations.m0032_orphan_tenant_data: platform keys and tenant Valkeys of owners that are not tenants removed
    - motet.core.data_migrations.m0033_conditional_schedules: schedule rows of an unsupported type and their due-set members deleted
    - motet.core.data_migrations.m0034_vault_init_unread_seeds: the vault rows vault-init wrote for default_tenant that no reader opens deleted
    - motet.core.data_migrations.m0035_seat_released_records: hibernated seat records that keep no memory stopped or discarded
    - motet.core.data_migrations.m0036_seat_released_records_after_roll: the same rewrite in the contract phase, after the roll
    - motet.core.data_migrations.m0037_bundle_resources: every stored package version carries its resources (min_size, max_seats)

Usage:
    python -m motet.core.data_migrations status
    python -m motet.core.data_migrations plan
    python -m motet.core.data_migrations apply
    python -m motet.core.data_migrations catch-up --tenant acme

Notes:
    - Runs in the platform service (direct Valkey, the vault master key and
      catalog login, the artifact store's credentials), never in a seat.
    - A migration's knowledge of an older format lives only in its own
      module; the runtime reads only the current format.
    - A tenant whose Valkey slept through a run is caught up later, one
      tenant at a time, by the platform job
      ``imf.tenant_valkeys.migrate_asleep`` (``catch_up``), through the
      same per-migration path as the run. One woken by use first runs its
      pending ``at_wake`` migrations at that wake (``at_wake``); a
      migration declared ``catch_up=BACKGROUND`` (a re-embed, a rewrite of
      every chunk) waits for the pass.
"""

from __future__ import annotations

from typing import List

from motet.core.data_migrations.base import DataMigration, MigrationContext
from motet.core.data_migrations.m0001_project_label import MIGRATION as _M0001
from motet.core.data_migrations.m0002_fact_record import MIGRATION as _M0002
from motet.core.data_migrations.m0003_fact_second_person import MIGRATION as _M0003
from motet.core.data_migrations.m0004_vector_user_tags import MIGRATION as _M0004
from motet.core.data_migrations.m0005_exchange_index import MIGRATION as _M0005
from motet.core.data_migrations.m0006_pinned_fact_index import MIGRATION as _M0006
from motet.core.data_migrations.m0007_global_surfaces_dropped import MIGRATION as _M0007
from motet.core.data_migrations.m0008_discovery_catalog_sources import MIGRATION as _M0008
from motet.core.data_migrations.m0009_paused_runs_under_tenant import MIGRATION as _M0009
from motet.core.data_migrations.m0010_seat_ids_by_role import MIGRATION as _M0010
from motet.core.data_migrations.m0011_sealed_chunk_text import MIGRATION as _M0011
from motet.core.data_migrations.m0012_sealed_checkpoints import MIGRATION as _M0012
from motet.core.data_migrations.m0013_sealed_journal import MIGRATION as _M0013
from motet.core.data_migrations.m0014_working_memory_retired import MIGRATION as _M0014
from motet.core.data_migrations.m0015_term_index_backfill import MIGRATION as _M0015
from motet.core.data_migrations.m0016_rechunk_for_embedding_window import MIGRATION as _M0016
from motet.core.data_migrations.m0017_text_model_reembed import MIGRATION as _M0017
from motet.core.data_migrations.m0018_fact_term_backfill import MIGRATION as _M0018
from motet.core.data_migrations.m0019_vector_transform import MIGRATION as _M0019
from motet.core.data_migrations.m0020_discovery_catalog_model import MIGRATION as _M0020
from motet.core.data_migrations.m0021_rechunk_builtin_strategies import MIGRATION as _M0021
from motet.core.data_migrations.m0022_rechunk_page_numbers import MIGRATION as _M0022
from motet.core.data_migrations.m0023_sealed_conversation_titles import MIGRATION as _M0023
from motet.core.data_migrations.m0024_artifact_listing_indexes import MIGRATION as _M0024
from motet.core.data_migrations.m0025_organization_device_index import MIGRATION as _M0025
from motet.core.data_migrations.m0026_project_shared_files_index import MIGRATION as _M0026
from motet.core.data_migrations.m0027_mcp_manager_sources import MIGRATION as _M0027
from motet.core.data_migrations.m0028_instruction_index import MIGRATION as _M0028
from motet.core.data_migrations.m0029_mcp_default_installs_retired import MIGRATION as _M0029
from motet.core.data_migrations.m0030_tenant_valkey_gateway_on_seat_records import MIGRATION as _M0030
from motet.core.data_migrations.m0031_tenant_valkey_map_slim import MIGRATION as _M0031
from motet.core.data_migrations.m0032_orphan_tenant_data import MIGRATION as _M0032
from motet.core.data_migrations.m0033_conditional_schedules import MIGRATION as _M0033
from motet.core.data_migrations.m0034_vault_init_unread_seeds import MIGRATION as _M0034
from motet.core.data_migrations.m0035_seat_released_records import MIGRATION as _M0035
from motet.core.data_migrations.m0036_seat_released_records_after_roll import MIGRATION as _M0036
from motet.core.data_migrations.m0037_bundle_resources import MIGRATION as _M0037

REGISTRY: List[DataMigration] = [
    _M0001,
    _M0002,
    _M0003,
    _M0004,
    _M0005,
    _M0006,
    _M0007,
    _M0008,
    _M0009,
    _M0010,
    _M0011,
    _M0012,
    _M0013,
    _M0014,
    _M0015,
    _M0016,
    _M0017,
    _M0018,
    _M0019,
    _M0020,
    _M0021,
    _M0022,
    _M0023,
    _M0024,
    _M0025,
    _M0026,
    _M0027,
    _M0028,
    _M0029,
    _M0030,
    _M0031,
    _M0032,
    _M0033,
    _M0034,
    _M0035,
    _M0036,
    _M0037,
]

__all__ = ["REGISTRY", "DataMigration", "MigrationContext"]
