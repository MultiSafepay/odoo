#!/usr/bin/env bash

# Exit if any command fails
set -eo pipefail

RELEASE_VERSION=$1
RELEASE_FOLDER=".dist"
OUTPUT_FOLDER="multisafepay"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# If tag is not supplied, latest tag is used
if [ -z "$RELEASE_VERSION" ]; then
  RELEASE_VERSION=$(git describe --tags --abbrev=0)
fi

echo "Creating release for version: $RELEASE_VERSION"

# Remove old release folder
rm -rf "$RELEASE_FOLDER"
mkdir -p "$RELEASE_FOLDER/$OUTPUT_FOLDER"

# Find all valid Odoo module directories (containing __manifest__.py)
for dir in "$SCRIPT_DIR"/*/; do
  dir_name=$(basename "$dir")

  # Skip hidden directories or non-Odoo-addon directories (e.g. node_modules)
  if [[ "$dir_name" == .* ]] || [ ! -f "$dir/__manifest__.py" ]; then
    continue
  fi

  echo "Adding directory: $dir_name"
  cp -r "$dir" "$RELEASE_FOLDER/$OUTPUT_FOLDER/$dir_name"
done

# Strip Python bytecode/cache, OS metadata, and hidden files/folders
find "$RELEASE_FOLDER/$OUTPUT_FOLDER" \( \
  -name "__pycache__" -o \
  -name "*.pyc" -o \
  -name "*.pyo" -o \
  -name ".DS_Store" -o \
  -name ".*" \
\) -exec rm -rf {} +

# Create the zip file
cd "$RELEASE_FOLDER"
zip -9 -r "${OUTPUT_FOLDER}_${RELEASE_VERSION}.zip" "$OUTPUT_FOLDER"

# Clean up the temporary folder
rm -rf "$OUTPUT_FOLDER"

# Validate the generated zip structure
python3 - "${OUTPUT_FOLDER}_${RELEASE_VERSION}.zip" << 'EOF'
import ast, sys, zipfile
from pathlib import PurePosixPath

expected_modules = {"payment_multisafepay_official", "payment_multisafepay_enhanced", "pos_multisafepay_cloud"}
allowed_files = {"__init__.py", "__manifest__.py", "const.py", "utils.py", "README.rst", "README.md", "pyproject.toml"}
allowed_dirs = {"controllers", "data", "demo", "doc", "helpers", "i18n", "migrations", "models", "readme", "report", "security", "static", "tests", "views", "wizard"}
forbidden_suffixes = {".pyc", ".pyo", ".pyd", ".so", ".log", ".zip"}

with zipfile.ZipFile(sys.argv[1], "r") as zf:
    assert zf.testzip() is None, "Corrupted entry in release zip"
    names = zf.namelist()
    file_set, found_modules = set(names), set()
    for name in names:
        parts = PurePosixPath(name).parts
        assert parts[0] == "multisafepay", f"Entry outside multisafepay/ root: {name}"
        assert not any(p.startswith(".") or p in ("__pycache__", "node_modules") for p in parts), f"Forbidden path in release: {name}"
        if not name.endswith("/"):
            assert PurePosixPath(name).suffix.lower() not in forbidden_suffixes, f"Forbidden file in release: {name}"
        if len(parts) >= 2:
            found_modules.add(parts[1])
            assert parts[1] in expected_modules, f"Unexpected entry under multisafepay/: {name}"
        if len(parts) == 3 and not name.endswith("/"):
            assert parts[2] in allowed_files, f"Unexpected root file in module {parts[1]}: {parts[2]}"
        elif len(parts) >= 3 and (len(parts) > 3 or name.endswith("/")):
            assert parts[2] in allowed_dirs, f"Non-Odoo directory in module {parts[1]}: {parts[2]} ({name})"
    assert found_modules == expected_modules, f"Expected modules {expected_modules}, found {found_modules}"
    for mod in expected_modules:
        assert f"multisafepay/{mod}/__init__.py" in file_set, f"Missing __init__.py in {mod}"
        manifest = ast.literal_eval(zf.read(f"multisafepay/{mod}/__manifest__.py").decode("utf-8"))
        for rel_file in manifest.get("data", []) + manifest.get("demo", []):
            assert f"multisafepay/{mod}/{rel_file}" in file_set, f"Manifest file missing from zip: {mod}/{rel_file}"
EOF

echo "Release created and validated: $RELEASE_FOLDER/${OUTPUT_FOLDER}_${RELEASE_VERSION}.zip"
