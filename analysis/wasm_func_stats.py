#!/usr/bin/env python3
"""Per-function size + opcode stats for a wasm module.

Walks the code section, decodes each function body, and reports:
  - total functions
  - size distribution (top N largest by code bytes)
  - per-function basic-block count (number of `block`/`loop`/`if` openings)
  - opcode counts of interest: call, call_indirect, br_table, memory.copy/fill, etc.

Counts only what matters for cranelift compile cost: structured control flow
opens, br_table sizes, indirect calls, large local frames.
"""
import struct
import sys
from pathlib import Path
from collections import Counter

# Single-byte opcodes that "open" a basic block (push a control frame).
OPEN_BLOCK = {0x02, 0x03, 0x04}  # block, loop, if

# Opcodes we want named counts for.
OPCODE_NAMES = {
    0x02: "block",
    0x03: "loop",
    0x04: "if",
    0x05: "else",
    0x0b: "end",
    0x0c: "br",
    0x0d: "br_if",
    0x0e: "br_table",
    0x10: "call",
    0x11: "call_indirect",
    0xfc: "0xfc-prefix",  # memory.copy/fill, table.* (need second byte)
    0xfd: "simd-prefix",
}

# Opcodes that take an immediate. We only need "skip immediate bytes" semantics
# enough to walk past each instruction. We don't need to fully decode operands.
def read_uleb(buf, pos):
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7f) << shift
        if (b & 0x80) == 0:
            return result, pos
        shift += 7

def read_sleb(buf, pos):
    result = 0
    shift = 0
    while True:
        b = buf[pos]
        pos += 1
        result |= (b & 0x7f) << shift
        shift += 7
        if (b & 0x80) == 0:
            if shift < 64 and (b & 0x40):
                result |= -(1 << shift)
            return result, pos

# Parse code section.
def parse_code_section(buf, start, size):
    end = start + size
    pos = start
    nfuncs, pos = read_uleb(buf, pos)
    funcs = []
    for i in range(nfuncs):
        body_size, pos = read_uleb(buf, pos)
        body_start = pos
        body_end = body_start + body_size
        # locals decl: vec of (count, valtype)
        nlocals_groups, p = read_uleb(buf, body_start)
        local_count = 0
        for _ in range(nlocals_groups):
            cnt, p = read_uleb(buf, p)
            local_count += cnt
            # valtype: 1 byte (or 2 for ref types? 0x6b/0x6c). Skip 1.
            p += 1
        instr_start = p
        funcs.append((i, body_size, local_count, instr_start, body_end))
        pos = body_end
    return funcs

