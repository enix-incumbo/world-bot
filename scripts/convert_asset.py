"""Convert raw UI/game images into sized, optimized WebP assets.

Presets match AGENTS_DESIGN.md:
- portrait:  512x512  (cover/fit, q=84)
- backdrop:  1600x900 (cover/fit, q=84)
- banner:    1200x400 (cover/fit, q=84)
- reference: max 1200x675 (contain, q=82)

Usage:
    .venv\\Scripts\\python.exe scripts\\convert_asset.py input.jpg output.webp --preset portrait --delete-source
"""
from __future__ import annotations

import argparse
from pathlib import Path

from PIL import Image, ImageOps

PRESETS: dict[str, tuple[str, tuple[int, int], int]] = {
    "portrait": ("fit", (512, 512), 84),
    "backdrop": ("fit", (1600, 900), 84),
    "banner": ("fit", (1200, 400), 84),
    "reference": ("contain", (1200, 675), 82),
}


def convert_to_webp(
    src: Path,
    dst: Path,
    preset: str,
    quality: int | None = None,
    delete_source: bool = False,
) -> tuple[tuple[int, int], tuple[int, int], int, int]:
    mode, target_size, default_q = PRESETS[preset]
    q = default_q if quality is None else quality
    src_bytes = src.stat().st_size

    with Image.open(src) as img:
        orig_size = img.size
        has_alpha = img.mode in ("RGBA", "LA") or ("transparency" in img.info)
        work = img.convert("RGBA" if has_alpha else "RGB")
        if mode == "fit":
            out = ImageOps.fit(work, target_size, method=Image.Resampling.LANCZOS, centering=(0.5, 0.5))
        else:
            out = ImageOps.contain(work, target_size, method=Image.Resampling.LANCZOS)
        dst.parent.mkdir(parents=True, exist_ok=True)
        out.save(dst, format="WEBP", quality=q, method=6)
        new_size = out.size

    dst_bytes = dst.stat().st_size
    if delete_source and src.resolve() != dst.resolve():
        src.unlink()
    return orig_size, new_size, src_bytes, dst_bytes


def main() -> None:
    parser = argparse.ArgumentParser(description="Convert and resize an image to optimized WebP.")
    parser.add_argument("input_path", type=Path)
    parser.add_argument("output_path", type=Path)
    parser.add_argument("--preset", choices=sorted(PRESETS), required=True)
    parser.add_argument("--quality", type=int, default=None)
    parser.add_argument("--delete-source", action="store_true")
    args = parser.parse_args()

    orig_size, new_size, src_b, dst_b = convert_to_webp(
        args.input_path,
        args.output_path,
        args.preset,
        quality=args.quality,
        delete_source=args.delete_source,
    )
    pct = ((dst_b - src_b) / src_b * 100.0) if src_b else 0.0
    print(
        f"{args.input_path.name} ({orig_size[0]}x{orig_size[1]}, {src_b / 1024:.1f} KB) "
        f"-> {args.output_path.name} ({new_size[0]}x{new_size[1]}, {dst_b / 1024:.1f} KB) [{pct:+.1f}%]"
    )


if __name__ == "__main__":
    main()
