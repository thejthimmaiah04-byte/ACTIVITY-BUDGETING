"""Guards for the repo itself: config.json shape, no leaked secrets."""
import json
import os
import re
import shutil
import subprocess

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEXT_EXT = (".py", ".js", ".html", ".json", ".md", ".sh", ".ps1", ".yml", ".yaml", ".txt", ".service", ".timer")


def tracked_text_files():
    try:
        out = subprocess.run(["git", "ls-files"], cwd=ROOT, capture_output=True, text=True, check=True).stdout
        paths = [p for p in out.splitlines() if p.endswith(TEXT_EXT)]
    except Exception:
        paths = []
        for d, _, fs in os.walk(ROOT):
            if ".git" in d or "node_modules" in d:
                continue
            paths += [os.path.relpath(os.path.join(d, f), ROOT) for f in fs if f.endswith(TEXT_EXT)]
    return [p for p in paths if os.path.isfile(os.path.join(ROOT, p))]


def test_config_json_is_well_formed():
    with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as f:
        cfg = json.load(f)
    assert isinstance(cfg["enclosures"], list)
    enc_ids = [e["id"] for e in cfg["enclosures"]]
    assert len(enc_ids) == len(set(enc_ids)), "duplicate enclosure ids"
    for e in cfg["enclosures"]:
        assert e["name"].strip()
        cam_ids = [c["id"] for c in e["cameras"]]
        assert len(cam_ids) == len(set(cam_ids)), f"duplicate camera ids in {e['name']}"
        for c in e["cameras"]:
            assert c["url"].startswith("https://"), f"{c['id']} must be https (mixed content is blocked)"
            assert not c["url"].rstrip("/").endswith(("/stream", "/snapshot")), "base URL only"
            assert c["label"].strip()


CREDENTIAL_PATTERNS = {
    "rtsp credentials": re.compile(r"rtsp:" r"//(?!USER:PASS@|u:p@|CAMERA_USER:CAMERA_PASS@|\[)[^\s:@/]+:[^\s@/]+@"),
    "github token": re.compile(r"\b(ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b"),
    "google api key": re.compile(r"\bAIza[0-9A-Za-z_\-]{30,}\b"),
    "private key": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
}


@pytest.mark.parametrize("label", sorted(CREDENTIAL_PATTERNS))
def test_no_credentials_in_tracked_files(label):
    pat = CREDENTIAL_PATTERNS[label]
    hits = []
    for rel in tracked_text_files():
        with open(os.path.join(ROOT, rel), encoding="utf-8", errors="ignore") as f:
            for n, line in enumerate(f, 1):
                if pat.search(line):
                    hits.append(f"{rel}:{n}")
    assert not hits, f"{label} found in: {hits}"


def test_inline_javascript_has_no_syntax_errors(tmp_path):
    node = subprocess.run(["node", "--version"], capture_output=True)
    if node.returncode != 0:
        pytest.skip("node not installed")
    html = open(os.path.join(ROOT, "index.html"), encoding="utf-8").read()
    scripts = re.findall(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, flags=re.S)
    assert scripts, "no inline script found"
    for i, code in enumerate(scripts):
        p = tmp_path / f"inline{i}.js"
        p.write_text(code, encoding="utf-8")
        r = subprocess.run(["node", "--check", str(p)], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr


def test_app_alert_list():
    if shutil.which("node") is None:
        pytest.skip("node not installed")
    r = subprocess.run(["node", os.path.join(ROOT, "tests", "alerts_test.js")], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
