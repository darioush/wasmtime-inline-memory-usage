#!/usr/bin/env python3
"""Per-contract structural metrics scanner.

Emits one CSV row per wasm covering every metric that is:
  (a) capped by a current protocol parameter (parameters.snap)
  (b) capped by PR-15611 (max_params_per_function/_per_contract)
  (c) suggested as a future cap in the call_indirect-storm writeup
      (max_call_indirect_per_function/_per_contract)
  (d) a plausible cranelift cost driver suggested for further study
      (br_if/br_table density, simd ops, f64 arith, memory.copy/fill,
      tail calls, return_call_indirect, distinct signatures, globals).

NOT computed here:
  - max_operand_stack_bytes_per_fn / _per_contract
    (the parameters.snap `max_stack_height` cap is enforced in BYTES
    using finite_wasm's analysis pass; computing it correctly requires
    the same pass, so we let bench-instrument-wasm emit it.)
  - instrumented_size (master vs altgas) — produced by bench-instrument-wasm.
  - compile_s / cwasm bytes — produced by repro36/44.

Usage:
  scan_all_metrics.py <wasm_dir> [out.csv]
"""
import csv
import sys
from collections import Counter
from pathlib import Path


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


def skip_blocktype(buf, pos):
    b = buf[pos]
    if b == 0x40 or 0x6b <= b <= 0x7f:
        return pos + 1
    _, pos = read_sleb(buf, pos)
    return pos


def parse_type_section(buf, start, size):
    """List of (n_params, n_results) per type. Bails on non-MVP type forms
    (sub/rec types from the GC proposal); these aren't enabled on near
    today, but if encountered we mark the type with (-1, -1)."""
    pos = start
    n, pos = read_uleb(buf, pos)
    types = []
    for _ in range(n):
        b = buf[pos]
        pos += 1
        if b == 0x60:
            n_params, pos = read_uleb(buf, pos)
            pos += n_params  # one byte per valtype
            n_results, pos = read_uleb(buf, pos)
            pos += n_results
            types.append((n_params, n_results))
        else:
            # GC sub/rec types — give up parsing further types in this section
            types.append((-1, -1))
            return types
    return types


def parse_import_section(buf, start, size):
    """Returns ((n_func, n_table, n_mem, n_global), [func_typeidx ...])."""
    pos = start
    n, pos = read_uleb(buf, pos)
    counts = [0, 0, 0, 0]
    func_typeidxs = []
    for _ in range(n):
        l, pos = read_uleb(buf, pos)
        pos += l
        l, pos = read_uleb(buf, pos)
        pos += l
        kind = buf[pos]
        pos += 1
        if kind == 0x00:
            ti, pos = read_uleb(buf, pos)
            counts[0] += 1
            func_typeidxs.append(ti)
        elif kind == 0x01:
            pos += 1  # reftype
            flags = buf[pos]
            pos += 1
            _, pos = read_uleb(buf, pos)
            if flags & 1:
                _, pos = read_uleb(buf, pos)
            counts[1] += 1
        elif kind == 0x02:
            flags = buf[pos]
            pos += 1
            _, pos = read_uleb(buf, pos)
            if flags & 1:
                _, pos = read_uleb(buf, pos)
            counts[2] += 1
        elif kind == 0x03:
            pos += 2  # valtype, mut
            counts[3] += 1
        else:
            raise ValueError(f"unknown import kind {kind}")
    return counts, func_typeidxs


def parse_function_section(buf, start, size):
    pos = start
    n, pos = read_uleb(buf, pos)
    out = []
    for _ in range(n):
        ti, pos = read_uleb(buf, pos)
        out.append(ti)
    return out


def parse_table_section(buf, start, size):
    pos = start
    n, pos = read_uleb(buf, pos)
    tables = []
    for _ in range(n):
        pos += 1  # reftype
        flags = buf[pos]
        pos += 1
        initial, pos = read_uleb(buf, pos)
        if flags & 1:
            mx, pos = read_uleb(buf, pos)
        else:
            mx = None
        tables.append((initial, mx))
    return tables


def parse_memory_section(buf, start, size):
    pos = start
    n, pos = read_uleb(buf, pos)
    mems = []
    for _ in range(n):
        flags = buf[pos]
        pos += 1
        initial, pos = read_uleb(buf, pos)
        if flags & 1:
            mx, pos = read_uleb(buf, pos)
        else:
            mx = None
        mems.append((initial, mx))
    return mems


