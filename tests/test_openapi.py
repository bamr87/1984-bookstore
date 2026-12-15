"""The committed OpenAPI document (docs/reference/openapi-v1.json) is the one the code generates."""

import subprocess
import sys

from .conftest import ROOT


def test_committed_openapi_document_is_current():
    result = subprocess.run([sys.executable, str(ROOT / "tools" / "gen_openapi.py"), "--check"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_the_api_serves_the_same_document(api):
    import json

    served = api.get("/api/v1/openapi.json", HTTP_ACCEPT="application/vnd.oai.openapi+json")
    committed = json.loads((ROOT / "docs" / "reference" / "openapi-v1.json").read_text(encoding="utf-8"))
    assert served.status_code == 200 and json.loads(served.content)["paths"].keys() == committed["paths"].keys()
