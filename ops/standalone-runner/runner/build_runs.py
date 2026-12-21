#!/usr/bin/env python3
"""Build the dead_mans_switch --runs map from standalone-runner state files.
Each wrapper writes state/<job>.lastrun (ISO timestamp) on success.
Output: JSON {job_id: iso_timestamp} for jobs that have run at least once."""
import glob, json, os, sys
state = os.path.expanduser(os.environ.get("SR_HOME", "~/standalone-runner") + "/state")
out = {}
for p in glob.glob(os.path.join(state, "*.lastrun")):
    job = os.path.basename(p)[:-len(".lastrun")]
    with open(p) as f: out[job] = f.read().strip()
json.dump(out, sys.stdout)
