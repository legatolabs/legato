"""Gather notices from the Python and Swift dependencies actually installed in a release bundle."""
from importlib import metadata
from pathlib import Path
import sys


def notices(python_notices: Path, sparkle_checkout: Path) -> str:
    sections = [python_notices.read_text(encoding="utf-8"), "Sparkle\n\n" + (sparkle_checkout / "LICENSE").read_text()]
    for dist in sorted(metadata.distributions(), key=lambda d: d.metadata["Name"].casefold()):
        name = dist.metadata["Name"]
        if name.casefold() == "pip":
            continue  # removed before signing
        parts = [f"{name} {dist.version}"]
        for file in dist.files or ():
            if "licenses" in file.parts or file.name.upper().startswith(("LICENSE", "COPYING", "COPYRIGHT", "NOTICE")):
                path = Path(dist.locate_file(file))
                if path.is_file():
                    parts.append(f"{file}\n{path.read_text(encoding='utf-8', errors='replace')}")
        if len(parts) == 1:
            parts.extend(filter(None, (dist.metadata.get("License-Expression"), dist.metadata.get("License"),
                                       dist.metadata.get("Home-page"))))
        sections.append("\n\n".join(parts))
    return "\n\n".join(sections) + "\n"


if __name__ == "__main__":
    dest, python_notices, sparkle = map(Path, sys.argv[1:])
    dest.write_text(notices(python_notices, sparkle), encoding="utf-8")
