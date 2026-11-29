# Third-party notices

AgentCluster is licensed under the Apache License 2.0 ([LICENSE](LICENSE)).

The source release contains no third-party code. The packages below are dependencies that installation downloads from PyPI; they are named with exact versions and hashes in `uv.lock` and are not redistributed here. Each is licensed by its own authors under the license shown. Licenses were read from the pinned Linux x86_64 wheel of each version.

| Package | Version | License | Used by |
|---|---|---|---|
| annotated-types | 0.8.0 | MIT | runtime |
| anyio | 4.16.0 | MIT | runtime |
| certifi | 2026.11.20 | MPL-2.0 | runtime |
| h11 | 0.16.0 | MIT | runtime |
| httpcore | 1.0.9 | BSD-3-Clause | runtime |
| httpx | 0.29.0 | BSD-3-Clause | runtime |
| idna | 3.20 | BSD-3-Clause | runtime |
| psutil | 7.2.2 | BSD-3-Clause | runtime |
| pydantic | 2.14.4 | MIT | runtime |
| pydantic-core | 2.50.5 | MIT | runtime |
| typing-extensions | 4.16.0 | PSF-2.0 | runtime |
| typing-inspection | 0.4.5 | MIT | runtime |
| annotated-doc | 0.0.7 | MIT | controller extra |
| click | 8.5.1 | BSD-3-Clause | controller extra |
| fastapi | 0.165.0 | MIT | controller extra |
| opentelemetry-api | 1.45.2 | Apache-2.0 | controller extra |
| psycopg | 3.3.9 | LGPL-3.0-only | controller extra |
| psycopg-binary | 3.3.9 | LGPL-3.0-only | controller extra (implementation_name != 'pypy') |
| starlette | 1.10.0 | BSD-3-Clause | controller extra |
| tzdata | 2026.6 | Apache-2.0 | controller extra (sys_platform == 'win32') |
| uvicorn | 0.55.0 | BSD-3-Clause | controller extra |
| ast-serialize | 0.13.1 | MIT | development only |
| colorama | 0.4.6 | BSD-3-Clause | development only (sys_platform == 'win32') |
| iniconfig | 2.3.1 | MIT | development only |
| librt | 0.17.0 | MIT | development only (platform_python_implementation != 'PyPy') |
| mypy | 2.4.1 | MIT | development only |
| mypy-extensions | 1.2.0 | MIT | development only |
| packaging | 26.4 | Apache-2.0 OR BSD-2-Clause | development only |
| pathspec | 1.1.1 | MPL-2.0 | development only |
| pluggy | 1.7.0 | MIT | development only |
| pygments | 2.21.0 | BSD-2-Clause | development only |
| pytest | 9.2.0 | MIT | development only |
| ruff | 0.17.6 | MIT | development only |
| types-psutil | 7.2.2.20261122 | Apache-2.0 | development only |

"Runtime" packages are installed with AgentCluster. "Controller extra" packages are installed with `agentcluster[controller]`. "Development only" packages are used to test and check the project and are never installed by users.

`psycopg-binary` bundles native libraries in its wheel, including libpq (PostgreSQL License), OpenSSL 3 (Apache-2.0), MIT Kerberos, OpenLDAP and Cyrus SASL. Anyone redistributing an environment that contains it must include the notices of those libraries.

Container images, operating system packages, external command-line tools and model weights used in deployment are not part of this release and are not covered by this list.
