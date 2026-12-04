#!/data/data/com.termux/files/usr/bin/python
# ruff: noqa: E501
from __future__ import annotations

import argparse
import importlib.util
import logging
import re
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mutagen import File as MutagenFile
from mutagen.id3 import ID3
from mutagen.id3._frames import TALB, TCON, TDRC, TIT2, TPE1, TPE2, TRCK, TSRC, USLT
from mutagen.mp4 import MP4, MP4FreeForm

SUPPORTED_EXTS = (".opus", ".m4a", ".mp3", ".ogg", ".flac")
PLACEHOLDER_VALUES = frozenset({"unknown genre", "unknown album", "unknown artist", "na", "soundcloud.com"})
YT_ID_PATTERN = re.compile(r"(?:youtube\.com/watch\?v=|music\.youtube\.com/watch\?v=|youtu\.be/)([A-Za-z0-9_-]{11})")
INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

LOGGER = logging.getLogger("ytmusic_repair")


def configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    LOGGER.handlers.clear()
    LOGGER.addHandler(handler)
    LOGGER.setLevel(level)
    LOGGER.propagate = False


def load_downloader_module() -> Any:
    downloader_path = Path(__file__).with_name("ytmusic-downloader.py")
    spec = importlib.util.spec_from_file_location("ytmusic_downloader", downloader_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not load downloader module from {downloader_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@dataclass
class LocalTrackData:
    path: Path
    duration: float | None = None
    video_id: str | None = None
    title: str = ""
    artist: str = ""
    album: str = ""
    album_artist: str = ""
    track_number: str = ""
    date: str = ""
    genre: str = ""
    isrc: str = ""
    lyrics: str = ""
    extra_urls: list[str] = field(default_factory=list)


def _is_placeholder(value: str) -> bool:
    return not value.strip() or value.strip().lower() in PLACEHOLDER_VALUES


def _extract_youtube_id(values: list[str]) -> str | None:
    for val in values:
        match = YT_ID_PATTERN.search(val)
        if match:
            return match.group(1)
    return None


def _sanitize_segment(name: str) -> str:
    cleaned = INVALID_FILENAME_CHARS.sub("_", name).strip().rstrip(".")
    return cleaned or "Unknown"


def _first_text(raw: Any) -> str:
    if isinstance(raw, list) and raw:
        val = raw[0]
        if isinstance(val, bytes):
            return val.decode("utf-8", errors="ignore").strip()
        return str(val).strip()
    if raw is None:
        return ""
    return str(raw).strip()


def _read_id3_text(tags: ID3, frame_id: str) -> str:
    frame = tags.get(frame_id)
    if frame is None:
        return ""
    text = getattr(frame, "text", None)
    if isinstance(text, list) and text:
        return str(text[0]).strip()
    return str(frame).strip()


def _parse_filename_fallback(stem: str, downloader: Any) -> tuple[str, str]:
    clean_stem = re.sub(r"^\d{1,3}\s+", "", stem).strip()
    parts = re.split(r"\s+-\s+", clean_stem, maxsplit=1)
    if len(parts) == 2:
        artist_guess = parts[0].strip()
        title_guess = downloader.TrackMatcher.clean_title(parts[1].strip(), artist_guess)
        return artist_guess, title_guess
    return "", downloader.TrackMatcher.clean_title(clean_stem)


def read_audio_metadata(path: Path, downloader: Any) -> LocalTrackData:
    audio: Any = MutagenFile(path)
    if audio is None:
        raise ValueError(f"Unsupported audio file: {path}")

    info_obj: Any = getattr(audio, "info", None)
    length_val = getattr(info_obj, "length", None)
    duration = float(length_val) if length_val else None
    track = LocalTrackData(path=path, duration=duration)
    tags: Any = audio.tags

    if tags is None:
        artist_guess, title_guess = _parse_filename_fallback(path.stem, downloader)
        track.artist = artist_guess
        track.title = title_guess
        return track

    if isinstance(audio, MP4):
        track.title = _first_text(tags.get("\xa9nam"))
        track.artist = _first_text(tags.get("\xa9ART"))
        track.album = _first_text(tags.get("\xa9alb"))
        track.album_artist = _first_text(tags.get("aART"))
        trkn = tags.get("trkn")
        if isinstance(trkn, list) and trkn and isinstance(trkn[0], tuple):
            track.track_number = str(trkn[0][0])
        track.date = _first_text(tags.get("\xa9day"))
        track.genre = _first_text(tags.get("\xa9gen"))
        track.lyrics = _first_text(tags.get("\xa9lyr"))
        track.isrc = _first_text(tags.get("----:com.apple.iTunes:ISRC"))
        url_candidates = [
            _first_text(tags.get("\xa9cmt")),
            _first_text(tags.get("desc")),
            _first_text(tags.get("purd")),
        ]
        track.video_id = _extract_youtube_id(url_candidates)
    elif isinstance(tags, ID3):
        track.title = _read_id3_text(tags, "TIT2")
        track.artist = _read_id3_text(tags, "TPE1")
        track.album = _read_id3_text(tags, "TALB")
        track.album_artist = _read_id3_text(tags, "TPE2")
        track.track_number = _read_id3_text(tags, "TRCK").split("/", 1)[0]
        track.date = _read_id3_text(tags, "TDRC")
        track.genre = _read_id3_text(tags, "TCON")
        track.isrc = _read_id3_text(tags, "TSRC")
        uslt_frames = tags.getall("USLT")
        if uslt_frames:
            track.lyrics = str(uslt_frames[0].text or "").strip()
        txxx_urls = [str(f.text[0]) for f in tags.getall("TXXX") if getattr(f, "text", None)]
        comm_urls = [str(f.text[0]) for f in tags.getall("COMM") if getattr(f, "text", None)]
        track.video_id = _extract_youtube_id(txxx_urls + comm_urls)
    else:
        track.title = _first_text(tags.get("title"))
        track.artist = _first_text(tags.get("artist"))
        track.album = _first_text(tags.get("album"))
        track.album_artist = _first_text(tags.get("albumartist"))
        track.track_number = _first_text(tags.get("tracknumber")).split("/", 1)[0]
        track.date = _first_text(tags.get("date"))
        track.genre = _first_text(tags.get("genre"))
        track.isrc = _first_text(tags.get("isrc"))
        track.lyrics = _first_text(tags.get("lyrics"))
        url_candidates = [_first_text(tags.get("purl")), _first_text(tags.get("description"))]
        track.video_id = _extract_youtube_id(url_candidates)

    if _is_placeholder(track.title):
        artist_guess, title_guess = _parse_filename_fallback(path.stem, downloader)
        track.title = title_guess
        if _is_placeholder(track.artist) and artist_guess:
            track.artist = artist_guess
    if _is_placeholder(track.artist):
        track.artist = ""
    if _is_placeholder(track.album):
        track.album = ""
    if _is_placeholder(track.album_artist):
        track.album_artist = ""
    if _is_placeholder(track.genre):
        track.genre = ""
    if track.track_number in ("0", "00"):
        track.track_number = ""

    return track


def discover_album_files(root: Path) -> list[Path]:
    """Scan only non-hidden album subdirectories directly under root."""
    files: list[Path] = []
    if not root.is_dir():
        return files

    for entry in sorted(root.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir() or entry.name.startswith("."):
            continue
        files.extend(
            item
            for item in sorted(entry.rglob("*"), key=lambda p: str(p).lower())
            if item.is_file() and item.suffix.lower() in SUPPORTED_EXTS
        )
    return files


def _should_replace_album(existing: str, candidate: str, downloader: Any) -> bool:
    if not candidate or _is_placeholder(candidate):
        return False
    if _is_placeholder(existing):
        return True
    # preserve native japanese album titles and equivalent featuring/base spellings
    similarity = downloader.TrackMatcher.score_title(existing, candidate)
    if downloader.JP_CHAR_PATTERN.search(existing) and not downloader.JP_CHAR_PATTERN.search(candidate) and similarity >= 0.75:
        return False
    return similarity < 0.85


def _enrich_from_innertube(video_id: str, info: dict[str, Any], downloader: Any) -> None:
    browse_id = None
    try:
        browse_id = downloader.find_album_browse_id(video_id)
    except Exception as exc:
        LOGGER.debug("InnerTube browse lookup failed for %s: %s", video_id, exc)
        return

    if not browse_id:
        return

    try:
        album_title = downloader._parse_album_title(browse_id)
        if album_title:
            cleaned_album = re.sub(r"^Album - ", "", album_title).strip()
            if _should_replace_album(str(info.get("album") or ""), cleaned_album, downloader):
                info["album"] = cleaned_album
    except Exception as exc:
        LOGGER.debug("InnerTube album title missing for %s: %s", video_id, exc)

    try:
        info["track_number"] = downloader.get_track_num(video_id)
    except Exception as exc:
        LOGGER.debug("InnerTube track number missing for %s: %s", video_id, exc)

    try:
        info["meta_album_artist"] = downloader._parse_album_artist(browse_id)
    except Exception:
        try:
            if downloader.is_various_artist(browse_id):
                info["meta_album_artist"] = "Various Artists"
        except Exception as exc:
            LOGGER.debug("InnerTube album artist lookup failed for %s: %s", video_id, exc)

    if not info.get("meta_date"):
        try:
            info["meta_date"] = downloader._parse_release_year(browse_id)
        except Exception as exc:
            LOGGER.debug("InnerTube release year missing for %s: %s", video_id, exc)


def enrich_track(local: LocalTrackData, downloader: Any, *, update_title: bool = True) -> dict[str, Any]:
    artists_list = [a.strip() for a in local.artist.split(",") if a.strip()] if local.artist else []
    info: dict[str, Any] = {
        "id": local.video_id or "",
        "title": local.title,
        "artist": ", ".join(artists_list),
        "artists": artists_list,
        "album": local.album,
        "meta_album_artist": local.album_artist,
        "track_number": local.track_number,
        "meta_date": local.date[:4] if local.date else "",
        "meta_genre": local.genre,
        "meta_isrc": local.isrc,
        "duration": local.duration,
        "tags": [],
        "uploader": artists_list[0] if artists_list else "",
    }

    if local.video_id:
        _enrich_from_innertube(local.video_id, info, downloader)

    # clear playlist-named album when shazam can resolve a real album and innertube did not
    if not local.video_id and local.album == local.path.parent.name and local.album.lower().endswith("recap"):
        info["album"] = ""

    def _log_plugin(msg: str) -> None:
        LOGGER.debug("%s", msg)

    shazam = downloader.ShazamPlugin(info, to_screen=_log_plugin)
    try:
        enriched = shazam.enrich_track_data()
    except Exception as exc:
        LOGGER.warning("Shazam enrichment failed for %s: %s", local.path.name, exc)
        enriched = {}

    if enriched:
        if not update_title:
            enriched.pop("title", None)
        if enriched.get("album") and _should_replace_album(str(info.get("album") or ""), enriched["album"], downloader):
            info["album"] = enriched["album"]
        downloader.update_enriched_metadata(info, enriched)
        if not info.get("meta_genre") and enriched.get("genre"):
            info["meta_genre"] = enriched["genre"]
        if not info.get("meta_isrc") and enriched.get("isrc"):
            info["meta_isrc"] = enriched["isrc"]
        if not info.get("meta_date") and enriched.get("release_year"):
            info["meta_date"] = str(enriched["release_year"])

    if not info.get("meta_genre"):
        info["meta_genre"] = "Unknown Genre"
    if not info.get("album") and local.video_id:
        info["album"] = local.album or "Unknown Album"
    if not info.get("meta_album_artist") or info.get("meta_album_artist") == "NA":
        info["meta_album_artist"] = info.get("artist") or "Unknown Artist"

    return info


def _find_local_lyrics(audio_path: Path) -> tuple[bool, str] | None:
    for ext, is_synced in ((".lrc", True), (".txt", False)):
        candidate = audio_path.with_suffix(ext)
        if candidate.is_file():
            text = candidate.read_text(encoding="utf-8", errors="ignore").strip()
            if text:
                return is_synced, text
    return None


def resolve_lyrics(
    local: LocalTrackData,
    info: dict[str, Any],
    downloader: Any,
    *,
    prefer_local_lrc: bool = False,
) -> dict[str, Any]:
    lyrics_pp = downloader.EmbedLyricsMetadataPP(None)

    if prefer_local_lrc:
        local_lrc = _find_local_lyrics(local.path)
        if local_lrc:
            is_synced, lyrics = local_lrc
            info["_is_synced_lyrics"] = is_synced
            info["_lyrics_original"] = lyrics
            info["meta_lyrics"] = lyrics
            return info

    is_synced, lyrics = lyrics_pp.get_lyrics(info)
    if not lyrics:
        return info

    if downloader.ADD_ROMAJI or downloader.ADD_TRANSLATION:
        processed = lyrics_pp._process_lyrics(lyrics, is_synced)
        if downloader.SPLIT_LYRICS:
            info["_lyrics_original"] = processed["original"]
            info["_lyrics_romaji"] = processed["romaji"]
            info["_lyrics_translation"] = processed["translation"]
            lyrics = processed["original"]
        else:
            lyrics = processed["combined"]

    if is_synced:
        info["_is_synced_lyrics"] = True
    info["meta_lyrics"] = lyrics
    return info


def write_audio_tags(path: Path, info: dict[str, Any]) -> list[str]:
    audio: Any = MutagenFile(path)
    if audio is None:
        raise ValueError(f"Unsupported audio container: {path}")

    changed: list[str] = []
    title = str(info.get("title") or "")
    artist = str(info.get("artist") or "")
    album = str(info.get("album") or "")
    album_artist = str(info.get("meta_album_artist") or "")
    track_num = str(info.get("track_number") or "")
    date = str(info.get("meta_date") or "")
    genre = str(info.get("meta_genre") or "")
    isrc = str(info.get("meta_isrc") or "")
    lyrics = str(info.get("meta_lyrics") or "")

    if audio.tags is None:
        audio.add_tags()
    tags: Any = audio.tags

    if isinstance(audio, MP4) and tags is not None:
        field_map = {
            "\xa9nam": title,
            "\xa9ART": artist,
            "\xa9alb": album,
            "aART": album_artist,
            "\xa9day": date,
            "\xa9gen": genre,
            "\xa9lyr": lyrics,
        }
        for atom, new_val in field_map.items():
            if new_val and _first_text(tags.get(atom)) != new_val:
                tags[atom] = [new_val]
                changed.append(atom)
        if track_num.isdigit():
            target_trkn = [(int(track_num), 0)]
            if tags.get("trkn") != target_trkn:
                tags["trkn"] = target_trkn
                changed.append("trkn")
        if isrc and _first_text(tags.get("----:com.apple.iTunes:ISRC")) != isrc:
            tags["----:com.apple.iTunes:ISRC"] = [MP4FreeForm(isrc.encode("utf-8"))]
            changed.append("ISRC")
    elif isinstance(tags, ID3):
        id3_updates = [
            ("TIT2", TIT2, title),
            ("TPE1", TPE1, artist),
            ("TALB", TALB, album),
            ("TPE2", TPE2, album_artist),
            ("TRCK", TRCK, track_num),
            ("TDRC", TDRC, date),
            ("TCON", TCON, genre),
            ("TSRC", TSRC, isrc),
        ]
        for frame_id, frame_cls, new_val in id3_updates:
            if new_val and _read_id3_text(tags, frame_id) != new_val:
                tags.delall(frame_id)
                tags.add(frame_cls(encoding=3, text=[new_val]))
                changed.append(frame_id)
        if lyrics:
            existing_uslt = tags.getall("USLT")
            existing_text = str(existing_uslt[0].text or "") if existing_uslt else ""
            if existing_text != lyrics:
                tags.delall("USLT")
                tags.add(USLT(encoding=3, lang="eng", desc="", text=lyrics))
                changed.append("USLT")
    elif tags is not None:
        vorbis_map = {
            "title": title,
            "artist": artist,
            "album": album,
            "albumartist": album_artist,
            "tracknumber": f"{int(track_num):02d}" if track_num.isdigit() else track_num,
            "date": date,
            "genre": genre,
            "isrc": isrc,
            "lyrics": lyrics,
        }
        for key, new_val in vorbis_map.items():
            if new_val and _first_text(tags.get(key)) != new_val:
                tags[key] = [new_val]
                changed.append(key)

    if changed:
        audio.save()
    return changed


def write_lyrics_sidecars(audio_path: Path, info: dict[str, Any], downloader: Any) -> list[Path]:
    if not downloader.SAVE_LRC:
        return []

    is_synced = bool(info.get("_is_synced_lyrics", False))
    suffix = ".lrc" if is_synced else ".txt"
    written: list[Path] = []
    base = audio_path.with_suffix("")

    pairs = [
        (info.get("_lyrics_original") or info.get("meta_lyrics"), suffix),
        (info.get("_lyrics_romaji"), f".romaji{suffix}"),
        (info.get("_lyrics_translation"), f".{downloader.TRANSLATION_LANG}{suffix}"),
    ]
    for content, ext in pairs:
        if not content:
            continue
        target = base.with_suffix(ext)
        if not target.exists() or target.read_text(encoding="utf-8", errors="ignore") != content:
            target.write_text(content, encoding="utf-8")
            written.append(target)
    return written


def maybe_move_to_album(root: Path, audio_path: Path, info: dict[str, Any]) -> Path:
    album = str(info.get("album") or "")
    title = str(info.get("title") or audio_path.stem)
    if _is_placeholder(album):
        return audio_path

    track_raw = str(info.get("track_number") or "")
    prefix = f"{int(track_raw):02d} " if track_raw.isdigit() else ""
    dest_dir = root / _sanitize_segment(album)
    dest_audio = dest_dir / f"{prefix}{_sanitize_segment(title)}{audio_path.suffix}"

    if dest_audio == audio_path:
        return audio_path
    if dest_audio.exists():
        LOGGER.warning("Skipping move for %s because target already exists: %s", audio_path, dest_audio)
        return audio_path

    dest_dir.mkdir(parents=True, exist_ok=True)
    old_stem = audio_path.stem
    old_parent = audio_path.parent
    new_stem = dest_audio.stem

    shutil.move(str(audio_path), str(dest_audio))
    for ext in (".lrc", ".txt", ".romaji.lrc", ".romaji.txt", ".en.lrc", ".en.txt"):
        sidecar = old_parent / f"{old_stem}{ext}"
        if sidecar.is_file():
            shutil.move(str(sidecar), str(dest_dir / f"{new_stem}{ext}"))

    try:
        if not any(old_parent.iterdir()):
            old_parent.rmdir()
    except OSError:
        LOGGER.debug("Directory not empty or cannot remove %s", old_parent)
    return dest_audio


def append_archive_id(archive_path: Path, archive_set: set[str], video_id: str) -> bool:
    entry = f"youtube {video_id}"
    if entry in archive_set:
        return False
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    with archive_path.open("a", encoding="utf-8") as handle:
        handle.write(f"{entry}\n")
    archive_set.add(entry)
    return True


def load_line_set(path: Path) -> set[str]:
    if not path.is_file():
        return set()
    return {line.strip() for line in path.read_text(encoding="utf-8", errors="ignore").splitlines() if line.strip()}


def repair_library(
    root: Path,
    *,
    dry_run: bool = False,
    move_albums: bool = False,
    prefer_local_lrc: bool = False,
    sync_archive: bool = False,
    archive_path: Path,
    checkpoint_path: Path,
    sleep_seconds: float = 0.5,
    limit: int = 0,
    force: bool = False,
) -> dict[str, int]:
    downloader = load_downloader_module()
    files = discover_album_files(root)
    completed: set[str] = set() if force else load_line_set(checkpoint_path)
    archive_set: set[str] = load_line_set(archive_path) if sync_archive else set()

    stats = {"scanned": 0, "updated": 0, "moved": 0, "archived": 0, "skipped": 0, "errors": 0}
    LOGGER.info("Discovered %d audio files in album folders under %s", len(files), root)

    for audio_path in files:
        if limit > 0 and stats["scanned"] >= limit:
            break

        resolved_key = str(audio_path.resolve())
        if resolved_key in completed:
            stats["skipped"] += 1
            continue

        stats["scanned"] += 1
        try:
            local = read_audio_metadata(audio_path, downloader)
            info = enrich_track(local, downloader)
            resolve_lyrics(local, info, downloader, prefer_local_lrc=prefer_local_lrc)

            if dry_run:
                LOGGER.info(
                    "[DRY-RUN] %s | album=%r -> %r | genre=%r -> %r | lyrics=%s",
                    audio_path.name,
                    local.album,
                    info.get("album"),
                    local.genre,
                    info.get("meta_genre"),
                    "synced" if info.get("_is_synced_lyrics") else ("plain" if info.get("meta_lyrics") else "none"),
                )
            else:
                changed = write_audio_tags(audio_path, info)
                sidecars = write_lyrics_sidecars(audio_path, info, downloader)
                final_path = maybe_move_to_album(root, audio_path, info) if move_albums else audio_path
                if final_path != audio_path:
                    stats["moved"] += 1
                if changed or sidecars or final_path != audio_path:
                    stats["updated"] += 1
                    LOGGER.info(
                        "Updated %s | tags=%s | sidecars=%d | moved=%s",
                        final_path.name,
                        changed,
                        len(sidecars),
                        final_path != audio_path,
                    )
                else:
                    LOGGER.debug("No changes needed for %s", audio_path.name)

                if sync_archive and local.video_id and append_archive_id(archive_path, archive_set, local.video_id):
                    stats["archived"] += 1

                checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
                with checkpoint_path.open("a", encoding="utf-8") as ckpt:
                    ckpt.write(f"{final_path.resolve()}\n")
        except Exception as exc:
            stats["errors"] += 1
            LOGGER.warning("Failed processing %s: %s", audio_path, exc)

        if sleep_seconds > 0:
            time.sleep(sleep_seconds)

    LOGGER.info("Repair finished: %s", stats)
    return stats


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Repair metadata and lyrics in album subfolders without downloading audio.")
    parser.add_argument(
        "root",
        nargs="?",
        default="/sdcard/Music",
        help="Root music directory containing album folders (default: /sdcard/Music)",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files.")
    parser.add_argument("--move-albums", action="store_true", help="Move tracks into <root>/<album>/<nn> <title>.<ext>.")
    parser.add_argument("--prefer-local-lrc", action="store_true", help="Use existing local .lrc/.txt instead of re-fetching.")
    parser.add_argument("--sync-archive", action="store_true", help="Append discovered YouTube IDs to yt-dlp archive.")
    parser.add_argument(
        "--archive-file",
        default=str(Path.home() / ".config/yt-dlp/ytmusic-archive.txt"),
        help="Path to yt-dlp download archive file.",
    )
    parser.add_argument(
        "--checkpoint-file",
        default=str(Path.home() / ".config/yt-dlp/ytmusic-repair-done.txt"),
        help="Checkpoint file for resuming interrupted runs.",
    )
    parser.add_argument("--sleep", type=float, default=0.5, help="Seconds to pause between tracks (default: 0.5).")
    parser.add_argument("--limit", type=int, default=0, help="Process at most N files (0 = all).")
    parser.add_argument("--force", action="store_true", help="Ignore checkpoint and re-process completed files.")
    parser.add_argument("--verbose", action="store_true", help="Enable debug logging.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    configure_logging(verbose=args.verbose)
    repair_library(
        Path(args.root),
        dry_run=args.dry_run,
        move_albums=args.move_albums,
        prefer_local_lrc=args.prefer_local_lrc,
        sync_archive=args.sync_archive,
        archive_path=Path(args.archive_file),
        checkpoint_path=Path(args.checkpoint_file),
        sleep_seconds=args.sleep,
        limit=args.limit,
        force=args.force,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
