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

"""Resolve direct PEP 508 requirements with Airflow's package upload cutoffs."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tomllib
from pathlib import Path
from platform import python_version
from tempfile import TemporaryDirectory

import tomlkit
from in_container_utils import AIRFLOW_ROOT_PATH
from packaging.requirements import Requirement


def read_project(directory: Path) -> dict:
    with (directory / "pyproject.toml").open("rb") as file:
        return tomllib.load(file)


def cooldown_settings(config: dict) -> dict:
    def cutoff(value: str | bool) -> str | bool:
        # uv uses English durations, while nab uses ISO 8601 day intervals.
        if isinstance(value, str) and (days := re.fullmatch(r"(\d+) days?", value)):
            return f"P{days[1]}D"

        return value

    return {
        "uploaded-prior-to": cutoff(config["exclude-newer"]),
        "packages": {
            name: {"uploaded-prior-to": cutoff(value)}
            for name, value in config["exclude-newer-package"].items()
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--python", default=python_version(), help="Target Python version (defaults to this interpreter)."
    )
    parser.add_argument("requirements", nargs="+", type=Requirement)
    args = parser.parse_args()

    settings = cooldown_settings(read_project(AIRFLOW_ROOT_PATH)["tool"]["uv"]["pip"])
    document = {
        "project": {
            "name": "airflow-requirements",
            "version": "0",
            "dependencies": [str(requirement) for requirement in args.requirements],
        },
        "tool": {"nab": settings},
    }
    with TemporaryDirectory() as directory:
        path = Path(directory) / "pyproject.toml"
        path.write_text(tomlkit.dumps(document), encoding="utf-8")
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "nab",
                "lock",
                str(path),
                "--no-workspace-discovery",
                "--python",
                args.python,
                "--format",
                "requirements-without-hashes",
                "--output",
                "-",
                "--upgrade",
            ],
            check=False,
        ).returncode


if __name__ == "__main__":
    raise SystemExit(main())
