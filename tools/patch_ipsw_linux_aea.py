#!/usr/bin/env python3
"""Patch UniXNU/scripts/unixnu/ipsw.py to decrypt AEA archives via blacktop/ipsw on Linux."""
from pathlib import Path

p = Path("UniXNU/scripts/unixnu/ipsw.py")
src = p.read_text(encoding="utf-8")
old = (
    "    if platform.system() != 'Darwin':\n"
    "        raise Error(f'{path.name} is AEA encrypted; decrypting it needs macOS /usr/bin/aea')"
)
new = (
    "    if platform.system() != 'Darwin':\n"
    "        ipsw_bin = tool('ipsw', 'blacktop/ipsw decrypts AEA archives on Linux')\n"
    "        log(f'ipsw: decrypting {path.name} on Linux via ipsw fw aea')\n"
    "        result = subprocess.run([ipsw_bin, 'fw', 'aea', str(path), '--output', str(path.parent)],\n"
    "                                capture_output=True, text=True)\n"
    "        if result.returncode or not out.is_file():\n"
    "            raise Error(f'ipsw fw aea failed on {path.name}: {(result.stderr or result.stdout)[-400:]}')\n"
    "        source = json.loads(path.with_suffix(path.suffix + '.json').read_text())\n"
    "        record.write_text(json.dumps({'member': source.get('member'), 'aea_sha256': source.get('sha256'),\n"
    "                                      'size': out.stat().st_size, 'sha256': sha256_file(out)}, indent=2) + '\\n')\n"
    "        return out"
)
assert old in src, "Expected snippet not found in ipsw.py"
p.write_text(src.replace(old, new, 1), encoding="utf-8")
print("Patched UniXNU/scripts/unixnu/ipsw.py for Linux AEA decryption")
