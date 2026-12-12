#!/usr/bin/env python3
"""Render launchd/com.hs11.dispatch.plist.template with XML-escaped values.

Usage: render_plist.py REPO HOME STATE_DIR CONFIG   (prints the plist to stdout)
"""
import sys
from pathlib import Path
from xml.sax.saxutils import escape

TEMPLATE = Path(__file__).with_name("launchd") / "com.hs11.dispatch.plist.template"


def render(repo, home, state_dir, config):
    text = TEMPLATE.read_text()
    for key, value in (("REPO", repo), ("HOME", home), ("STATE_DIR", state_dir), ("CONFIG", config)):
        text = text.replace("{{%s}}" % key, escape(value))
    return text


if __name__ == "__main__":
    if len(sys.argv) != 5:
        sys.exit(__doc__)
    sys.stdout.write(render(*sys.argv[1:]))
