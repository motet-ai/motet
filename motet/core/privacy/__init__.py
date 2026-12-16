"""
Motet - Privacy Package

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-10-24

Description:
    Who may read a person's content. ``access.py`` is the one check every
    read goes through (owner, project share, a grant, or an admin's reason
    under the organization's ``admin_data_access``) and the access row every
    read but the owner's writes first; ``grants.py`` is the grant record
    (``catalog.access_grants``) the check weighs.

Dependencies:
    - motet.core.privacy.access: the check and the access row
    - motet.core.privacy.grants: the grants

Usage:
    from motet.core.privacy.access import Item, ItemKind, Reader, content_access, record_access
    from motet.core.privacy.grants import get_grant_record

Notes:
    - The API loads the setting and the reader's grants and maps a refusal
      to an answer (``motet.interfaces.api.shared.content_access``).
"""
