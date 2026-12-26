"""Maintainers: builds ../convert-skill.zip, ready to extract into ~/.claude/skills."""
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKIP = {".git", ".gitattributes", ".gitignore", "dev", "__pycache__"}
out = ROOT.parent / "convert-skill.zip"
with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    files = [f for f in sorted(ROOT.rglob("*")) if f.is_file() and not SKIP & set(f.relative_to(ROOT).parts)]
    for f in files:
        z.write(f, (Path("convert") / f.relative_to(ROOT)).as_posix())
print(f"{out}: {len(files)} files, {out.stat().st_size:,} bytes")