# Walk instructions of a function body, collecting stats.
def func_stats(buf, instr_start, body_end):
    stats = {
        "n_instr": 0,
        "blocks": 0,    # block/loop/if openings
        "loops": 0,
        "ifs": 0,
        "br_table_total_targets": 0,
        "br_tables": 0,
        "calls": 0,
        "call_indirects": 0,
        "memory_ops": 0,  # i32/i64 load/store
        "global_ops": 0,
        "table_ops": 0,
    }
    pos = instr_start
    end = body_end
    depth = 1  # one implicit block for function body, ends at final 0x0b
    while pos < end:
        op = buf[pos]
        pos += 1
        stats["n_instr"] += 1

        # control
        if op == 0x02:
            stats["blocks"] += 1
            depth += 1
            # blocktype
            pos = skip_blocktype(buf, pos)
        elif op == 0x03:
            stats["loops"] += 1
            stats["blocks"] += 1
            depth += 1
            pos = skip_blocktype(buf, pos)
        elif op == 0x04:
            stats["ifs"] += 1
            stats["blocks"] += 1
            depth += 1
            pos = skip_blocktype(buf, pos)
        elif op == 0x05:  # else
            pass
        elif op == 0x0b:  # end
            depth -= 1
        elif op == 0x0c or op == 0x0d:  # br / br_if
            _, pos = read_uleb(buf, pos)
        elif op == 0x0e:  # br_table
            ntargets, pos = read_uleb(buf, pos)
            stats["br_tables"] += 1
            stats["br_table_total_targets"] += ntargets + 1  # +default
            for _ in range(ntargets + 1):
                _, pos = read_uleb(buf, pos)
        elif op == 0x10:  # call
            stats["calls"] += 1
            _, pos = read_uleb(buf, pos)
        elif op == 0x11:  # call_indirect
            stats["call_indirects"] += 1
            _, pos = read_uleb(buf, pos)
            _, pos = read_uleb(buf, pos)
        elif op == 0x09:
            stats["calls"] += 1  # return_call
            _, pos = read_uleb(buf, pos)
        elif op == 0x0f:  # return
            pass
        elif op == 0x00 or op == 0x01:  # unreachable, nop
            pass
        elif op == 0x12:  # return_call (proposal)
            _, pos = read_uleb(buf, pos)
        elif op == 0x13:  # return_call_indirect
            _, pos = read_uleb(buf, pos)
            _, pos = read_uleb(buf, pos)
        elif op == 0x1a or op == 0x1b:  # drop, select
            pass
        elif op == 0x1c:  # select t*
            n, pos = read_uleb(buf, pos)
            pos += n  # n valtypes
        # variable
        elif op in (0x20, 0x21, 0x22):  # local.get/set/tee
            _, pos = read_uleb(buf, pos)
        elif op in (0x23, 0x24):  # global.get/set
            stats["global_ops"] += 1
            _, pos = read_uleb(buf, pos)
        # table
        elif op in (0x25, 0x26):  # table.get/set
            stats["table_ops"] += 1
            _, pos = read_uleb(buf, pos)
        # memory load/store (0x28..0x3e), all take memarg = 2 ulebs
        elif 0x28 <= op <= 0x3e:
            stats["memory_ops"] += 1
            _, pos = read_uleb(buf, pos)
            _, pos = read_uleb(buf, pos)
        elif op == 0x3f or op == 0x40:  # memory.size / memory.grow (mem idx 1 byte)
            pos += 1
        # const
        elif op == 0x41:  # i32.const
            _, pos = read_sleb(buf, pos)
        elif op == 0x42:  # i64.const
            _, pos = read_sleb(buf, pos)
        elif op == 0x43:  # f32.const
            pos += 4
        elif op == 0x44:  # f64.const
            pos += 8
        # numeric, no immediates
        elif 0x45 <= op <= 0xc4:
            pass
        # ref types
        elif op == 0xd0:
            pos += 1  # reftype
        elif op == 0xd1:  # ref.is_null
            pass
        elif op == 0xd2:  # ref.func
            _, pos = read_uleb(buf, pos)
        # 0xfc prefix: bulk memory + table + saturating trunc
        elif op == 0xfc:
            sub, pos = read_uleb(buf, pos)
            # 0..7: trunc_sat (no immediates)
            # 8: memory.init (dataidx, mem 0x00) -> 1 uleb + 1 byte
            # 9: data.drop (dataidx)
            # 10: memory.copy (mem,mem)
            # 11: memory.fill (mem)
            # 12: table.init (elemidx, tableidx)
            # 13: elem.drop (elemidx)
            # 14: table.copy (table, table)
            # 15..17: table.grow/size/fill (tableidx)
            if sub <= 7:
                pass
            elif sub == 8:
                _, pos = read_uleb(buf, pos)
                pos += 1
            elif sub == 9:
                _, pos = read_uleb(buf, pos)
            elif sub == 10:
                pos += 2
            elif sub == 11:
                pos += 1
            elif sub == 12:
                _, pos = read_uleb(buf, pos)
                _, pos = read_uleb(buf, pos)
            elif sub == 13:
                _, pos = read_uleb(buf, pos)
            elif sub == 14:
                _, pos = read_uleb(buf, pos)
                _, pos = read_uleb(buf, pos)
            elif sub in (15, 16, 17):
                _, pos = read_uleb(buf, pos)
            else:
                raise ValueError(f"unknown 0xfc subop {sub} at {pos}")
        # 0xfd prefix: SIMD. Handle the common ones used by bulk-memory-ish; many take memarg+laneidx.
        elif op == 0xfd:
            sub, pos = read_uleb(buf, pos)
            # SIMD opcode immediates vary. Common forms:
            # v128.load/store etc.: memarg (2 ulebs)
            # vN.load_lane/store_lane: memarg + 1-byte laneidx
            # v128.const: 16 bytes
            # i8x16.shuffle: 16 bytes (laneidx)
            # extract_lane / replace_lane: 1-byte laneidx
            # binops: nothing
            simd_table = {
                # loads/stores (memarg)
                0x00: ("memarg",), 0x01: ("memarg",), 0x02: ("memarg",), 0x03: ("memarg",),
                0x04: ("memarg",), 0x05: ("memarg",), 0x06: ("memarg",), 0x07: ("memarg",),
                0x08: ("memarg",), 0x09: ("memarg",), 0x0a: ("memarg",), 0x0b: ("memarg",),
                # v128.const
                0x0c: ("16b",),
                # i8x16.shuffle
                0x0d: ("16b",),
                # load_lane/store_lane
                0x54: ("memarg", "lane"), 0x55: ("memarg", "lane"),
                0x56: ("memarg", "lane"), 0x57: ("memarg", "lane"),
                0x58: ("memarg", "lane"), 0x59: ("memarg", "lane"),
                0x5a: ("memarg", "lane"), 0x5b: ("memarg", "lane"),
                # load32_zero/64_zero
                0x5c: ("memarg",), 0x5d: ("memarg",),
                # extract_lane / replace_lane (i8x16/i16x8/i32x4/i64x2/f32x4/f64x2)
                0x15: ("lane",), 0x16: ("lane",), 0x17: ("lane",),
                0x18: ("lane",), 0x19: ("lane",),
                0x1b: ("lane",),
                0x1c: ("lane",), 0x1d: ("lane",),
                0x1f: ("lane",),
                0x20: ("lane",), 0x21: ("lane",), 0x22: ("lane",),
            }
            spec = simd_table.get(sub, ())
            for kind in spec:
                if kind == "memarg":
                    _, pos = read_uleb(buf, pos)
                    _, pos = read_uleb(buf, pos)
                elif kind == "lane":
                    pos += 1
                elif kind == "16b":
                    pos += 16
            # Many SIMD ops have NO immediate; if sub not in table, assume zero immediate.
        # 0xfe prefix: atomic threads
        elif op == 0xfe:
            sub, pos = read_uleb(buf, pos)
            # atomic.fence: 1 byte; rest are memarg.
            if sub == 0x03:
                pos += 1
            else:
                _, pos = read_uleb(buf, pos)
                _, pos = read_uleb(buf, pos)
        else:
            raise ValueError(f"unknown opcode 0x{op:02x} at {pos-1}")
    return stats

