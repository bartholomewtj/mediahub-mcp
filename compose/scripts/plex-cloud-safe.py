#!/usr/bin/env python3
"""Configure Plex Preferences.xml for cloud-backed media mounts.

Turns off auto-empty-trash (so a temporary mount drop never wipes watch history),
deep scheduled media analysis (so Plex does not re-read clouded files), and
video preview thumbnails (which bloat /config), while keeping intro/credits
marker detection active on newly added media (run locally during the 24h
staging window before cloud-mover uploads the video file).
"""

from __future__ import annotations

import argparse
import sys
import xml.etree.ElementTree as ET

WANT = {
    "autoEmptyTrash": "0",
    "ButlerTaskDeepMediaAnalysis": "0",
    "GenerateBIFFBehavior": "never",
    "GenerateIntroMarkerBehavior": "asap",
    "GenerateCreditsMarkerBehavior": "asap",
}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefs", required=True)
    args = ap.parse_args()

    tree = ET.parse(args.prefs)
    root = tree.getroot()
    changed = False
    for k, v in WANT.items():
        cur = root.attrib.get(k)
        if cur != v:
            print(f"{k}: {cur!r} -> {v!r}")
            root.attrib[k] = v
            changed = True
        else:
            print(f"{k}: already {v!r}")
    if changed:
        tree.write(args.prefs, encoding="utf-8", xml_declaration=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
