#!/usr/bin/env python3
"""Keep only the latest N GitHub Releases per firmware group (and remove old tags).

Usage:
  # Clean only one firmware group (used at the end of each firmware build workflow)
  python3 scripts/cleanup-releases.py --repo owner/repo --tag-prefix 360V6-IPQ60XX-6.12-WIFI --keep 3

  # Clean all firmware groups independently (used by Delete-Old-Workflows.yml)
  python3 scripts/cleanup-releases.py --repo owner/repo --all --keep 3
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from collections import defaultdict
from typing import Any

TIMESTAMP_TAG_RE = re.compile(r"^(.+)-(\d{8}-\d{6})$")
NEXT_LINK_RE = re.compile(r'<([^>]+)>;\s*rel="next"')


def extract_group(tag_name: str) -> str:
    """Map a release tag to its logical firmware/package retention group."""
    match = TIMESTAMP_TAG_RE.match(tag_name)
    if match:
        return match.group(1)
    if tag_name.startswith("daed_"):
        return "daed"
    return tag_name


def matches_prefix(tag_name: str, prefix: str) -> bool:
    """Return True if tag_name is the legacy prefix tag or `<prefix>-YYYYMMDD-HHMMSS`."""
    if tag_name == prefix:
        return True
    match = TIMESTAMP_TAG_RE.match(tag_name)
    return bool(match and match.group(1) == prefix)


def release_sort_key(release: dict[str, Any]) -> tuple[str, int]:
    """Sort key ordering releases from newest to oldest when reversed."""
    timestamp = release.get("published_at") or release.get("created_at") or ""
    return (timestamp, int(release.get("id", 0)))


def select_deletions(
    releases: list[dict[str, Any]],
    *,
    keep: int,
    tag_prefix: str | None = None,
) -> dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]]:
    """Group non-draft releases and split each group into (kept, to_delete)."""
    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for release in releases:
        if release.get("draft"):
            continue
        tag_name = str(release.get("tag_name") or "").strip()
        if not tag_name:
            continue
        if tag_prefix is not None:
            if not matches_prefix(tag_name, tag_prefix):
                continue
            group = tag_prefix
        else:
            group = extract_group(tag_name)
        grouped[group].append(release)

    plan: dict[str, tuple[list[dict[str, Any]], list[dict[str, Any]]]] = {}
    for group in sorted(grouped):
        ordered = sorted(grouped[group], key=release_sort_key, reverse=True)
        plan[group] = (ordered[:keep], ordered[keep:])
    return plan


def api_request(
    url: str,
    *,
    method: str = "GET",
    token: str | None = None,
) -> tuple[int, Any, dict[str, str]]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "openwrt-ci-cleanup-releases",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read().decode("utf-8")
            body = json.loads(raw) if raw else None
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, body, resp_headers
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw) if raw else None
        except json.JSONDecodeError:
            body = raw
        resp_headers = {k.lower(): v for k, v in err.headers.items()} if err.headers else {}
        return err.code, body, resp_headers


def list_releases(api_base: str, repo: str, token: str | None) -> list[dict[str, Any]]:
    releases: list[dict[str, Any]] = []
    next_url: str | None = f"{api_base.rstrip('/')}/repos/{repo}/releases?per_page=100"

    while next_url:
        status, body, headers = api_request(next_url, method="GET", token=token)
        if status != 200 or not isinstance(body, list):
            raise RuntimeError(f"Failed to list releases ({status}): {body}")
        releases.extend(body)
        link = headers.get("link", "")
        match = NEXT_LINK_RE.search(link)
        next_url = match.group(1) if match else None

    return releases


def delete_release_and_tag(
    api_base: str,
    repo: str,
    release: dict[str, Any],
    *,
    token: str,
    dry_run: bool,
) -> bool:
    release_id = release["id"]
    tag_name = str(release.get("tag_name") or "").strip()
    title = release.get("name") or tag_name
    published = release.get("published_at") or release.get("created_at") or "unknown"

    if dry_run:
        print(f"  [DRY-RUN] Would delete release id={release_id} tag={tag_name!r} title={title!r} published={published}")
        return True

    base = f"{api_base.rstrip('/')}/repos/{repo}"
    status, body, _ = api_request(f"{base}/releases/{release_id}", method="DELETE", token=token)
    if status not in (204, 404):
        print(
            f"  [ERROR] Failed to delete release id={release_id} tag={tag_name!r} ({status}): {body}",
            file=sys.stderr,
        )
        return False
    print(f"  [DELETED] release id={release_id} tag={tag_name!r} title={title!r} published={published}")

    if tag_name:
        encoded_tag = urllib.parse.quote(tag_name, safe="")
        tag_status, tag_body, _ = api_request(
            f"{base}/git/refs/tags/{encoded_tag}",
            method="DELETE",
            token=token,
        )
        if tag_status == 204:
            print(f"  [DELETED] tag {tag_name!r}")
        elif tag_status in (404, 422):
            print(f"  [INFO] tag {tag_name!r} already removed ({tag_status})")
        else:
            print(
                f"  [ERROR] Failed to delete tag {tag_name!r} ({tag_status}): {tag_body}",
                file=sys.stderr,
            )
            return False

    return True


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Retain the latest N GitHub Releases per firmware group.")
    parser.add_argument(
        "--repo",
        default=os.environ.get("GITHUB_REPOSITORY", ""),
        help="GitHub repository in owner/repo format (defaults to $GITHUB_REPOSITORY).",
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--tag-prefix",
        help="Clean only releases belonging to this FIRMWARE_TAG.",
    )
    mode.add_argument(
        "--all",
        action="store_true",
        help="Clean all release groups independently.",
    )
    parser.add_argument(
        "--keep",
        type=int,
        default=3,
        help="Number of newest releases to keep per group (default: 3).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned deletions without modifying GitHub.",
    )
    args = parser.parse_args(argv)
    if not args.repo or "/" not in args.repo:
        parser.error("--repo must be provided in owner/repo format (or set GITHUB_REPOSITORY)")
    if args.keep < 1:
        parser.error("--keep must be at least 1")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not args.dry_run and not token:
        print("Error: GITHUB_TOKEN or GH_TOKEN must be set when not in --dry-run mode.", file=sys.stderr)
        return 1

    api_base = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    releases = list_releases(api_base, args.repo, token)
    plan = select_deletions(
        releases,
        keep=args.keep,
        tag_prefix=None if args.all else args.tag_prefix,
    )

    if not plan:
        target = "all groups" if args.all else f"prefix {args.tag_prefix!r}"
        print(f"No matching releases found for {target}.")
        return 0

    total_kept = 0
    total_deleted = 0
    failures = 0

    for group, (kept, to_delete) in plan.items():
        total_kept += len(kept)
        print(f"Group {group!r}: total={len(kept) + len(to_delete)}, keep={len(kept)}, delete={len(to_delete)}")
        for rel in kept:
            published = rel.get("published_at") or rel.get("created_at") or "unknown"
            print(f"  [KEEP]    tag={rel.get('tag_name')!r} title={rel.get('name')!r} published={published}")
        for rel in to_delete:
            ok = delete_release_and_tag(
                api_base,
                args.repo,
                rel,
                token=token or "",
                dry_run=args.dry_run,
            )
            if ok:
                total_deleted += 1
            else:
                failures += 1

    action_word = "would delete" if args.dry_run else "deleted"
    print(f"Summary: kept={total_kept}, {action_word}={total_deleted}, failures={failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
