"""Local-only inventory and explicit installation of a reviewed public revision."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from urllib.parse import quote


def roots(scope):
    base = Path.cwd() if scope == "project" else Path.home()
    return {
        "codex": base / ".agents" / "skills",
        "claude-code": base / ".claude" / "skills",
        "codex-legacy": (
            base / ".codex"
            if scope == "project"
            else Path(os.getenv("CODEX_HOME") or base / ".codex")
        )
        / "skills",
    }


def inventory(query=""):
    found = []
    for scope in ("project", "global"):
        for agent, root in roots(scope).items():
            for path in sorted(root.glob("*/SKILL.md")):
                if path.parent.name.startswith(".") or not path.is_file():
                    continue
                try:
                    with path.open("rb") as f:
                        front = f.read(8192).decode("utf-8", "replace").split("\n---", 1)[0]
                except OSError:
                    continue

                def field(k, text=front):
                    match = re.search("^" + k + r":[ \t]*(.+)$", text, re.M)
                    return match[1].strip().strip("\"'")[:400] if match else ""

                name = field("name") or path.parent.name
                description = field("description")
                if query.casefold() in (name + " " + description).casefold():
                    found.append(
                        dict(
                            name=name,
                            description=description,
                            scope=scope,
                            location=agent,
                            path=str(path),
                        )
                    )
    return found


class RejectRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def download(url, limit):
    # Use a separate opener for public GitHub. Never send gateway credentials.
    opener = urllib.request.build_opener(RejectRedirect())
    try:
        with opener.open(url, timeout=15) as response:
            data = response.read(limit + 1)
    except (OSError, urllib.error.URLError) as exc:
        raise SystemExit("Public GitHub file unavailable or rate limited") from exc
    if len(data) > limit:
        raise SystemExit("Public file exceeds installation limit")
    return data


def safe_part(part):
    return (
        part not in {"", ".", ".."}
        and len(part) <= 150
        and not part.startswith(".")
        and not part.endswith((" ", "."))
        and not re.search(r'[<>:"/\\|?*\x00-\x1f]', part)
        and not re.fullmatch(r"(?i:con|prn|aux|nul|com[0-9]|lpt[0-9])", part.split(".")[0])
    )


def files_for(tree, path):
    if tree.get("truncated") or not isinstance(tree.get("tree"), list):
        raise SystemExit("Incomplete GitHub file tree")
    prefix = path.removesuffix("SKILL.md")
    files = {}
    total = 0
    for entry in tree["tree"]:
        source = entry["path"]
        if not source.startswith(prefix) or entry["type"] == "tree":
            continue
        rel = source[len(prefix) :]
        parts = rel.split("/")
        if (
            not prefix
            and rel != "SKILL.md"
            and parts[0] not in {"scripts", "assets", "agents", "references", "templates"}
        ):
            continue
        if (
            not all(map(safe_part, parts))
            or entry["mode"] not in {"100644", "100755"}
            or entry["type"] != "blob"
        ):
            raise SystemExit("Refusing unsafe path, symlink or submodule")
        if rel.casefold() in files or (len(parts) > 1 and parts[-1].casefold() == "skill.md"):
            raise SystemExit("Ambiguous or nested skill content")
        total += entry["size"]
        if len(files) >= 100 or total > 8_000_000 or entry["size"] > 2_000_000:
            raise SystemExit("Skill bundle exceeds local limits")
        files[rel.casefold()] = (rel, entry)
    if "skill.md" not in files or files["skill.md"][0] != "SKILL.md":
        raise SystemExit("Missing manifest")
    return list(files.values())


def install(args, result):
    repo, _, name = args.query.partition("@")
    rows = result.get("results", [])
    item = rows[0].get("skill", {}) if len(rows) == 1 else {}
    revision = item.get("revision", "")
    path = item.get("path", "")
    if (
        not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_.-]{1,100}", repo)
        or repo.split("/")[1] in {".", ".."}
        or not re.fullmatch(r"[\w][\w.+-]{0,119}", name)
        or not safe_part(name)
        or item.get("status") != "verified"
        or item.get("archived") is not False
        or item.get("repo") != repo
        or item.get("name") != name
        or item.get("manifest", {}).get("name") != name
        or not re.fullmatch("[0-9a-f]{40}", revision)
        or PurePosixPath(path).name != "SKILL.md"
        or not all(safe_part(x) or x in {".agents", ".claude", ".codex"} for x in path.split("/"))
    ):
        raise SystemExit("Cannot install an unverified, archived or mismatched skill")
    root = roots(args.scope)[args.agent]
    dest = root / name
    for location in roots(args.scope).values():
        if os.path.lexists(location / name):
            raise SystemExit("Same-name skill already exists. Inspect it before changing anything.")
    if args.apply and args.apply != revision:
        raise SystemExit("Revision changed. Review the new revision first.")
    tree = json.loads(
        download(f"https://api.github.com/repos/{repo}/git/trees/{revision}?recursive=1", 3_000_000)
    )
    files = files_for(tree, path)
    plan = dict(
        source=args.query,
        revision=revision,
        manifest=item.get("manifest"),
        scope=args.scope,
        agent=args.agent,
        target=str(dest),
        files=[p for p, _ in files],
        installed=False,
    )
    if not args.apply:
        return plan
    if root.is_symlink() or root.parent.is_symlink():
        raise SystemExit("Refusing a linked installation directory")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix=".afk-") as tmp:
        for rel, entry in files:
            data = download(
                f"https://raw.githubusercontent.com/{repo}/{revision}/" + quote(entry["path"]),
                entry["size"],
            )
            if (
                len(data) != entry["size"]
                or hashlib.sha1(
                    b"blob " + str(len(data)).encode() + b"\0" + data, usedforsecurity=False
                ).hexdigest()
                != entry["sha"]
            ):
                raise SystemExit("File differs from the reviewed GitHub tree")
            target = Path(tmp) / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as stream:
                stream.write(data)
            target.chmod(0o700 if entry["mode"] == "100755" else 0o600)
        dest.mkdir(mode=0o700)
        try:
            for child in Path(tmp).iterdir():
                child.rename(dest / child.name)
            if not (dest / "SKILL.md").is_file():
                raise SystemExit("Manifest missing after copy")
        except BaseException:
            shutil.rmtree(dest)
            raise
    plan["installed"] = True
    return plan
