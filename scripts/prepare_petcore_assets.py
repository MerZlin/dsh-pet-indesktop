"""Stage petcore's selected WebP sequences alongside the original WebM assets."""

from __future__ import annotations

import argparse
import shutil
from pathlib import Path

from petcore.media.codecs.frameseq_provision import convert_clip
from petcore.platform.bundle import ASSET_DIRS, ASSET_FILES
from scripts.check_frameseq_bundle import (
    check_clip,
    clip_generation_dir,
    iter_clips,
    read_meta,
    source_sha256,
)

ROOT = Path(__file__).resolve().parents[1]
SELECTION = ROOT / "packaging/petcore-webp.txt"


def selected_clips(videos: Path) -> list[Path]:
    names = SELECTION.read_text(encoding="utf-8").splitlines()
    clips = {p.relative_to(videos).as_posix(): p for p in iter_clips(videos)}
    missing = set(names) - clips.keys()
    if missing or len(names) != 38 or len(set(names)) != 38 or len(clips) != 106:
        raise ValueError(f"Expected 38 unique selections from 106 WebM clips, missing={sorted(missing)}")
    return [clips[name] for name in names]


def stage_clip(clip: Path, videos: Path, cache: Path, destination: Path) -> bool:
    """Copy only the selected generation or rebuild it outside the checkout."""
    digest = source_sha256(clip)
    if not digest:
        raise OSError(f"Cannot read {clip}")
    source = clip_generation_dir(clip, videos, cache, digest)
    target = clip_generation_dir(clip, videos, destination, digest)
    files = []
    if check_clip(clip, videos, cache, digest) is None:
        meta = read_meta(source)
        if meta:
            files = [source / f"f_{index:04d}.webp" for index in range(1, meta["frames"] + 1)]
    cached = bool(files) and all(p.is_file() and p.stat().st_size for p in files)
    if cached:
        target.mkdir(parents=True)
        for path in [source / "meta.json", *files]:
            shutil.copyfile(path, target / path.name)
    else:
        _, error = convert_clip(clip, target, sha=digest)
        if error:
            raise RuntimeError(f"{clip}: {error}")
    problem = check_clip(clip, videos, destination, digest)
    if problem:
        raise RuntimeError(f"{clip}: {problem.detail}")
    return cached


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    dest = parser.parse_args().destination.resolve()
    assets = ROOT / "assets"
    character = Path("characters/shenshen")
    videos = assets / character / "videos"
    cache = assets / character / "frameseq"
    chosen = selected_clips(videos)
    if dest.is_relative_to(assets):
        parser.error("destination must be outside the source assets")

    def ignore(path: str, names: list[str]) -> set[str]:
        if Path(path) == assets:
            return set(names).difference(ASSET_DIRS, ASSET_FILES)
        # Stage only the selected generations below, keeping the rest of each character intact.
        return {cache.name} if Path(path) == cache.parent else set()

    shutil.copytree(assets, dest, ignore=ignore)
    shutil.copyfile(SELECTION, dest / character / SELECTION.name)
    hits = 0
    for index, clip in enumerate(chosen, 1):
        print(f"[petcore] {index}/{len(chosen)} {clip.name}", flush=True)
        hits += stage_clip(clip, videos, cache, dest / character / "frameseq")
    print(f"[petcore] WebP sequences: {hits} cached, {len(chosen) - hits} converted")


if __name__ == "__main__":
    main()
