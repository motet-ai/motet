# Commercial Licensing

Motet is licensed by Cantina Consulting, Inc., a Massachusetts corporation. "Motet", where this page
names a party, means Cantina Consulting, Inc.

Motet uses a split license model:

- Everything outside `motet-sdk/`, the two client packages, their sample app and `hosting/`
  (all below) is available under the Functional Source License, Version 1.1,
  or a separate commercial license: the runtime under `motet/`, and the
  images, scripts and configuration that run it.
- The SDK under `motet-sdk/` is available under Apache License 2.0.
- `@motet/client` and `@motet/react`, the packages an app of your own installs
  (`motet/interfaces/frontend/packages/motet-client/` and `motet-react/`), are
  available under Apache License 2.0.
- The hosting software under `hosting/` (the hosting command, the
  deployer and the Firecracker host agent) is proprietary and available only
  under a written commercial agreement. It is not part of the public releases.

Private invite-only evaluation repositories, including `motet-eval`, are also subject to
the default [`EVALUATION_TERMS.md`](EVALUATION_TERMS.md) unless a separate signed
agreement says otherwise.

## When FSL Is Usually Enough

The FSL runtime license is intended to allow evaluation, internal use, modification for
internal use, non-commercial education/research, and building products or workflows on
top of Motet, provided the use is not a competing commercial product or service.

## When To Discuss Commercial Terms

Contact Motet for commercial terms if you need rights or commitments beyond the public
FSL grant, such as:

- Offering Motet or substantially similar functionality as a hosted or managed service.
- Redistributing Motet as part of a commercial product where the FSL competing-use
  restriction is unclear.
- Enterprise procurement terms, warranty, indemnity, support SLAs, or private deployment
  assistance.
- Source review, pilot access, or prospect evaluation terms under a separate agreement.
- Additional architecture materials beyond the curated public ADR set, when shared under
  NDA, pilot, or commercial evaluation terms.

## Contact

For commercial licensing, pilots, and enterprise evaluations, contact `hello@motet.dev`.
A commercial agreement is made with Cantina Consulting, Inc.

This document is a business summary, not legal advice. The controlling terms are the
license files in this repository and any separate signed commercial agreement.
