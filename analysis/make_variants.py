#!/usr/bin/env python3
"""Append a unique custom section to a wasm so each variant has a distinct sha256.

Wasm custom sections (id=0) carry no execution semantics, so they don't change
compile cost — but they do change the raw bytes (and hence the deploy-time
hash used as nearcore's ContractRuntimeCache key).

Format: custom-section bytes are
  [0x00] [size:uleb128] [name_len:uleb128] [name:bytes] [payload:bytes]

We pick a name "v" and a 1-byte payload = variant index. That's 5 bytes total
per variant: 0x00 0x03 0x01 'v' i.

Usage:
  make_variants.py <input.wasm> <out_dir> <N>
"""
import hashlib
import sys
from pathlib import Path

def main():
    if len(sys.argv) != 4:
        print("usage: make_variants.py <input.wasm> <out_dir> <N>", file=sys.stderr)
        sys.exit(1)
    src = Path(sys.argv[1])
    out = Path(sys.argv[2])
    n = int(sys.argv[3])
    out.mkdir(parents=True, exist_ok=True)
    base = src.read_bytes()
    base_hash = hashlib.sha256(base).hexdigest()
    print(f"src: {src} ({len(base)} bytes, sha256={base_hash[:16]}...)")
    seen = set()
    for i in range(n):
        # custom section: id=0, size=3, name_len=1, name='v', payload=[i]
        cs = bytes([0x00, 0x03, 0x01, ord('v'), i & 0xff])
        variant = base + cs
        h = hashlib.sha256(variant).hexdigest()
        if h in seen:
            raise RuntimeError("hash collision; need a different payload scheme")
        seen.add(h)
        p = out / f"{src.stem}.var{i:02d}.wasm"
        p.write_bytes(variant)
        print(f"  v{i:02d}: {len(variant)} bytes  sha256={h[:16]}...  -> {p.name}")
    total = sum((out / f"{src.stem}.var{i:02d}.wasm").stat().st_size for i in range(n))
    print(f"total raw: {total} bytes ({total/1024:.1f} KiB)  cap=4194304 (4096 KiB)")
    if total > 4_194_304:
        print("WARNING: exceeds 4 MiB receipt cap")

if __name__ == "__main__":
    main()