def skip_blocktype(buf, pos):
    # blocktype: 0x40 (empty), valtype byte, OR signed leb (negative single byte already, positive type idx)
    b = buf[pos]
    if b == 0x40 or 0x6b <= b <= 0x7f:
        return pos + 1
    # else it's a (positive) signed leb type idx
    _, pos = read_sleb(buf, pos)
    return pos

# Section walker: returns (section_id, start_of_payload, payload_size).
def iter_sections(buf):
    if buf[:4] != b"\x00asm":
        raise ValueError("not a wasm file")
    pos = 8
    while pos < len(buf):
        sid = buf[pos]
        pos += 1
        size, pos = read_uleb(buf, pos)
        yield sid, pos, size
        pos += size

def main():
    if len(sys.argv) < 2:
        print("usage: wasm_func_stats.py file.wasm [file.wasm ...]", file=sys.stderr)
        sys.exit(1)

    for path in sys.argv[1:]:
        buf = Path(path).read_bytes()
        funcs_meta = None
        for sid, start, size in iter_sections(buf):
            if sid == 10:  # code section
                funcs_meta = parse_code_section(buf, start, size)
                break
        if funcs_meta is None:
            print(f"{path}: no code section")
            continue

        rows = []
        agg = Counter()
        agg["n_funcs"] = len(funcs_meta)
        for fidx, body_size, local_count, instr_start, body_end in funcs_meta:
            s = func_stats(buf, instr_start, body_end)
            rows.append((fidx, body_size, local_count, s))
            for k, v in s.items():
                agg[k] += v

        rows.sort(key=lambda r: -r[1])  # by body_size desc
        total_body = sum(r[1] for r in rows)
        print(f"=== {path} ===")
        print(f"funcs={len(rows)}  total_code_bytes={total_body}  avg_body={total_body//len(rows)}")
        print(f"top opcodes: blocks={agg['blocks']} (loops={agg['loops']} ifs={agg['ifs']})  "
              f"br_tables={agg['br_tables']} (avg_targets={agg['br_table_total_targets']/max(1,agg['br_tables']):.1f})  "
              f"calls={agg['calls']}  call_indirects={agg['call_indirects']}  "
              f"mem_ops={agg['memory_ops']}  globals={agg['global_ops']}")
        print(f"top 15 by code size:")
        print(f"  {'fidx':>6} {'bytes':>8} {'locals':>6} {'instr':>6} {'blocks':>6} {'br_tab':>6} {'calls':>5} {'cind':>4}")
        for r in rows[:15]:
            fidx, bs, lc, s = r
            print(f"  {fidx:>6} {bs:>8} {lc:>6} {s['n_instr']:>6} {s['blocks']:>6} {s['br_tables']:>6} "
                  f"{s['calls']:>5} {s['call_indirects']:>4}")

        # body-size distribution buckets
        buckets = [(0,256),(256,1024),(1024,4096),(4096,16384),(16384,65536),(65536,1<<30)]
        print("size buckets:")
        for lo, hi in buckets:
            cnt = sum(1 for r in rows if lo <= r[1] < hi)
            tot = sum(r[1] for r in rows if lo <= r[1] < hi)
            label = f"[{lo},{hi})" if hi < (1<<30) else f"[{lo},inf)"
            print(f"  {label:>16} : {cnt:>5} funcs  {tot:>10} bytes  ({100*tot/total_body:5.1f}%)")
        print()

if __name__ == "__main__":
    main()
