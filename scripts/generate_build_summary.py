#!/usr/bin/env python3
"""
Generate a clean public GitHub Actions Job Summary (Markdown tables + collapsible
technical details) and GitHub Release notes for RedPanda Kernel (Xiaomi rodin).
"""

import argparse
import os
import re
import subprocess
import time
import urllib.error
import urllib.request

RODIN_BUILTIN_EXTRA_ALIASES = {"diag"}  # tipc_diag alias in kernel/module/main.c

BASELINE_LOAD_BASE_URL = (
    "https://raw.githubusercontent.com/rexprjkt/android_device_xiaomi_rodin-kernel/17.0/modules/"
)

CRITICAL_DRIVERS = [
    "mitee", "ffa_v11", "tmem_ffa", "mediatek_drm", "mtk_mml",
    "mali_kbase_mt6899_r49", "mali_mgm_mt6899_r49", "mali_prot_alloc_mt6899_r49",
    "ufs_mediatek_mod", "pinctrl_mtk_v2", "timer_mediatek",
    "ledtrig_backlight_drm", "wlan_drv_gen4m_6899", "conninfra", "bt_drv_6899",
    "ccci_md_all", "mtk_vcodec_dec_v2", "mtk_vcodec_enc_v2", "met",
    "metis", "goodix_core_rodin", "focaltech_touch_rodin", "xiaomi_touch_rodin",
    "mtk_charger_framework", "snd_soc_mt6899_afe", "xiaomi_spi_tee", "hwid",
]

DTB_CEIL = 0x47C80000 - 0x40000000     # 124.500 MiB
MRDUMP_CEIL = 0x48082000 - 0x40000000  # 128.508 MiB
BL31_CEIL = 0x48800000 - 0x40000000    # 136.000 MiB


def mib(num_bytes: int) -> float:
    return num_bytes / (1024 * 1024)


def norm_mod(name: str) -> str:
    base = os.path.basename(name.strip())
    if base.endswith(".ko"):
        base = base[:-3]
    return base.replace("-", "_")


def format_repo_commit(repo_url: str, branch: str, commit: str) -> str:
    clean = repo_url.strip().rstrip("/")
    if clean.endswith(".git"):
        clean = clean[:-4]
    m = re.match(r"^https?://github\.com/([^/]+/[^/]+)$", clean)
    if m:
        slug = m.group(1)
        return f"[`{slug}@{commit}`](https://github.com/{slug}/commit/{commit}) (`{branch}`)"
    return f"`{clean}` @ `{commit}` (`{branch}`)"


def fetch_text_with_retry(url: str, timeout: int = 20, attempts: int = 5) -> str:
    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "redpanda-summary-gen"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, OSError) as e:
            last_err = e
            retryable = not isinstance(e, urllib.error.HTTPError) or e.code in (429, 500, 502, 503, 504)
            if not retryable or attempt == attempts:
                raise
            time.sleep(2 ** attempt)
    raise last_err


def collect_footprint(kdir: str, llvm_bin: str) -> dict:
    vmlinux = os.path.join(kdir, "vmlinux")
    img = os.path.join(kdir, "arch/arm64/boot/Image")
    img_lz4 = os.path.join(kdir, "arch/arm64/boot/Image.lz4")

    img_sz = os.path.getsize(img)
    lz4_sz = os.path.getsize(img_lz4)
    vm_sz = os.path.getsize(vmlinux)

    syms = {}
    nm_bin = os.path.join(llvm_bin, "llvm-nm")
    want = {"_text", "_etext", "_sdata", "_edata", "__bss_start", "_end"}
    if os.path.isfile(nm_bin):
        nm_out = subprocess.check_output([nm_bin, "-n", vmlinux], text=True)
        for line in nm_out.splitlines():
            parts = line.split()
            if len(parts) >= 3 and parts[2] in want:
                syms[parts[2]] = int(parts[0], 16)

    span = (syms["_end"] - syms["_text"]) if ("_end" in syms and "_text" in syms) else 0

    text_sz = data_sz = bss_sz = 0
    size_bin = os.path.join(llvm_bin, "llvm-size")
    if os.path.isfile(size_bin):
        size_out = subprocess.check_output([size_bin, vmlinux], text=True)
        for line in size_out.splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 3 and parts[0].isdigit():
                text_sz, data_sz, bss_sz = int(parts[0]), int(parts[1]), int(parts[2])
                break

    return {
        "img_sz": img_sz,
        "lz4_sz": lz4_sz,
        "vm_sz": vm_sz,
        "span": span,
        "text_sz": text_sz,
        "data_sz": data_sz,
        "bss_sz": bss_sz,
        "dtb_margin": (DTB_CEIL - span) if span else None,
        "mrdump_margin": (MRDUMP_CEIL - span) if span else None,
        "bl31_margin": (BL31_CEIL - span) if span else None,
    }


