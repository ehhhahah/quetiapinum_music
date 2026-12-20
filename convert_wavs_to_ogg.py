#!/usr/bin/env python3
"""Convert FMOD Studio source WAVs to OGG Vorbis and retarget project metadata.

This game ships through FMOD banks, not loose browser audio files. FMOD Studio
already encodes this project's Desktop banks as Vorbis, and Studio can import
.ogg sources. WAV masters stay on disk (gitignored) so they can be reconverted
later if needed.

Requires: ffprobe, plus oggenc (preferred) or ffmpeg
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "Assets"
METADATA_AUDIO = ROOT / "Metadata" / "AudioFile"
DEFAULT_QUALITY = 8  # ffmpeg Vorbis qscale: 0..10, higher is better


def require_tools() -> None:
    if shutil.which("ffprobe") is None:
        sys.exit("Missing required tool: ffprobe")
    if shutil.which("oggenc") is None and shutil.which("ffmpeg") is None:
        sys.exit("Missing encoder: install vorbis-tools (oggenc) or ffmpeg")


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, check=True, text=True, capture_output=True)


def probe(path: Path) -> dict:
    result = run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=codec_name,sample_rate,channels:format=duration",
            "-of",
            "json",
            str(path),
        ]
    )
    data = json.loads(result.stdout)
    stream = data["streams"][0]
    duration = float(data.get("format", {}).get("duration") or 0.0)
    return {
        "codec": stream.get("codec_name"),
        "sample_rate": int(stream["sample_rate"]),
        "channels": int(stream["channels"]),
        "duration": duration,
    }


def find_wavs() -> list[Path]:
    return sorted(p for p in ASSETS.rglob("*") if p.is_file() and p.suffix.lower() == ".wav")


def ogg_path_for(wav: Path) -> Path:
    return wav.with_suffix(".ogg")


def convert_wav(wav: Path, quality: int, force: bool) -> Path:
    ogg = ogg_path_for(wav)
    if ogg.exists() and not force and ogg.stat().st_mtime >= wav.stat().st_mtime:
        return ogg

    tmp = ogg.with_name(ogg.stem + ".tmp.ogg")
    if tmp.exists():
        tmp.unlink()

    if shutil.which("oggenc"):
        # libvorbis via oggenc handles mono and stereo.
        cmd = ["oggenc", "-Q", "-q", str(quality), "-o", str(tmp), str(wav)]
        encoder = "oggenc"
    else:
        channels = probe(wav)["channels"]
        if channels != 2:
            raise RuntimeError(
                f"{wav.relative_to(ROOT)} has {channels} channel(s); "
                "install vorbis-tools so oggenc can encode non-stereo WAVs"
            )
        cmd = [
            "ffmpeg",
            "-y",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(wav),
            "-map_metadata",
            "0",
            "-c:a",
            "vorbis",
            "-strict",
            "experimental",
            "-q:a",
            str(quality),
            str(tmp),
        ]
        encoder = "ffmpeg"

    try:
        run(cmd)
    except subprocess.CalledProcessError as exc:
        if tmp.exists():
            tmp.unlink()
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        raise RuntimeError(f"{encoder} failed for {wav.relative_to(ROOT)}: {detail}") from exc

    tmp.replace(ogg)
    return ogg


def asset_rel(path: Path) -> str:
    return path.relative_to(ASSETS).as_posix()


def replace_property(xml: str, name: str, value: str) -> str:
    pattern = rf'(<property name="{re.escape(name)}">\s*<value>)(.*?)(</value>)'
    if not re.search(pattern, xml, flags=re.DOTALL):
        return xml
    return re.sub(pattern, rf"\g<1>{value}\g<3>", xml, count=1, flags=re.DOTALL)


def update_metadata() -> tuple[int, int]:
    updated = 0
    missing_ogg = 0
    wav_to_ogg = {}
    for wav in find_wavs():
        ogg = ogg_path_for(wav)
        if ogg.exists():
            wav_to_ogg[asset_rel(wav)] = asset_rel(ogg)
    for ogg in ASSETS.rglob("*.ogg"):
        wav_rel = asset_rel(ogg.with_suffix(".wav"))
        wav_to_ogg.setdefault(wav_rel, asset_rel(ogg))

    for xml_path in sorted(METADATA_AUDIO.glob("*.xml")):
        xml = xml_path.read_text(encoding="utf-8")
        match = re.search(
            r'<property name="assetPath">\s*<value>([^<]+)</value>',
            xml,
        )
        if not match:
            continue
        current = match.group(1).replace("\\", "/")
        target = current
        if current.lower().endswith(".wav"):
            if current not in wav_to_ogg:
                missing_ogg += 1
                print(f"warning: no OGG for metadata asset {current}", file=sys.stderr)
                continue
            target = wav_to_ogg[current]

        ogg_file = ASSETS / target
        if not target.lower().endswith(".ogg") or not ogg_file.exists():
            continue

        info = probe(ogg_file)
        new_xml = xml.replace(f"<value>{current}</value>", f"<value>{target}</value>", 1)
        new_xml = replace_property(new_xml, "frequencyInKHz", f"{info['sample_rate'] / 1000:g}")
        new_xml = replace_property(new_xml, "channelCount", str(info["channels"]))
        new_xml = replace_property(new_xml, "length", f"{info['duration']:.9g}")
        if new_xml != xml:
            xml_path.write_text(new_xml, encoding="utf-8")
            updated += 1

    return updated, missing_ogg


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "-q",
        "--quality",
        type=int,
        default=DEFAULT_QUALITY,
        choices=range(0, 11),
        metavar="0-10",
        help=f"Vorbis quality (default: {DEFAULT_QUALITY})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Reconvert even when a matching .ogg already exists",
    )
    parser.add_argument(
        "--skip-metadata",
        action="store_true",
        help="Convert files only; leave FMOD Metadata/AudioFile XML unchanged",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    require_tools()

    wavs = find_wavs()
    if not wavs:
        print("No WAV files found under Assets/")
        if not args.skip_metadata:
            updated, missing = update_metadata()
            print(f"Updated {updated} AudioFile metadata file(s)")
            return 1 if missing else 0
        return 0

    converted = 0
    skipped = 0
    wav_bytes = 0
    ogg_bytes = 0

    for index, wav in enumerate(wavs, start=1):
        ogg = ogg_path_for(wav)
        already_current = (
            ogg.exists() and not args.force and ogg.stat().st_mtime >= wav.stat().st_mtime
        )
        rel = wav.relative_to(ROOT)
        if already_current:
            skipped += 1
            print(f"[{index}/{len(wavs)}] skip  {rel}")
        else:
            print(f"[{index}/{len(wavs)}] convert {rel}")
            convert_wav(wav, args.quality, args.force)
            converted += 1
        wav_bytes += wav.stat().st_size
        ogg_bytes += ogg_path_for(wav).stat().st_size

    print(
        f"Converted {converted}, skipped {skipped}, "
        f"WAV {wav_bytes / 1_048_576:.1f} MiB -> OGG {ogg_bytes / 1_048_576:.1f} MiB"
    )

    if not args.skip_metadata:
        updated, missing = update_metadata()
        print(f"Updated {updated} AudioFile metadata file(s)")
        if missing:
            print(f"{missing} metadata reference(s) still missing an OGG", file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
