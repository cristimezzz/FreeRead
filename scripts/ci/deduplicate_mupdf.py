"""Tauri 会展开 PyInstaller 的软链接。仅合并内容一致且加载路径已验证的 MuPDF 库。"""

import hashlib
import subprocess
import sys
from pathlib import Path


def digest(path: Path) -> bytes:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def deduplicate(root: Path) -> None:
    package = root / "pymupdf"
    libraries = ["libmupdf.dylib", "libmupdfcpp.so"]
    for name in libraries:
        link = root / name
        source = package / name
        if not (source.is_file() and link.is_file() and not source.is_symlink()):
            return
        if digest(link) != digest(source):
            return
    for binary in package.glob("*.so"):
        deps = subprocess.check_output(["otool", "-L", binary], text=True)
        paths = subprocess.check_output(["otool", "-l", binary], text=True)
        if "path @loader_path/.. " not in paths:
            return
        for line in deps.splitlines()[1:]:
            dep = line.strip().split(" (")[0]
            if Path(dep).name in libraries and dep != f"@rpath/{Path(dep).name}":
                return
    for name in libraries:
        (package / name).replace(root / name)
    bridge = root / libraries[1]
    subprocess.run(
        ["install_name_tool", "-rpath", "@loader_path/..", "@loader_path", bridge], check=True
    )
    subprocess.run(["codesign", "--force", "--sign", "-", bridge], check=True)


if __name__ == "__main__":
    deduplicate(Path(sys.argv[1]))
