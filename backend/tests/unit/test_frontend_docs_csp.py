"""Keep nginx's script allowlist in sync with FastAPI's generated docs."""

import base64
import hashlib
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.mark.parametrize("route", ["/docs", "/docs/oauth2-redirect"])
def test_docs_scripts_match_enforced_csp(route):
    from main import app

    config = next(
        parent / "frontend/nginx.conf"
        for parent in Path(__file__).resolve().parents
        if (parent / "frontend/nginx.conf").is_file()
    ).read_text()
    policy = next(line for line in config.splitlines() if line.strip().startswith(f'{route} "'))
    allowed_scripts = policy.split("script-src ", 1)[1].split(";", 1)[0].split()

    response = TestClient(app).get(route)
    assert response.status_code == 200
    scripts = re.findall(r'<script(?: src="([^"]+)")?>(.*?)</script>', response.text, re.DOTALL)
    assert scripts
    expected = set()
    for url, body in scripts:
        if url:
            expected.add(url)
        else:
            digest = hashlib.sha256(body.encode()).digest()
            expected.add(f"'sha256-{base64.b64encode(digest).decode()}'")
    assert set(allowed_scripts) == expected