def parse_global_section(buf, start, size):
    pos = start
    n, pos = read_uleb(buf, pos)
    return n


def parse_code_section(buf, start, size):
    pos = start
    nfuncs, pos = read_uleb(buf, pos)
    funcs = []
    for i in range(nfuncs):
        body_size, pos = read_uleb(buf, pos)
        body_start = pos
        body_end = body_start + body_size
        nlocals_groups, p = read_uleb(buf, body_start)
        local_count = 0
        for _ in range(nlocals_groups):
            cnt, p = read_uleb(buf, p)
            local_count += cnt
            p += 1  # valtype
        instr_start = p
        funcs.append((i, body_size, local_count, instr_start, body_end))
        pos = body_end
    return funcs


def func_stats(buf, instr_start, body_end):
    s = {
        "n_instr": 0,
        "blocks": 0,
        "loops": 0,
        "ifs": 0,
        "max_block_depth": 1,
        "calls": 0,
        "call_indirects": 0,
        "return_calls": 0,
        "return_call_indirects": 0,
        "br_ifs": 0,
        "br_tables": 0,
        "br_table_total_targets": 0,
        "max_br_table_targets_in_one_op": 0,
        "memory_ops": 0,
        "global_ops": 0,
        "table_ops": 0,
        "simd_ops": 0,
        "f64_ops": 0,
        "f32_ops": 0,
        "memcopy_ops": 0,
        "memfill_ops": 0,
        "select_t_ops": 0,
        "atomic_ops": 0,
    }
    pos = instr_start
    end = body_end
    depth = 1
    while pos < end:
        op = buf[pos]
        pos += 1
        s["n_instr"] += 1

        if op == 0x02 or op == 0x03 or op == 0x04:
            if op == 0x03:
                s["loops"] += 1
            if op == 0x04:
                s["ifs"] += 1
            s["blocks"] += 1
            depth += 1
            if depth > s["max_block_depth"]:
                s["max_block_depth"] = depth
            pos = skip_blocktype(buf, pos)
        elif op == 0x05:
            pass
        elif op == 0x0b:
            depth -= 1
        elif op == 0x0c:
            _, pos = read_uleb(buf, pos)
        elif op == 0x0d:
            s["br_ifs"] += 1
            _, pos = read_uleb(buf, pos)
        elif op == 0x0e:
            s["br_tables"] += 1
            ntargets, pos = read_uleb(buf, pos)
            n = ntargets + 1
            s["br_table_total_targets"] += n
            if n > s["max_br_table_targets_in_one_op"]:
                s["max_br_table_targets_in_one_op"] = n
            for _ in range(n):
                _, pos = read_uleb(buf, pos)
        elif op == 0x10:
            s["calls"] += 1
            _, pos = read_uleb(buf, pos)
        elif op == 0x11:
            s["call_indirects"] += 1
            _, pos = read_uleb(buf, pos)
            _, pos = read_uleb(buf, pos)
        elif op == 0x12:
            s["return_calls"] += 1
            _, pos = read_uleb(buf, pos)
        elif op == 0x13:
            s["return_call_indirects"] += 1
            _, pos = read_uleb(buf, pos)
            _, pos = read_uleb(buf, pos)
        elif op in (0x09, 0x0f):
            pass
        elif op in (0x00, 0x01):
            pass
        elif op in (0x1a, 0x1b):
            pass
        elif op == 0x1c:
            s["select_t_ops"] += 1
            n, pos = read_uleb(buf, pos)
            pos += n
        elif op in (0x20, 0x21, 0x22):
            _, pos = read_uleb(buf, pos)
        elif op in (0x23, 0x24):
            s["global_ops"] += 1
            _, pos = read_uleb(buf, pos)
        elif op in (0x25, 0x26):
            s["table_ops"] += 1
            _, pos = read_uleb(buf, pos)
        elif 0x28 <= op <= 0x3e:
            s["memory_ops"] += 1
            _, pos = read_uleb(buf, pos)
            _, pos = read_uleb(buf, pos)
        elif op == 0x3f or op == 0x40:
            pos += 1
        elif op == 0x41:
            _, pos = read_sleb(buf, pos)
        elif op == 0x42:
            _, pos = read_sleb(buf, pos)
        elif op == 0x43:
            pos += 4
        elif op == 0x44:
            pos += 8
        elif 0x99 <= op <= 0xa6:
            s["f64_ops"] += 1
        elif 0x8b <= op <= 0x98:
            s["f32_ops"] += 1
        elif 0x45 <= op <= 0xc4:
            pass
        elif op == 0xd0:
            pos += 1
        elif op == 0xd1:
            pass
        elif op == 0xd2:
            _, pos = read_uleb(buf, pos)
        elif op == 0xfc:
            sub, pos = read_uleb(buf, pos)
            if sub <= 7:
                pass
            elif sub == 8:
                _, pos = read_uleb(buf, pos)
                pos += 1
            elif sub == 9:
                _, pos = read_uleb(buf, pos)
            elif sub == 10:
                s["memcopy_ops"] += 1
                pos += 2
            elif sub == 11:
                s["memfill_ops"] += 1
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
                raise ValueError(f"unknown 0xfc subop {sub}")
        elif op == 0xfd:
            s["simd_ops"] += 1
            sub, pos = read_uleb(buf, pos)
            simd_table = {
                0x00: ("memarg",), 0x01: ("memarg",), 0x02: ("memarg",), 0x03: ("memarg",),
                0x04: ("memarg",), 0x05: ("memarg",), 0x06: ("memarg",), 0x07: ("memarg",),
                0x08: ("memarg",), 0x09: ("memarg",), 0x0a: ("memarg",), 0x0b: ("memarg",),
                0x0c: ("16b",),
                0x0d: ("16b",),
                0x54: ("memarg", "lane"), 0x55: ("memarg", "lane"),
                0x56: ("memarg", "lane"), 0x57: ("memarg", "lane"),
                0x58: ("memarg", "lane"), 0x59: ("memarg", "lane"),
                0x5a: ("memarg", "lane"), 0x5b: ("memarg", "lane"),
                0x5c: ("memarg",), 0x5d: ("memarg",),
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
        elif op == 0xfe:
            s["atomic_ops"] += 1
            sub, pos = read_uleb(buf, pos)
            if sub == 0x03:
                pos += 1
            else:
                _, pos = read_uleb(buf, pos)
                _, pos = read_uleb(buf, pos)
        else:
            raise ValueError(f"unknown opcode 0x{op:02x} at {pos-1}")
    return s


def scan_one(buf):
    types = []
    func_imports_typeidx = []
    n_imports_total = 0
    n_imported_funcs = 0
    n_imported_tables = 0
    n_imported_mems = 0
    n_imported_globals = 0
    module_func_typeidxs = []
    tables = []
    mems = []
    n_globals_module = 0
    code_secs = []

    for sid, start, size in iter_sections(buf):
        if sid == 1:
            types = parse_type_section(buf, start, size)
        elif sid == 2:
            counts, func_imports_typeidx = parse_import_section(buf, start, size)
            n_imported_funcs, n_imported_tables, n_imported_mems, n_imported_globals = counts
            n_imports_total = sum(counts)
        elif sid == 3:
            module_func_typeidxs = parse_function_section(buf, start, size)
        elif sid == 4:
            tables = parse_table_section(buf, start, size)
        elif sid == 5:
            mems = parse_memory_section(buf, start, size)
        elif sid == 6:
            n_globals_module = parse_global_section(buf, start, size)
        elif sid == 10:
            code_secs.append((start, size))

    if code_secs:
        code_start, code_size = code_secs[0]
        funcs_meta = parse_code_section(buf, code_start, code_size)
    else:
        funcs_meta = []

    n_module_funcs = len(funcs_meta)
    n_total_funcs = n_module_funcs + n_imported_funcs

    def params_for_typeidx(ti):
        if 0 <= ti < len(types) and types[ti] != (-1, -1):
            return types[ti][0]
        return 0

    module_params = [params_for_typeidx(ti) for ti in module_func_typeidxs]
    max_params_per_fn = max(module_params, default=0)
    total_params = sum(module_params)

    n_tables = len(tables) + n_imported_tables
    max_table_initial = max((t[0] for t in tables), default=0)

    initial_pages = mems[0][0] if mems else 0
    declared_max_pages = mems[0][1] if mems and mems[0][1] is not None else 0

    n_globals = n_globals_module + n_imported_globals

    max_body_size = 0
    total_body_size = 0
    max_locals_per_fn = 0
    total_locals = 0

    agg = Counter()
    max_per_fn = {}

    for fidx, body_size, local_count, instr_start, body_end in funcs_meta:
        if body_size > max_body_size:
            max_body_size = body_size
        total_body_size += body_size
        if local_count > max_locals_per_fn:
            max_locals_per_fn = local_count
        total_locals += local_count

        try:
            s = func_stats(buf, instr_start, body_end)
        except Exception:
            continue

        for k, v in s.items():
            agg[k] += v
            mk = "max_" + k
            if v > max_per_fn.get(mk, 0):
                max_per_fn[mk] = v

    return {
        "raw_size": len(buf),
        "n_types": len(types),
        "n_imports": n_imports_total,
        "n_imported_funcs": n_imported_funcs,
        "n_module_funcs": n_module_funcs,
        "n_total_funcs": n_total_funcs,
        "n_tables": n_tables,
        "max_table_initial": max_table_initial,
        "initial_memory_pages": initial_pages,
        "declared_max_memory_pages": declared_max_pages,
        "n_globals": n_globals,
        "max_body_size": max_body_size,
        "total_body_size": total_body_size,
        "max_locals_per_fn": max_locals_per_fn,
        "total_locals": total_locals,
        "max_params_per_fn": max_params_per_fn,
        "total_params": total_params,
        "max_block_depth": max_per_fn.get("max_max_block_depth", 1),
        "total_instr": agg["n_instr"],
        "total_blocks": agg["blocks"],
        "max_blocks_per_fn": max_per_fn.get("max_blocks", 0),
        "total_loops": agg["loops"],
        "total_ifs": agg["ifs"],
        "total_calls": agg["calls"],
        "max_calls_per_fn": max_per_fn.get("max_calls", 0),
        "total_call_indirects": agg["call_indirects"],
        "max_call_indirects_per_fn": max_per_fn.get("max_call_indirects", 0),
        "total_return_calls": agg["return_calls"],
        "total_return_call_indirects": agg["return_call_indirects"],
        "total_br_ifs": agg["br_ifs"],
        "max_br_ifs_per_fn": max_per_fn.get("max_br_ifs", 0),
        "total_br_tables": agg["br_tables"],
        "max_br_tables_per_fn": max_per_fn.get("max_br_tables", 0),
        "total_br_table_targets": agg["br_table_total_targets"],
        "max_br_table_targets_in_one_op": max_per_fn.get("max_max_br_table_targets_in_one_op", 0),
        "total_memory_ops": agg["memory_ops"],
        "max_memory_ops_per_fn": max_per_fn.get("max_memory_ops", 0),
        "total_global_ops": agg["global_ops"],
        "total_table_ops": agg["table_ops"],
        "total_simd_ops": agg["simd_ops"],
        "max_simd_ops_per_fn": max_per_fn.get("max_simd_ops", 0),
        "total_f64_ops": agg["f64_ops"],
        "max_f64_ops_per_fn": max_per_fn.get("max_f64_ops", 0),
        "total_f32_ops": agg["f32_ops"],
        "total_memcopy_ops": agg["memcopy_ops"],
        "total_memfill_ops": agg["memfill_ops"],
        "total_select_t_ops": agg["select_t_ops"],
        "total_atomic_ops": agg["atomic_ops"],
    }


def main():
    if len(sys.argv) < 2:
        print("usage: scan_all_metrics.py <wasm_dir_or_files...> [out.csv]", file=sys.stderr)
        sys.exit(1)

    args = sys.argv[1:]
    out_csv = Path("scan.csv")
    if args[-1].endswith(".csv"):
        out_csv = Path(args[-1])
        args = args[:-1]

    files = []
    for a in args:
        p = Path(a)
        if p.is_dir():
            files.extend(sorted(p.glob("*.wasm")))
        else:
            files.append(p)

    rows = []
    for i, f in enumerate(files):
        if i and i % 250 == 0:
            print(f"  scanned {i}/{len(files)}", file=sys.stderr)
        try:
            buf = f.read_bytes()
            r = scan_one(buf)
            if r is None:
                continue
            r["hash"] = f.stem
            rows.append(r)
        except Exception as e:
            print(f"skip {f.name}: {e}", file=sys.stderr)

    if not rows:
        print("no rows produced", file=sys.stderr)
        sys.exit(1)

    cols = ["hash"] + [k for k in rows[0].keys() if k != "hash"]
    with open(out_csv, "w", newline="") as fp:
        w = csv.DictWriter(fp, fieldnames=cols)
        w.writeheader()
        for r in rows:
            w.writerow(r)
    print(f"wrote {out_csv} ({len(rows)} rows)", file=sys.stderr)


if __name__ == "__main__":
    main()