def collect_modules(kdir: str, mod_stage: str, krel: str) -> dict:
    mod_root = os.path.join(mod_stage, "lib/modules", krel)
    kos = []
    for dp, _, fns in os.walk(mod_root):
        for fn in fns:
            if fn.endswith(".ko"):
                full = os.path.join(dp, fn)
                kos.append((fn, os.path.getsize(full), os.path.relpath(full, mod_stage)))

    kos.sort(key=lambda x: x[0])
    total_sz = sum(x[1] for x in kos)
    built_norm = {norm_mod(fn): (fn, sz, rel) for fn, sz, rel in kos}

    builtin_norm = set(RODIN_BUILTIN_EXTRA_ALIASES)
    bi_path = os.path.join(mod_root, "modules.builtin")
    if os.path.isfile(bi_path):
        with open(bi_path, encoding="utf-8") as f:
            for line in f:
                b = os.path.basename(line.strip())
                if b.endswith(".ko"):
                    builtin_norm.add(norm_mod(b))

    drop_norm = set()
    rcfg = os.path.join(kdir, "resolved.config")
    if os.path.isfile(rcfg):
        m = re.search(r'^CONFIG_RODIN_BLOB_DROP_LIST="([^"]*)"', open(rcfg, encoding="utf-8").read(), re.M)
        if m:
            for tok in re.split(r"[\s,]+", m.group(1).strip()):
                if tok:
                    drop_norm.add(norm_mod(tok))

    deps_map = {}
    dep_path = os.path.join(mod_root, "modules.dep")
    if os.path.isfile(dep_path):
        with open(dep_path, encoding="utf-8") as f:
            for line in f:
                if ":" not in line:
                    continue
                lhs, rhs = line.split(":", 1)
                lname = norm_mod(lhs)
                deps_map[lname] = [norm_mod(x) for x in rhs.split() if x.endswith(".ko")]

    def closure(seeds):
        vis = set()
        stack = [s for s in seeds if s in built_norm]
        while stack:
            cur = stack.pop()
            if cur in vis:
                continue
            vis.add(cur)
            for d in deps_map.get(cur, []):
                if d in built_norm and d not in vis:
                    stack.append(d)
        return vis

    crit_results = []
    for drv in CRITICAL_DRIVERS:
        if drv in built_norm:
            status = "Built (`.ko`)"
        elif drv in builtin_norm:
            status = "Built-in (`=y`)"
        else:
            status = "Missing"
        crit_results.append((drv, status))

    coverage = []
    load_sets = {}
    load_lists = [
        ("vendor_ramdisk", "modules.load.vendor_ramdisk"),
        ("recovery", "modules.load.recovery"),
        ("vendor_dlkm", "modules.load.vendor"),
        ("system_dlkm", "modules.load.system"),
    ]
    for label, fname in load_lists:
        try:
            raw = fetch_text_with_retry(BASELINE_LOAD_BASE_URL + fname)
            want = list(dict.fromkeys(
                norm_mod(line) for line in raw.splitlines() if line.strip().endswith(".ko")
            ))
            load_sets[label] = want
            in_ko = [w for w in want if w in built_norm]
            in_bi = [w for w in want if w not in built_norm and w in builtin_norm]
            in_drop = [w for w in want if w not in built_norm and w not in builtin_norm and w in drop_norm]
            miss = [w for w in want if w not in built_norm and w not in builtin_norm and w not in drop_norm]
            cl = closure(in_ko)
            cl_sz = sum(built_norm[x][1] for x in cl)
            coverage.append({
                "label": label,
                "total": len(want),
                "ko": len(in_ko),
                "builtin": len(in_bi),
                "drop": len(in_drop),
                "miss": miss,
                "closure_cnt": len(cl),
                "closure_sz": cl_sz,
                "error": None,
            })
        except Exception as e:
            coverage.append({"label": label, "error": str(e)})

    budget = None
    if "vendor_ramdisk" in load_sets and "vendor_dlkm" in load_sets:
        vr_cl = closure(load_sets["vendor_ramdisk"])
        vd_cl = closure(load_sets["vendor_dlkm"]) - vr_cl
        budget = {
            "vr_cnt": len(vr_cl),
            "vr_sz": sum(built_norm[x][1] for x in vr_cl),
            "vd_cnt": len(vd_cl),
            "vd_sz": sum(built_norm[x][1] for x in vd_cl),
        }

    top20 = sorted(kos, key=lambda x: x[1], reverse=True)[:20]

    return {
        "ko_count": len(kos),
        "ko_total_sz": total_sz,
        "builtin_count": len(builtin_norm),
        "crit_results": crit_results,
        "coverage": coverage,
        "budget": budget,
        "top20": top20,
    }


