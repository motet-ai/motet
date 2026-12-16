## Directory: examples

**SDK example bundles** shipped beside the source tree (not installed as a separate distribution).

### Layout

| Path | Contents |
|------|----------|
| **`bundles/`** | Example Motet bundles (`manifest.yaml`, commands, tools, workflows, agents). See **`bundles/README.md`** for an index. |
| **`ci/`** | **`bundle-pipeline.yml`**: a GitHub Actions pipeline for one bundle: `bundle check` and `bundle test`, publish with a service account token, install to staging, a manual gate, install to production. |

### Notes

Regression and intentionally broken fixtures live under **`tests/bundles/`** in the main Motet repo, not here.

### Related

- Bundle index: **`examples/bundles/README.md`**
- SDK usage: **`motet-sdk/README.md`**
