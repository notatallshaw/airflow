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

"""Refresh or check native nab locks for Airflow's PEP 723 scripts."""

from __future__ import annotations

import argparse
import re
import subprocess
import tomllib
from pathlib import Path

# PEP 723 stores the script's TOML between two comment delimiters.
SCRIPT_BLOCK = re.compile(rb"^# /// script\r?\n((?:#(?: [^\r\n]*)?\r?\n)*)# ///\r?$", re.MULTILINE)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify existing locks without writing.")
    parser.add_argument(
        "paths", nargs="*", type=Path, help="Script paths, relative to the current directory."
    )
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[2]
    paths = args.paths
    if not paths:
        locks = subprocess.check_output(["git", "ls-files", "-z", "--", "*.py.lock"], cwd=root)
        paths = [root / name.decode() for name in locks.split(b"\0") if name]

    for path in paths:
        script = (path.with_suffix("") if path.name.endswith(".py.lock") else path).resolve()
        block = SCRIPT_BLOCK.search(script.read_bytes())
        if block is None:
            raise SystemExit(f"Missing inline script metadata in {script}")

        metadata = tomllib.loads("\n".join(line[2:].decode() for line in block[1].splitlines()))
        command = [
            str(root / "scripts/tools/nab"),
            "lock",
            "--script",
            script.name,
            "--format",
            "uv",
            "--project-matrix-python",
            metadata.get("requires-python", ">=3.8"),
            "--project-matrix-python-order",
            "desc",
            "--project-matrix-platforms",
            "linux_x86_64",
            "linux_aarch64",
            "macos_x86_64",
            "macos_arm64",
            "windows_amd64",
        ]
        if args.check:
            command.append("--locked")
        subprocess.run(command, cwd=script.parent, check=True)


if __name__ == "__main__":
    main()
