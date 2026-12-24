# Manual Test Scripts

Harnesses for checks that need a live service or a third-party API. They sit next to the suite so they are easy
to find, but pytest never collects them: `conftest.py` here sets
`collect_ignore_glob = ["*.py"]`. Run each one with `python`.

## OpenAPI adapter

`benchmark_fastmcp_openapi_load.py` times loading an OpenAPI spec into FastMCP
the way the OpenAPI adapter does, and can compare two specs for the same API:

```bash
python tests/manual/benchmark_fastmcp_openapi_load.py --compare-zoom
```

## Adding a script

Write a harness here only when it needs something CI cannot provide (a live
service). Anything that can run against mocks belongs in
`tests/unit/`. Delete a script when the path it exercises is removed.
