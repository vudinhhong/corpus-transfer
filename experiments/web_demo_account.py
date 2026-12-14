"""Register the demo runs under a demo account of the multi-user web UI (for the screenshots).

usage: web_demo_account.py <demo dir> <web data dir>
The account exists only inside the throw-away screenshot container.
"""
import shutil
import sys
from pathlib import Path

from corpus_transfer.web.store import Store

demo, data = Path(sys.argv[1]), Path(sys.argv[2])
store = Store(data)
user = store.find_user("demo") or store.create_user("demo", "demo-password-only-for-screenshots")
for run_id, name in (("A-verified", "Synthetic corpus → Label Studio (faulty export)"),
                     ("B-review", "Synthetic corpus → Label Studio")):
    dest = store.run_dir(user.id, run_id)
    if not dest.exists():
        shutil.copytree(demo / "runs" / run_id, dest)
        store.add_run(user.id, run_id, name, "brat", "labelstudio", None)
print("demo account ready")
