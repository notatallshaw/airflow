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

"""Compare uv and nab on the Airflow checkout without installing the resolved graph."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import run_nab_constraints as trial
import tomlkit
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

root = Path(__file__).resolve().parent
airflow = trial.AIRFLOW_ROOT_PATH
output = root / "results"
minor = "3.11"
patch = "3.11.18"
cutoff = "2026-11-24T21:13:53Z"
source = trial.prepare_plans(output, root / "baseline", [minor])
data = tomllib.loads(source.read_text())
project_uv = trial.read_project(airflow)["tool"]["uv"]
theme = next(
    p
    for p in tomllib.loads((airflow / "uv.lock").read_text())["package"]
    if p["name"] == "sphinx-airflow-theme"
)["wheels"][0]["url"]
assert sys.version_info[:3] == (3, 11, 18)
timings = {}
for mode in trial.MODES:
    plan = data["tool"]["nab"]["plans"][f"{mode}-311"]
    settings = plan["settings"]
    settings["uploaded-prior-to"] = cutoff
    settings["matrix"].update(
        {
            "python-patches": {minor: patch},
            "platforms": [{"id": "linux_x86_64", "runs-on-libc": "2.36"}],
        }
    )
    direct = data["dependency-groups"][plan["groups"][0]]
    d = output / mode
    d.mkdir()
    (d / "requirements.in").write_text("\n".join(direct) + "\n")
    floor = settings.get("constraints", [])
    (d / "constraints.in").write_text("".join(f"{line}\n" for line in floor))
    pins = list(floor)
    names = set()
    for path in map(Path, settings["workspace"]["members"]):
        name = trial.read_project(path)["project"]["name"]
        names.add(canonicalize_name(name))
        if name == "apache-airflow-devel-common":
            path = airflow / "devel-common"
        pins.append(f"{name} @ {path.as_uri()}")
    if mode == "constraints-source-providers":
        pins.append(f"sphinx-airflow-theme @ {theme}")
    (d / "uv-sources.in").write_text("\n".join(pins) + "\n")
    # Both resolvers consume the same PEP 508 roots. Pin local source routing explicitly
    # so uv does not substitute checkout providers for released ones.
    uv = project_uv["pip"] if mode == "constraints" else project_uv
    project = {
        "project": {
            "name": "airflow-resolver-comparison",
            "version": "0",
            "requires-python": "==3.11.*",
            "dependencies": direct,
        },
        "tool": {
            "nab": {**settings, "package-rules": data["tool"]["nab"]["package-rules"]},
            "uv": {
                "exclude-newer": cutoff,
                "exclude-newer-package": uv["exclude-newer-package"],
                "dependency-metadata": [
                    {
                        "name": "gssapi",
                        "version": "1.12.0",
                        "requires-python": ">=3.9",
                        "requires-dist": ["decorator"],
                    }
                ],
            },
        },
    }
    # Use the named plan and default resolution mode selected by Breeze.
    plan_name = f"{mode}-311"
    plan["format"] = "requirements-without-hashes"
    plan["output"] = "../requirements.txt"
    project["project"] = data["project"]
    project["dependency-groups"] = {plan["groups"][0]: direct}
    project["tool"]["nab"] = {
        "package-rules": data["tool"]["nab"]["package-rules"],
        "plans": {plan_name: plan},
    }
    (d / "pyproject.toml").write_text(tomlkit.dumps(project))
    common_nab = [
        sys.executable,
        "-m",
        "nab",
        "lock",
        "pyproject.toml",
        "--plan",
        plan_name,
        "--upgrade",
        "--no-emit-workspace",
    ]
    common_uv = [
        "uv",
        "pip",
        "compile",
        "requirements.in",
        "-c",
        "uv-sources.in",
        "--no-sources",
        "--python",
        sys.executable,
        "--python-version",
        patch,
        "--python-platform",
        "x86_64-manylinux_2_36",
        "--index-url",
        "https://pypi.org/simple",
        "--no-header",
        "--no-annotate",
        "--upgrade",
    ]
    log = []
    all_pins = {}
    with tempfile.TemporaryDirectory() as tmp:
        for iteration in range(2):
            for resolver in ("uv", "nab") if iteration == 0 else ("nab", "uv"):
                dest = d / f"{resolver}-{iteration}.txt"
                command = (
                    [*common_uv, "-o", str(dest)]
                    if resolver == "uv"
                    else [*common_nab, "--output", str(dest)]
                )
                env = {
                    **os.environ,
                    "NAB_CACHE_DIR": f"{tmp}/nab",
                    "UV_CACHE_DIR": f"{tmp}/{resolver}-uv",
                    "PIP_CACHE_DIR": f"{tmp}/{resolver}-pip",
                    "PYTHONHASHSEED": "0",
                }
                start = time.monotonic()
                with (d / f"{resolver}-{iteration}.log").open("w") as f:
                    subprocess.run(
                        command,
                        cwd=d,
                        env=env,
                        check=True,
                        stdout=f,
                        stderr=subprocess.STDOUT,
                    )
                elapsed = time.monotonic() - start
                log.append(
                    {
                        "resolver": resolver,
                        "cache": "warm" if iteration else "cold",
                        "seconds": elapsed,
                    }
                )
                print(mode, resolver, log[-1]["cache"], f"{elapsed:.2f}s", flush=True)
                selected = {}
                for line in dest.read_text().splitlines():
                    if not line or line.startswith(("#", "-")):
                        continue
                    req = Requirement(line)
                    name = canonicalize_name(req.name)
                    if (
                        name in names
                        or name in {"pip", "wheel", "setuptools", "distribute"}
                        or (
                            mode == "constraints-source-providers"
                            and name == "sphinx-airflow-theme"
                        )
                    ):
                        continue
                    (spec,) = req.specifier
                    assert spec.operator == "==", line
                    selected[name] = spec.version
                if resolver in all_pins:
                    assert all_pins[resolver] == selected
                all_pins[resolver] = selected
    a, b = all_pins["uv"], all_pins["nab"]
    difference = {
        k: [a.get(k), b.get(k)]
        for k in sorted(a.keys() | b.keys())
        if a.get(k) != b.get(k)
    }
    timings[mode] = {
        "times": log,
        "uv": len(a),
        "nab": len(b),
        "differences": difference,
    }
    (output / "comparison.json").write_text(json.dumps(timings, indent=2) + "\n")
    print(mode, len(a), len(b), difference, flush=True)
