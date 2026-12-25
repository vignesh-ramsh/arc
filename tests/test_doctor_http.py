"""`arc doctor` points at plugin code that calls other servers without arc.http's checks."""

from arc.doctor import own_http_calls


def test_which_imports_are_pointed_at(tmp_path):
    plugin = tmp_path / "shop"
    for name, text in {
        "shop/a.py": "import httpx\n",
        "shop/b.py": "import os\n\ndef f():\n    from requests import get\n",
        "shop/c.py": "from urllib import request\nfrom urllib.parse import quote\nimport urllib\n",
        "shop/d.py": "import urllib3  # arc: fixed address\n",
        "shop/e.py": "import http\nimport httpx_like\nfrom .requests import x\nfrom arc import http\n",
        "shop/f.py": "import http.client as c, json\n",
        "shop/broken.py": "import httpx\ndef (\n",
        "tests/test_a.py": "import httpx\n",
        "shop/ui/node_modules/x/gyp.py": "import requests\n",
    }.items():
        file = plugin / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text)
    assert own_http_calls(plugin) == [
        ("shop/shop/a.py", 1, "httpx"),
        ("shop/shop/b.py", 4, "requests"),
        ("shop/shop/c.py", 1, "urllib.request"),
        ("shop/shop/f.py", 1, "http.client"),
    ]
    assert own_http_calls(tmp_path / "not-there") == []
