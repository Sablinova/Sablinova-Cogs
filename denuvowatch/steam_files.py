"""Presentation for DenuvoWatch's file changelists.

The diffing itself happens in the Node sidecar (it holds the Steam connection,
the depot keys and the manifest decoder). What arrives here is already in the
shape below; this module turns it into the embed fields and the text changelist
attached to each build update.

A diff, per depot:

    {"depot_id": "2347770", "old_manifest": "...", "new_manifest": "...",
     "added":   [{"path": ..., "size": ...}],
     "removed": [{"path": ..., "size": ...}],
     "changed": [{"path": ..., "old_size": ..., "size": ...}],
     "unchanged": 1180, "size_delta": ..., "decrypted": True}

When no depot key is known, paths read `<encrypted:ab12cd34>` and `decrypted`
is False - counts and sizes are still correct.
"""

from __future__ import annotations

import re
import time

# ─── tuning ────────────────────────────────────────────────────────────────
MAX_DIFF_DEPOTS = 6           # biggest changed depots to diff per update
EMBED_FILE_LIMIT = 60         # lines of changed files shown in the embed
MAX_ATTACHMENT_BYTES = 1_500_000

# ─── formatting ────────────────────────────────────────────────────────────
def format_size(size_bytes: int) -> str:
    """Binary units, labelled the way SteamDB labels them (KB / MB / GB)."""
    n = abs(size_bytes)
    if n >= 1_073_741_824:
        return f"{size_bytes / 1_073_741_824:.2f} GB"
    if n >= 1_048_576:
        return f"{size_bytes / 1_048_576:.2f} MB"
    if n >= 1_024:
        return f"{size_bytes / 1_024:.2f} KB"
    return f"{size_bytes} B"


def format_delta(size_bytes: int) -> str:
    """Signed size change, e.g. `+3.00 KB` or `-284 B`. Empty when unchanged."""
    if not size_bytes:
        return ""
    return ("+" if size_bytes > 0 else "-") + format_size(abs(size_bytes))


def shorten_path(path: str, max_len: int = 44) -> str:
    """Trim in the middle, always keeping the file name."""
    if len(path) <= max_len:
        return path
    name = re.split(r"[\\/]", path)[-1]
    if len(name) >= max_len - 1:
        return "\u2026" + name[-(max_len - 1):]
    head = path[: max_len - len(name) - 2]
    return f"{head}\u2026/{name}"


# ─── presentation ──────────────────────────────────────────────────────────
def changed_size_text(f: dict) -> str:
    """Signed size change for a modified file, blank when the size is the same."""
    return format_delta(f["size"] - f["old_size"])


def summarize_diff(diff: dict, limit: int = 15, max_path: int = 44) -> list[str]:
    """Compact one-line-per-file summary, newest/biggest first."""
    lines: list[str] = []

    def room() -> int:
        return max(0, limit - len(lines))

    for f in diff.get("added", [])[:room()]:
        lines.append(f"+ {shorten_path(f['path'], max_path)}  {format_size(f['size'])}")
    for f in diff.get("removed", [])[:room()]:
        lines.append(f"- {shorten_path(f['path'], max_path)}  {format_size(f['size'])}")
    for f in diff.get("changed", [])[:room()]:
        lines.append(f"~ {shorten_path(f['path'], max_path)}  {changed_size_text(f)}")

    total = (
        len(diff.get("added", []))
        + len(diff.get("removed", []))
        + len(diff.get("changed", []))
    )
    if total > len(lines):
        lines.append(f"\u2026 and {total - len(lines)} more")
    return lines


def depot_summary_lines(diffs: list[dict]) -> list[str]:
    lines = []
    for d in diffs:
        if d.get("error"):
            lines.append(f"Depot `{d['depot_id']}`: diff failed ({d['error'][:60]})")
            continue
        n_add, n_rem, n_chg = len(d["added"]), len(d["removed"]), len(d["changed"])
        lines.append(
            f"Depot `{d['depot_id']}`: +{n_add} added, "
            f"-{n_rem} removed, ~{n_chg} modified "
            f"({format_size(d['size_delta'])})"
        )
    return lines


def changed_files_blocks(diffs: list[dict], max_blocks: int = 2) -> tuple[list[str], bool]:
    """Code blocks of changed files for embed fields, plus a truncation flag."""
    lines: list[str] = []
    multi = len([d for d in diffs if not d.get("error")]) > 1
    for d in diffs:
        summary = summarize_diff(d, limit=EMBED_FILE_LIMIT, max_path=32)
        if not summary:
            continue
        # Keep every file line starting with + / - / ~ so Discord's `diff`
        # highlighting colours them; the depot gets its own header line.
        if multi:
            lines.append(f"depot {d['depot_id']}")
        lines.extend(summary)

    blocks: list[str] = []
    current = ""
    used = 0
    for line in lines:
        if len(current) + len(line) + 1 > 960:
            blocks.append(current.rstrip())
            current = ""
            if len(blocks) == max_blocks:
                break
        current += line + "\n"
        used += 1
    if current and len(blocks) < max_blocks:
        blocks.append(current.rstrip())
        used = len(lines)
    return blocks, used < len(lines)

