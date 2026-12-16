"""
Motet - Valkey gateway RESP framers: build

Copyright (c) 2024-2026 Motet Contributors
Licensed under the Functional Source License, Version 1.1, or a commercial license. See LICENSE.

Author: Matt Chisholm <matt@motet.dev>
Last Modified: 2026-12-02

Description:
    Declares the one C extension of the ``motet-resp`` package,
    ``motet_resp._parser`` (``src/motet_resp/_parser.c``). Everything else
    about the package is in ``pyproject.toml``.

Dependencies:
    - setuptools: builds the extension with the platform's C compiler

Usage:
    pip wheel --no-deps --no-build-isolation -w /wheels motet-resp

Notes:
    - The images that run the gateway or the seats build the wheel in a
      stage with a compiler and install only the wheel.
"""

from setuptools import Extension, setup

setup(
    ext_modules=[
        Extension(
            "motet_resp._parser",
            sources=["src/motet_resp/_parser.c"],
            extra_compile_args=["-O2", "-Wall", "-Wextra", "-Wno-unused-parameter", "-Wno-missing-field-initializers"],
        )
    ]
)
