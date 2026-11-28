# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements.  See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership.  The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License.  You may obtain a copy of the License at
#
#   http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied.  See the License for the
# specific language governing permissions and limitations
# under the License.

"""Time the two constraint variants generated in the matching Breeze job."""

from __future__ import annotations

import json
import platform
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import tomlkit

import run_nab_constraints as trial
from compare_nab_constraints import read_pins

root = Path(__file__).resolve().parent

minor = "3.11"
patch = "3.11.18"
assert platform.python_version() == patch and platform.machine() == "x86_64"

# Select the image job's modes, architecture and exact CPython patch.
trial.MODES = ("constraints-source-providers", "constraints")
trial.PLATFORMS = ("linux_x86_64",)
output = root / "output"
start = time.monotonic()
project = trial.prepare_plans(output, root / "baseline", [minor])
with project.open("rb") as stream:
    manifest = tomllib.load(stream)
plans = manifest["tool"]["nab"]["plans"]
del plans["ci"]  # The image job does not emit a combined uv lock.
for plan in plans.values():
    plan["settings"]["matrix"]["python-patches"] = {minor: patch}
    plan["settings"]["uploaded-prior-to"] = "2026-11-24T21:13:53Z"
project.write_text(tomlkit.dumps(manifest), encoding="utf-8")
prepared = time.monotonic()

subprocess.run(
    [
        sys.executable,
        "-m",
        "nab",
        "lock",
        str(project.relative_to(output)),
        "--all-plans",
        "--upgrade",
        "--no-emit-workspace",
    ],
    cwd=output,
    check=True,
)
resolved = time.monotonic()
trial.export_constraints(output, {minor: patch})
finished = time.monotonic()

comparisons = {}
for mode in trial.MODES:
    name = f"{mode}-{minor}.txt"
    expected = set(read_pins(root / "image" / name))
    actual = set(read_pins(output / "linux_x86_64" / name))
    comparisons[mode] = {
        "image": len(expected),
        "nab": len(actual),
        "image_only": sorted(expected - actual),
        "nab_only": sorted(actual - expected),
    }
assert (
    not comparisons["constraints"]["image_only"]
    and not comparisons["constraints"]["nab_only"]
), comparisons["constraints"]
timing = {
    "python": patch,
    "platform": platform.machine(),
    "timed_modes": trial.MODES,
    "prepare_seconds": prepared - start,
    "nab_lock_seconds": resolved - prepared,
    "export_seconds": finished - resolved,
    "generation_seconds": finished - start,
    "comparisons": comparisons,
}
(root / "timing.json").write_text(json.dumps(timing, indent=2) + "\n")
print(f"Generated both constraints files in {finished - start:.2f}s")
print(f"Matched all {comparisons['constraints']['image']} released-provider pins")
