"""Build a separate v2 distribution without local state, secrets or legacy tooling."""
from argparse import ArgumentParser
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parent
ENTRY = ("memory_mcp_v2.py", "remote_mcp_bridge.py", "memory_hook_v2.py",
         "sync_vps_memory.py", "memory_sensitive.py")
DOCS = ("LICENSE", "V2-ACCEPTANCE.md", "pyproject.toml", "uv.lock")


def build(target):
    files = [ROOT / name for name in ENTRY + DOCS]
    for folder in ("core", "adapters"):
        files.extend(sorted((ROOT / folder).glob("*.py")))
    target.parent.mkdir(parents=True, exist_ok=True)
    with ZipFile(target, "x", ZIP_DEFLATED) as archive:
        for path in files:
            archive.write(path, path.relative_to(ROOT))


if __name__ == "__main__":
    parser = ArgumentParser()
    parser.add_argument("output", type=Path)
    build(parser.parse_args().output)
