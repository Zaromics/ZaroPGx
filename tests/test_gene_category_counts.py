"""Each category's count in config/genes.json is the length of its gene list.

Nothing reads the counts, so three had drifted without a failure: phase2 said 8 and
listed 12, receptors 11 and 16, other 15 and 16. A reader of the file believes them.
"""

import json
from pathlib import Path

GENES = Path(__file__).resolve().parents[1] / "config" / "genes.json"


def test_every_category_count_is_its_list_length():
    categories = json.loads(GENES.read_text(encoding="utf-8"))["categories"]
    wrong = {
        name: (body["count"], [len(v) for v in body.values() if isinstance(v, list)])
        for name, body in categories.items()
        if "count" in body
        and [body["count"]] != [len(v) for v in body.values() if isinstance(v, list)]
    }
    assert wrong == {}
