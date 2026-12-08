"""Behavioral tests for the browser sanitizer in web/templates/base.html.

The sanitizer is client-side JavaScript, so these run it in node when
available (skipped where node is absent, e.g. the container test image).
They exercise the real functions extracted from the template — not a re-
implementation — so a regression in the allowlists or URL filter fails here.
"""

import re
import shutil
import subprocess

import pytest

TEMPLATE = "src/jira_emulator/web/templates/base.html"

node = shutil.which("node")
pytestmark = pytest.mark.skipif(node is None, reason="node is not available")


def _extract_functions(source: str) -> str:
    m = re.search(r"(var SAFE_TAGS.*?)(?=    document\.addEventListener)", source, re.DOTALL)
    assert m, "sanitizer block not found in base.html"
    return m.group(1)


def _run_node(script: str) -> str:
    proc = subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def _sanitizer_source() -> str:
    with open(TEMPLATE) as f:
        return _extract_functions(f.read())


def test_safe_url_rejects_dangerous_schemes():
    script = (
        _sanitizer_source()
        + """
console.log([safeUrl('javascript:alert(1)'), safeUrl(' data:text/html,x'), safeUrl('vbscript:x'),
             safeUrl('https://ok.example/a'), safeUrl('/rel'), safeUrl('#frag'), safeUrl('mailto:a@b.c')]
      .map(Boolean).join(','));
"""
    )
    assert _run_node(script) == "false,false,false,true,true,true,true"


def test_allowlists_do_not_admit_style_or_event_handlers():
    script = (
        _sanitizer_source()
        + """
console.log(JSON.stringify({style: 'style' in SAFE_ATTRS, onerror: 'onerror' in SAFE_ATTRS,
                            script: 'SCRIPT' in SAFE_TAGS, iframe: 'IFRAME' in SAFE_TAGS,
                            img: 'IMG' in SAFE_TAGS, a: 'A' in SAFE_TAGS}));
"""
    )
    assert _run_node(script) == '{"style":false,"onerror":false,"script":false,"iframe":false,"img":true,"a":true}'
