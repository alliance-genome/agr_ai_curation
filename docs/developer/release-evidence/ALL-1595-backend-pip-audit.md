# ALL-1595 backend dependency audit

On 2026-12-01, pip-audit 2.10.1 reported 51 distinct advisories across 12 packages in the starting lock (`6f7574d`). The refreshed lock and rebuilt production backend each report seven distinct advisories across four packages. The scanner repeats four rows in the image output below.

## Changed pins

| Package | Previous | Refreshed | Reason |
| --- | --- | --- | --- |
| aiohttp | 3.14.1 | 3.14.5 | Security fixes for the PDFX HTTP client. |
| Authlib | 1.7.2 | 1.9.10 | Security fixes in the Weaviate client's dependency. |
| pyasn1 | 0.6.3 | 0.6.5 | Security fixes. |
| cryptography | 48.0.0 | 48.0.1 | Latest 48.x patch. Three advisories require a later major release. |
| anyio | 4.13.0 | 4.16.0 | Security fixes. |
| joserfc | 1.7.1 | 1.8.0 | Security fixes. |
| multidict | 6.7.1 | 6.9.1 | Security fix on the 6.x line. |
| pydantic-settings | 2.14.1 | 2.16.3 | Security fix. |
| black | 26.5.1 | 26.10.1 | Security fix in the development tool installed in the image. |
| sentry-sdk | 2.63.0 | 2.75.0 | Routine 2.x update. |
| pydantic | 2.13.4 | 2.14.3 | Routine 2.x update. |
| SQLAlchemy | 2.0.50 | 2.0.58 | Routine update on the required 2.0 line. |
| alembic | 1.18.4 | 1.20.1 | Routine migration tooling update. |
| psycopg2-binary | 2.9.12 | 2.9.13 | Routine database driver update. |
| redis | 8.0.0 | 8.1.0 | Routine client update. |
| agr-abc-document-parsers | 1.5.1 | 1.8.0 | Routine parser update. |
| tiktoken | 0.13.0 | 0.14.0 | Routine tokenizer update. |
| yarl | 1.24.2 | 1.25.1 | Minimum required by aiohttp. |
| pydantic_core | 2.46.4 | 2.50.4 | Exact version required by pydantic. |
| typing-inspection | 0.4.2 | 0.4.4 | Minimum required by pydantic. |
| typing_extensions | 4.15.0 | 4.16.0 | Minimum required by pydantic and anyio. |

The prior OpenAI Agents and API client upgrade supplied fixed versions of Starlette, MCP and certifi. The current FastAPI pin supports the installed Starlette. All 189 lock pins match the installed production versions. The image also contains pip, setuptools, wheel and two repository-built distributions.

## Remaining advisories

| Package | Advisory | Reason |
| --- | --- | --- |
| cryptography | CVE-2026-69247 | Fixed in 50.0.0. The ticket excludes major upgrades. |
| cryptography | CVE-2026-69248, CVE-2026-69249 | Fixed in 49.0.0. The ticket excludes major upgrades. |
| opentelemetry-api | CVE-2026-114603, CVE-2026-126360 | Fixed in 1.45.1 and 1.45.2 respectively. The Langfuse SDK ticket owns these pins. |
| python-jose | CVE-2026-85394 | PyPI lists no fix. The API client requires agr-cognito-py, which depends on python-jose. |
| ecdsa | CVE-2024-23342 | PyPI lists no fix. python-jose depends on ecdsa. |

## Production image audit output

The image was built with `backend/Dockerfile.prod`. Its backend environment passed `pip check`. A separate pip-audit installation inspected the image with `PIPAPI_PYTHON_LOCATION=/opt/venv/bin/python pip-audit --path /opt/venv/lib/python3.11/site-packages --aliases --desc=off`. It exited with code 1 for known vulnerabilities. The two skipped packages are built from this repository and have no PyPI records. The separate exact-lock audit covered all 189 pins without skips.

```text
Found 11 known vulnerabilities in 4 packages
Name              Version ID              Fix Versions Aliases
----------------- ------- --------------- ------------ -----------------------------------
cryptography      48.0.1  PYSEC-2026-3554 49.0.0       GHSA-m2h6-j472-rp4c, CVE-2026-69248
cryptography      48.0.1  PYSEC-2026-3552 50.0.0       CVE-2026-69247, GHSA-g6cj-pr64-35w5
cryptography      48.0.1  PYSEC-2026-3553 49.0.0       CVE-2026-69249, GHSA-jwv3-5hgf-82ww
cryptography      48.0.1  PYSEC-2026-3552 50.0.0       CVE-2026-69247, GHSA-g6cj-pr64-35w5
cryptography      48.0.1  PYSEC-2026-3553 49.0.0       CVE-2026-69249, GHSA-jwv3-5hgf-82ww
cryptography      48.0.1  PYSEC-2026-3554 49.0.0       GHSA-m2h6-j472-rp4c, CVE-2026-69248
ecdsa             0.19.2  PYSEC-2026-1325              CVE-2024-23342, GHSA-wj6h-64fc-37mp
ecdsa             0.19.2  PYSEC-2026-1325              CVE-2024-23342, GHSA-wj6h-64fc-37mp
opentelemetry-api 1.42.1  CVE-2026-114603 1.45.1       GHSA-xcq7-p3pf-p88h
opentelemetry-api 1.42.1  CVE-2026-126360 1.45.2       GHSA-mf5v-w3w3-f6cg
python-jose       3.5.0   PYSEC-2026-4298              CVE-2026-85394, GHSA-3qf3-8w2g-rqmx

Name             Skip Reason
---------------- -------------------------------------------------------------------------------
agr-cost-pricing Dependency not found on PyPI and could not be audited: agr-cost-pricing (1.0.0)
auth-runtime     Dependency not found on PyPI and could not be audited: auth-runtime (1.0.0)
```