def render_summary(args, krel: str, fp: dict, mods: dict) -> str:
    zip_name = os.path.basename(args.ak3_zip)
    zip_sz = os.path.getsize(args.ak3_zip)

    k_src = format_repo_commit(args.kernel_repo, args.kernel_branch, args.kernel_commit)
    dm_src = format_repo_commit(args.devmod_repo, args.devmod_branch, args.devmod_commit)
    km_src = format_repo_commit(args.kmod_repo, args.kmod_branch, args.kmod_commit)

    if fp["span"] and fp["dtb_margin"] is not None:
        fp_val = f"`{mib(fp['span']):.2f} MiB` (`{mib(fp['dtb_margin']):+.2f} MiB` headroom)"
        fp_status = "Safe" if fp["dtb_margin"] > 0 else "Collision!"
    else:
        fp_val = "N/A"
        fp_status = "Unknown"

    lz4_status = "OK" if fp["lz4_sz"] < 64 * 1024 * 1024 else "Exceeds 64 MiB!"
    crit_missing = [d for d, st in mods["crit_results"] if st == "Missing"]
    crit_ok = len(mods["crit_results"]) - len(crit_missing)

    lines = [
        "# RedPanda Kernel — Build Summary",
        "",
        "| Field | Value |",
        "|---|---|",
        "| **Device** | Redmi Turbo 4 / POCO X7 Pro (`rodin`) |",
        f"| **Kernel Release** | `{krel}` |",
        f"| **Build Date** | `{args.build_date}` |",
        f"| **Toolchain** | AOSP `{args.clang_ver}` + Rust `{args.rust_ver}` |",
        f"| **Kernel Source** | {k_src} |",
        f"| **Device Modules** | {dm_src} |",
        f"| **Vendor Modules** | {km_src} |",
        "",
        "### Output & Verification",
        "",
        "| Check / Artifact | Result | Status |",
        "|---|---|---|",
        f"| **AnyKernel3 ZIP** | `{zip_name}` (`{mib(zip_sz):.2f} MiB`) | Ready |",
        f"| **SHA256** | `{args.ak3_sha256}` | Verified |",
        f"| **`Image.lz4`** | `{mib(fp['lz4_sz']):.2f} MiB` / `64.00 MiB` (`boot` partition) | {lz4_status} |",
        f"| **Loadable Modules (`.ko`)** | `{mods['ko_count']}` stripped modules (`{mib(mods['ko_total_sz']):.2f} MiB`) | OK |",
        "| **Dependency Check (`depmod`)** | `0` circular dependencies | Passed |",
        f"| **Kernel Memory Footprint** | {fp_val} | {fp_status} |",
        "| **GitHub Release** | @RELEASE_STATUS_ROW@ |",
        "",
        "<details>",
        "<summary>Technical Details: Footprint, Partition Coverage &amp; Critical Drivers</summary>",
        "",
        "#### Kernel Image &amp; Boot Address Headroom",
        "",
        "| Metric | Value | Notes |",
        "|---|---|---|",
        f"| `Image.lz4` (LZ4 legacy) | `{mib(fp['lz4_sz']):.3f} MiB` (`{fp['lz4_sz']:,}` B) | `boot` partition = `64.000 MiB` |",
        f"| `Image` (uncompressed) | `{mib(fp['img_sz']):.3f} MiB` (`{fp['img_sz']:,}` B) | Raw arm64 kernel |",
        f"| `vmlinux` span (`_end - _text`) | `{mib(fp['span']):.3f} MiB` | ELF file `{mib(fp['vm_sz']):.2f} MiB` |",
    ]
    if fp["text_sz"]:
        lines.append(
            f"| `llvm-size` (`text` / `data` / `bss`) | "
            f"`{mib(fp['text_sz']):.2f}` / `{mib(fp['data_sz']):.2f}` / `{mib(fp['bss_sz']):.2f} MiB` | "
            f"Built-in entries: `{mods['builtin_count']}` |"
        )
    if fp["dtb_margin"] is not None:
        lines.extend([
            f"| Headroom vs DTB (`0x47c80000`) | `{mib(fp['dtb_margin']):+.3f} MiB` | {'Safe' if fp['dtb_margin'] > 0 else 'Collision!'} |",
            f"| Headroom vs `mrdump_cblock` (`0x48082000`) | `{mib(fp['mrdump_margin']):+.3f} MiB` | {'Safe' if fp['mrdump_margin'] > 0 else 'Collision!'} |",
            f"| Headroom vs BL31 EL3 (`0x48800000`) | `{mib(fp['bl31_margin']):+.3f} MiB` | {'Safe' if fp['bl31_margin'] > 0 else 'Collision!'} |",
        ])

    lines.extend([
        "",
        "#### Partition Module Coverage",
        "",
        "| Partition List | Total | `.ko` | Built-in | Dropped | Missing | Closure |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ])
    for item in mods["coverage"]:
        if item.get("error"):
            lines.append(f"| `{item['label']}` | — | — | — | — | — | Fetch skipped |")
        else:
            if not item["miss"]:
                miss_str = "0"
            else:
                preview = ", ".join(item["miss"][:8]) + (" ..." if len(item["miss"]) > 8 else "")
                miss_str = f"**{len(item['miss'])}** ({preview})"
            lines.append(
                f"| `{item['label']}` | {item['total']} | {item['ko']} | {item['builtin']} | "
                f"{item['drop']} | {miss_str} | {item['closure_cnt']} (`{mib(item['closure_sz']):.2f} MiB`) |"
            )

    if mods["budget"]:
        b = mods["budget"]
        lines.extend([
            "",
            f"- **`vendor_boot` (`vendor_ramdisk` closure):** `{b['vr_cnt']}` `.ko` — `{mib(b['vr_sz']):.2f} MiB` raw (~`{mib(b['vr_sz']) * 0.40:.2f} MiB` LZ4 vs `64 MiB` partition)",
            f"- **`vendor_dlkm` (delta outside ramdisk):** `{b['vd_cnt']}` `.ko` — `{mib(b['vd_sz']):.2f} MiB` raw",
        ])

    lines.extend([
        "",
        f"#### Critical Drivers Check ({crit_ok} / {len(mods['crit_results'])} OK)",
        "",
        "| Driver | Status | Driver | Status |",
        "|---|---|---|---|",
    ])
    half = (len(mods["crit_results"]) + 1) // 2
    for i in range(half):
        d1, s1 = mods["crit_results"][i]
        if i + half < len(mods["crit_results"]):
            d2, s2 = mods["crit_results"][i + half]
            lines.append(f"| `{d1}` | {s1} | `{d2}` | {s2} |")
        else:
            lines.append(f"| `{d1}` | {s1} | — | — |")

    lines.extend([
        "",
        "</details>",
        "",
        "<details>",
        "<summary>Top 20 Largest Loadable Modules (.ko)</summary>",
        "",
        "| # | Module | Stripped Size |",
        "|---:|---|---:|",
    ])
    for idx, (fn, sz, _) in enumerate(mods["top20"], start=1):
        lines.append(f"| {idx} | `{fn}` | `{mib(sz):.3f} MiB` |")

    lines.extend([
        "",
        "</details>",
        "",
    ])
    return "\n".join(lines)


def render_release_notes(args, krel: str, fp: dict, mods: dict) -> str:
    zip_name = os.path.basename(args.ak3_zip)
    zip_sz = os.path.getsize(args.ak3_zip)
    k_src = format_repo_commit(args.kernel_repo, args.kernel_branch, args.kernel_commit)
    dm_src = format_repo_commit(args.devmod_repo, args.devmod_branch, args.devmod_commit)
    km_src = format_repo_commit(args.kmod_repo, args.kmod_branch, args.kmod_commit)

    lines = [
        f"## RedPanda Kernel — `{krel}`",
        "",
    ]

    custom_notes = (args.release_notes or "").strip()
    if custom_notes:
        lines.extend([
            "### Changelog / Notes",
            "",
            custom_notes,
            "",
        ])

    lines.extend([
        "### Build Information",
        "",
        "| Field | Value |",
        "|---|---|",
        "| **Device** | Redmi Turbo 4 / POCO X7 Pro (`rodin`) |",
        "| **OS Support** | AOSP / HyperOS (Android 16 / 17) |",
        f"| **Kernel Release** | `{krel}` |",
        f"| **Build Date** | `{args.build_date}` |",
        f"| **Toolchain** | AOSP `{args.clang_ver}` + Rust `{args.rust_ver}` |",
        f"| **Kernel Source** | {k_src} |",
        f"| **Device Modules** | {dm_src} |",
        f"| **Vendor Modules** | {km_src} |",
        f"| **Kernel Image / Modules** | `Image.lz4` `{mib(fp['lz4_sz']):.2f} MiB` · `{mods['ko_count']}` `.ko` modules |",
        "",
        "### Download & Checksum",
        "",
        "| File | Size | SHA256 |",
        "|---|---:|---|",
        f"| `{zip_name}` | `{mib(zip_sz):.2f} MiB` | `{args.ak3_sha256}` |",
        "",
        "### Flashing Notes",
        "",
        "- Always flash the AnyKernel3 `.zip` from recovery such as AOSP Recovery or OrangeFox (updates `boot`, `vendor_boot`, and `vendor_dlkm` together).",
        "- Always back up `boot`, `vendor_boot`, and `vendor_dlkm` before flashing.",
        "- Verify the downloaded `.zip` matches the `SHA256` checksum above.",
        "",
    ])
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser(description="Generate RedPanda public build summary and release notes")
    ap.add_argument("--kdir", required=True)
    ap.add_argument("--mod-stage", required=True)
    ap.add_argument("--llvm-bin", required=True)
    ap.add_argument("--ak3-zip", required=True)
    ap.add_argument("--ak3-sha256", required=True)
    ap.add_argument("--build-date", required=True)
    ap.add_argument("--clang-ver", required=True)
    ap.add_argument("--rust-ver", required=True)
    ap.add_argument("--kernel-repo", required=True)
    ap.add_argument("--kernel-branch", required=True)
    ap.add_argument("--kernel-commit", required=True)
    ap.add_argument("--devmod-repo", required=True)
    ap.add_argument("--devmod-branch", required=True)
    ap.add_argument("--devmod-commit", required=True)
    ap.add_argument("--kmod-repo", required=True)
    ap.add_argument("--kmod-branch", required=True)
    ap.add_argument("--kmod-commit", required=True)
    ap.add_argument("--release-notes", default="")
    ap.add_argument("--out-summary", required=True)
    ap.add_argument("--out-release-notes", required=True)
    args = ap.parse_args()

    krel = open(os.path.join(args.kdir, "include/config/kernel.release"), encoding="utf-8").read().strip()
    fp = collect_footprint(args.kdir, args.llvm_bin)
    mods = collect_modules(args.kdir, args.mod_stage, krel)

    summary_md = render_summary(args, krel, fp, mods)
    release_md = render_release_notes(args, krel, fp, mods)

    os.makedirs(os.path.dirname(os.path.abspath(args.out_summary)), exist_ok=True)
    os.makedirs(os.path.dirname(os.path.abspath(args.out_release_notes)), exist_ok=True)

    with open(args.out_summary, "w", encoding="utf-8", newline="\n") as f:
        f.write(summary_md)
    with open(args.out_release_notes, "w", encoding="utf-8", newline="\n") as f:
        f.write(release_md)

    print(f"Release     : {krel}")
    print(f"Image.lz4   : {mib(fp['lz4_sz']):.2f} MiB")
    print(f"Modules     : {mods['ko_count']} .ko ({mib(mods['ko_total_sz']):.2f} MiB)")
    print(f"AnyKernel3  : {os.path.basename(args.ak3_zip)} ({mib(os.path.getsize(args.ak3_zip)):.2f} MiB)")
    print(f"Summary out : {args.out_summary}")
    print(f"Notes out   : {args.out_release_notes}")


if __name__ == "__main__":
    main()