def files_fit_in_embed(diffs: list[dict]) -> bool:
    """True when every changed file can be listed in the embed without cutting anything."""
    for d in diffs:
        total = (
            len(d.get("added", []))
            + len(d.get("removed", []))
            + len(d.get("changed", []))
        )
        if total > EMBED_FILE_LIMIT:
            return False
    _, truncated = changed_files_blocks(diffs)
    return not truncated


def _depot_rows(diff: dict) -> list[tuple[str, str, str]]:
    """(action, path, signed size change) sorted by path.

    Path order rather than size order, so the list reads like a file tree and
    two builds can be eyeballed side by side - the way SteamDB lists them.
    """
    rows = []
    for f in diff.get("added", []):
        rows.append(("Added", f["path"], format_delta(f["size"])))
    for f in diff.get("removed", []):
        rows.append(("Removed", f["path"], format_delta(-f["size"])))
    for f in diff.get("changed", []):
        rows.append(("Modified", f["path"], format_delta(f["size"] - f["old_size"])))
    rows.sort(key=lambda r: r[1].lower())
    return rows


def depot_block(diff: dict, width: int = 78) -> list[str]:
    """One depot's section: header, every changed file, manifest id change."""
    n_add = len(diff.get("added", []))
    n_rem = len(diff.get("removed", []))
    n_chg = len(diff.get("changed", []))
    counts = f"+{n_add}  -{n_rem}  ~{n_chg}"
    title = f"Depot {diff.get('depot_id')}"
    lines = ["=" * width, f"{title}{counts.rjust(width - len(title))}", "=" * width]

    if diff.get("error"):
        lines.append(f"  Could not read this depot: {diff['error']}")
        return lines

    rows = _depot_rows(diff)
    if not rows:
        lines.append("  No file changes.")
    else:
        pad = min(max(len(r[1]) for r in rows), 56)
        for action, path, delta in rows:
            lines.append(f"  {action:<9}{path:<{pad}}  {delta:>12}".rstrip())

    old_gid, new_gid = diff.get("old_manifest"), diff.get("new_manifest")
    if old_gid and new_gid:
        lines.append(f"  Manifest ID changed - {old_gid} > {new_gid}")
    lines.append(
        f"  Depot total: {format_delta(diff.get('size_delta', 0)) or 'no size change'}"
    )
    return lines


def diff_to_text(diff: dict, header: str = "") -> str:
    """One depot as plain text (kept for callers that want a single depot)."""
    lines = [header, ""] if header else []
    lines += depot_block(diff)
    return "\n".join(lines)


def changelist_text(appid, build_id, previous_build_id, diffs: list[dict], app_name: str = "") -> str:
    """The whole update as plain text: every changed file, grouped by depot."""
    width = 78
    label = f"{app_name} ({appid})" if app_name else str(appid)
    totals = {
        "added": sum(len(d.get("added", [])) for d in diffs),
        "removed": sum(len(d.get("removed", [])) for d in diffs),
        "changed": sum(len(d.get("changed", [])) for d in diffs),
    }
    on_disk = sum(d.get("size_delta", 0) for d in diffs)

    lines = [
        "CHANGED FILES IN THIS UPDATE",
        "=" * width,
        label,
        f"Build {previous_build_id} > {build_id}",
        time.strftime("Generated %Y-%m-%d %H:%M:%S UTC", time.gmtime()),
        "",
        f"{totals['added']} added, {totals['removed']} removed, "
        f"{totals['changed']} modified across {len(diffs)} depot(s)",
        f"Total size change: {format_delta(on_disk) or 'none'}",
        "",
    ]
    if any(d.get("decrypted") is False and not d.get("error") for d in diffs):
        lines += [
            "Note: some file names are encrypted - no depot key is known for that",
            "depot, so those files are listed by their name hash.",
            "",
        ]
    for d in diffs:
        lines += depot_block(d, width)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def changelist_attachments(appid, build_id, diffs: list[dict], app_name: str = "", previous_build_id="") -> list[tuple[str, bytes]]:
    """One `(filename, bytes)` text file covering the whole update.

    A single file rather than one per depot: it matches how SteamDB presents an
    update, and Discord shows the first attachment inline.
    """
    if not diffs or not any(
        d.get("added") or d.get("removed") or d.get("changed") for d in diffs
    ):
        return []
    text = changelist_text(appid, build_id, previous_build_id or "?", diffs, app_name)
    data = text.encode("utf-8")
    if len(data) > MAX_ATTACHMENT_BYTES:
        data = data[:MAX_ATTACHMENT_BYTES] + b"\n... truncated\n"
    return [(f"changelist-{appid}-{build_id}.txt", data)]
