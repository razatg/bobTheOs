"""Creative Studio commands. Bob runs them as `./bob run creative-studio <command> [options]`."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from images import create_images  # noqa: E402
from video import create_video  # noqa: E402


def parser() -> argparse.ArgumentParser:
    main = argparse.ArgumentParser(prog="creative-studio", description="Make and revise images and videos.")
    sub = main.add_subparsers(dest="command")
    image = sub.add_parser("create-image", help="edits, concept masters and adaptations, or a visual review")
    image.add_argument("--brief", help="the confirmed brief (JSON)")
    image.add_argument("--image-set", help="an image-set file another plugin made")
    image.add_argument("--reference", action="append", help="a reference image (repeatable)")
    image.add_argument("--guide", action="append", help="design guidance in Markdown (repeatable)")
    image.add_argument("--run-id", help="continue this creative run")
    image.add_argument("--new-run", action="store_true", help="start a new creative run")
    image.add_argument("--visual-review", help="visual review JSON for every pending output of --run-id")
    image.set_defaults(func=create_images)
    video = sub.add_parser("create-video", help="storyboard, production prompt, master, adaptation, or a review")
    video.add_argument("--brief", help="the storyboard or video brief (JSON)")
    video.add_argument("--source", help="the image the video starts from")
    video.add_argument("--logo", help="the approved logo")
    video.add_argument("--card", help="the approved final card image")
    video.add_argument("--run-id", help="the video run")
    video.add_argument("--visual-review", help="visual review JSON for every pending output of --run-id")
    video.set_defaults(func=create_video)
    return main


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if len(argv) <= 1:
        # What the command needs (also Bob's upload test, which runs each command without options).
        parser().parse_args([*argv, "--help"] if argv else ["--help"])
    args = parser().parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
