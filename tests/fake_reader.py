"""Stands in for the Workshop reader: the same lines in and out, with no Steam behind it.

An item's id picks its answer: 404 and 500 fail, 5 has no About.xml, 86 ends the program as a refused
login does, 503 is Steam too busy to give a request code, and any other is a mod with two files.
"""

import base64
import json
import sys

for line in sys.stdin:
    workshop_id, hcontent = line.split()
    answer = {"id": workshop_id, "hcontent": hcontent, "error": None}
    if workshop_id == "86":
        sys.exit(3)
    if workshop_id in ("404", "500"):
        answer["error"] = f"HTTP {workshop_id}"
    elif workshop_id == "503":
        answer["error"] = "no request code: Busy"
    elif workshop_id == "5":
        answer |= {"files": [["scenario.rsc", 9, "ab" * 20]], "about": None, "about_state": "missing"}
    else:
        xml = f"<ModMetaData><packageId>Some.Mod{workshop_id}</packageId><name>Mod</name></ModMetaData>".encode()
        answer |= {
            "files": [["Defs/a.xml", 7, "cd" * 20], ["About/About.xml", len(xml), "ef" * 20]],
            "about": base64.b64encode(xml).decode(),
            "about_state": "read",
        }
    print(json.dumps(answer), flush=True)
