"""Command-line interface for captioner."""

import argparse
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import List, Optional, Tuple
from datetime import datetime

import srt

from .engines import FFSubsyncEngine
from .confidence import ConfidenceAnalyzer
from .report import ReportGenerator
from .downloader import SubtitleDownloader
from .config import Config
from .translator import DeepLTranslator

logger = logging.getLogger(__name__)


def _color(text: str, code: str) -> str:
    """Return text in color if stdout is a TTY."""
    if sys.stdout.isatty():
        return f"\033[{code}m{text}\033[0m"
    return text


def _green(text: str) -> str:
    """Return text in green color."""
    return _color(text, "32")


def _yellow(text: str) -> str:
    """Return text in yellow/orange color."""
    return _color(text, "33")


def _red(text: str) -> str:
    """Return text in red color."""
    return _color(text, "31")


def setup_logging(verbose: bool = False, debug: bool = False):
    """Configure logging based on verbosity."""
    if debug:
        level = logging.DEBUG
    elif verbose:
        level = logging.INFO
    else:
        level = logging.CRITICAL  # Suppress all logging in normal mode
    logging.basicConfig(
        level=level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
        handlers=[logging.StreamHandler(sys.stderr)]
    )
    
    # Suppress noisy third-party loggers in non-debug mode
    if not debug:
        logging.getLogger('subliminal').setLevel(logging.CRITICAL)
        logging.getLogger('ffsubsync').setLevel(logging.CRITICAL)
        logging.getLogger('urllib3').setLevel(logging.CRITICAL)
        logging.getLogger('requests').setLevel(logging.CRITICAL)
        logging.getLogger('captioner').setLevel(logging.CRITICAL)
        logging.getLogger('srt').setLevel(logging.CRITICAL)
        # Suppress tqdm progress bars by monkey-patching
        import tqdm
        class DummyTqdm:
            def __init__(self, *args, **kwargs):
                pass
            def __iter__(self):
                return iter([])
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def update(self, *args, **kwargs):
                pass
            def close(self):
                pass
        tqdm.tqdm = DummyTqdm


def progress_handler(info):
    """Progress callback for ffsubsync."""
    if info.fraction is not None:
        print(f"\rProgress: {info.fraction:.0%}", end="", file=sys.stderr)
    else:
        print(f"\rProcessed: {info.processed_seconds:.1f}s", end="", file=sys.stderr)


def _subtitle_exists(video_path: Path, language: str) -> bool:
    """Check if a subtitle file exists for a video and language."""
    return _find_existing_subtitle(video_path, language) is not None


def _find_existing_subtitle(video_path: Path, language: str) -> Optional[Path]:
    """Find the existing subtitle file for a video and language."""
    variants = {
        'eng': [f'.{language}.srt', '.en.srt', '.eng.srt',
                f'.{language}.ass', '.en.ass', '.eng.ass',
                f'.{language}.ssa', '.en.ssa', '.eng.ssa'],
        'zho': [f'.{language}.srt', '.zh.srt', '.zho.srt', '.zho-Hans.srt', '.zho-Hant.srt',
                '.chs.srt', '.cht.srt', '.chs_en.srt', '.cht_en.srt',
                f'.{language}.auto.srt', '.zh.auto.srt', '.zho.auto.srt', '.zho-Hans.auto.srt', '.zho-Hant.auto.srt',
                '.chs.auto.srt', '.cht.auto.srt', '.chs_en.auto.srt', '.cht_en.auto.srt',
                f'.{language}.ass', '.zh.ass', '.zho.ass', '.zho-Hans.ass', '.zho-Hant.ass',
                '.chs.ass', '.cht.ass', '.chs_en.ass', '.cht_en.ass',
                f'.{language}.ssa', '.zh.ssa', '.zho.ssa', '.zho-Hans.ssa', '.zho-Hant.ssa',
                '.chs.ssa', '.cht.ssa', '.chs_en.ssa', '.cht_en.ssa'],
    }
    for variant in variants.get(language, [f'.{language}.srt']):
        sub_path = video_path.with_suffix(variant)
        if sub_path.exists():
            return sub_path
    return None


def _sync_marker_path(subtitle_path: Path) -> Path:
    """Path to the sidecar marker indicating a subtitle has been synced."""
    return subtitle_path.with_suffix(subtitle_path.suffix + '.synced')


def _is_already_synced(subtitle_path: Path) -> bool:
    """Return True if the subtitle has already been synced by captioner."""
    return _sync_marker_path(subtitle_path).exists()


def _mark_as_synced(subtitle_path: Path):
    """Mark a subtitle file as having been synced by captioner."""
    marker = _sync_marker_path(subtitle_path)
    marker.write_text(f"synced_at={datetime.now().isoformat()}\n")


def _ensure_srt(subtitle_path: Path):
    """Return (path, temp_path) where path is an .srt usable by ffsubsync.

    ffsubsync only accepts SubRip input. Non-.srt files (.ass/.ssa/.sub)
    are converted to a temp .srt via ffmpeg; temp_path is None for .srt
    input and must be deleted by the caller otherwise.
    """
    if subtitle_path.suffix.lower() == '.srt':
        return subtitle_path, None
    fd, tmp = tempfile.mkstemp(suffix='.srt', dir=str(subtitle_path.parent))
    os.close(fd)
    tmp_path = Path(tmp)
    try:
        r = subprocess.run(
            ['ffmpeg', '-y', '-v', 'error',
             '-i', str(subtitle_path), str(tmp_path)],
            capture_output=True, text=True)
    except FileNotFoundError:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError('ffmpeg not found; required to convert subtitle to .srt')
    if r.returncode != 0 or not tmp_path.exists() or tmp_path.stat().st_size == 0:
        tmp_path.unlink(missing_ok=True)
        raise RuntimeError(
            f'failed to convert {subtitle_path.name} to .srt: {r.stderr.strip()}')
    return tmp_path, tmp_path


def _machine_marker_path(subtitle_path: Path) -> Path:
    """Path to the sidecar marker indicating a subtitle is machine-translated."""
    return subtitle_path.with_suffix(subtitle_path.suffix + '.machine-translated')


def _is_machine_translated(subtitle_path: Path) -> bool:
    """Return True if the subtitle is a machine-translation fallback."""
    return _machine_marker_path(subtitle_path).exists()


def _mark_as_machine_translated(subtitle_path: Path):
    """Mark a subtitle file as a machine-translation fallback."""
    marker = _machine_marker_path(subtitle_path)
    marker.write_text(f"machine_translated_at={datetime.now().isoformat()}\n")


_SUBTITLE_SUFFIXES = {'.srt', '.ass', '.ssa', '.sub'}


def _prepare_sync_input(path: Path):
    """Return (path, temp_path) usable as ffsubsync input.

    Subtitle files are converted to .srt when needed; other files (e.g. video)
    are returned unchanged with temp_path=None.
    """
    if path.suffix.lower() in _SUBTITLE_SUFFIXES:
        return _ensure_srt(path)
    return path, None


def _run_sync(engine, reference_path: Path, subtitle_path: Path, output_path: Path,
              args, config, show_progress: bool):
    """Sync subtitle_path against reference_path (video or subtitle file)."""
    sub_input, conv_sub = _prepare_sync_input(subtitle_path)
    ref_input, conv_ref = _prepare_sync_input(reference_path)
    try:
        return engine.sync(
            reference_path=ref_input,
            subtitle_path=sub_input,
            output_path=output_path,
            progress_handler=progress_handler if show_progress else None,
            max_offset_seconds=args.max_offset_seconds or config.max_offset_seconds,
            vad=args.vad or config.vad,
        )
    finally:
        for conv in (conv_sub, conv_ref):
            if conv:
                conv.unlink(missing_ok=True)


def _synced_reference_candidates(video_path: Path, exclude: Path) -> List[Path]:
    """Already-synced subtitles in other languages, usable as alignment references."""
    refs = []
    for lang in ('eng', 'zho'):
        candidate = _find_existing_subtitle(video_path, lang)
        if candidate is not None and candidate != exclude and _is_already_synced(candidate):
            refs.append(candidate)
    return refs


def _sync_with_fallback(engine, video_path: Path, subtitle_path: Path, output_path: Path,
                        args, config, show_progress: bool):
    """Sync subtitle_path, preferring already-synced subtitles as the reference.

    ffsubsync's video alignment can produce false positives *and* false
    negatives when the input subtitle's cue segmentation differs from the
    speech envelope (e.g. fansubs with merged cues). Aligning against an
    already-synced subtitle is fast (no audio decode) and far more reliable.
    Falls back to video alignment when no synced reference exists or it fails.
    """
    for ref in _synced_reference_candidates(video_path, subtitle_path):
        result = _run_sync(engine, ref, subtitle_path, output_path, args, config, show_progress)
        if result.success:
            logging.getLogger(__name__).info(
                f"synced {subtitle_path.name} via reference subtitle {ref.name}"
            )
            return result
    return _run_sync(engine, video_path, subtitle_path, output_path, args, config, show_progress)


# A synced subtitle whose last cue ends this many seconds before the video ends
# is treated as truncated (covers long credit rolls without false positives).
_TAIL_TOLERANCE_SECONDS = 600


def _probe_video_duration(video_path: Path) -> Optional[float]:
    """Return video duration in seconds, or None if it cannot be determined."""
    try:
        r = subprocess.run(
            ['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=nk=1:nw=1', str(video_path)],
            capture_output=True, text=True, timeout=30)
        return float(r.stdout.strip())
    except Exception:
        return None


def _subtitle_last_end(subtitle_path: Path) -> Optional[float]:
    """Return the last cue's end time in seconds, or None if unknown."""
    conv_temp = None
    try:
        srt_path, conv_temp = _ensure_srt(subtitle_path)
        ends = [s.end.total_seconds() for s in srt.parse(
            srt_path.read_text(encoding='utf-8-sig', errors='replace')) if s.content.strip()]
        return max(ends) if ends else None
    except Exception:
        return None
    finally:
        if conv_temp:
            conv_temp.unlink(missing_ok=True)


def _is_subtitle_complete(subtitle_path: Path, video_duration: Optional[float]) -> bool:
    """Return True if the subtitle plausibly covers the whole video.

    Unknown duration or unparseable subtitles are treated as complete so we
    never regress on files we can't inspect.
    """
    if video_duration is None:
        return True
    last_end = _subtitle_last_end(subtitle_path)
    if last_end is None:
        return True
    return last_end >= video_duration - _TAIL_TOLERANCE_SECONDS


def _incomplete_marker_path(subtitle_path: Path) -> Path:
    """Path to the sidecar marker recording that a subtitle is known-incomplete."""
    return subtitle_path.with_suffix(subtitle_path.suffix + '.incomplete')


def _is_incomplete_marked(subtitle_path: Path) -> bool:
    return _incomplete_marker_path(subtitle_path).exists()


def _mark_incomplete(subtitle_path: Path, last_end: Optional[float], video_duration: Optional[float]):
    marker = _incomplete_marker_path(subtitle_path)
    marker.write_text(
        f"incomplete_at={datetime.now().isoformat()}\n"
        f"last_end={last_end}\nvideo_duration={video_duration}\n")


def _clear_incomplete(subtitle_path: Path):
    _incomplete_marker_path(subtitle_path).unlink(missing_ok=True)


def _auto_subtitle_path(video_path: Path, language: str) -> Path:
    return video_path.with_suffix(f'.{language}.auto.srt')


def _find_auto_subtitle(video_path: Path, language: str) -> Optional[Path]:
    p = _auto_subtitle_path(video_path, language)
    return p if p.exists() else None


def _try_translate_fallback(video_path: Path, language: str,
                            translator) -> Optional[Path]:
    """Machine-translate the English subtitle into .<lang>.auto.srt.

    Returns the written path, or None when translation isn't applicable
    (no translator, non-Chinese target, no usable English .srt, or the
    DeepL call failed).
    """
    if translator is None or language not in ('zho', 'zh', 'zho-Hans', 'zho-Hant'):
        return None
    eng_sub = _find_existing_subtitle(video_path, 'eng')
    if eng_sub is None:
        eng_sub = _find_existing_subtitle(video_path, 'en')
    if eng_sub is None or eng_sub.suffix.lower() != '.srt':
        return None
    auto_path = _auto_subtitle_path(video_path, language)
    try:
        translator.translate_srt(eng_sub, auto_path)
    except Exception as e:
        logger.error(f"Translation failed for {video_path.name}: {e}")
        auto_path.unlink(missing_ok=True)
        return None
    _mark_as_synced(auto_path)
    _mark_as_machine_translated(auto_path)
    return auto_path


def _process_video(video_path: Path, languages: List[str], args, config, downloader, engine, translator=None):
    """Download and sync missing subtitles for a single video."""
    show_progress = args.debug and not args.no_progress
    statuses = []
    video_duration = _probe_video_duration(video_path)

    for language in languages:
        if not args.debug:
            print(f"→ {video_path.name}: {language}", flush=True)
        existing_path = _find_existing_subtitle(video_path, language)

        # If a synced subtitle already exists, skip it unless force — but first
        # check it actually covers the whole video (fansubs are sometimes
        # truncated mid-film).
        if existing_path and not args.force and _is_already_synced(existing_path):
            if _is_subtitle_complete(existing_path, video_duration):
                statuses.append((language, 'synced', existing_path))
                continue
            if _is_incomplete_marked(existing_path):
                auto = _find_auto_subtitle(video_path, language)
                if auto is None:
                    auto = _try_translate_fallback(video_path, language, translator)
                statuses.append(
                    (language, 'translated' if auto else 'incomplete',
                     auto or existing_path))
                continue

            # Try to download a more complete replacement. Snapshot the existing
            # file first: subliminal may save the download over the same path.
            last_end = _subtitle_last_end(existing_path)
            original_bytes = existing_path.read_bytes()
            downloaded = downloader.download_subtitles(
                video_path=video_path,
                languages=[language],
                min_score=args.min_score or config.min_score,
                force=True,
                download_multiple=False,
            )
            accepted = False
            if downloaded:
                cand_path, _cand_lang = downloaded[0]
                same_file = cand_path.resolve() == existing_path.resolve()
                try:
                    cand_end = _subtitle_last_end(cand_path)
                    if cand_end is not None and last_end is not None \
                            and cand_end > last_end + 60:
                        fd, temp_path = tempfile.mkstemp(suffix='.srt', dir=str(video_path.parent))
                        os.close(fd)
                        temp_output = Path(temp_path)
                        try:
                            result = _sync_with_fallback(
                                engine, video_path, cand_path, temp_output, args, config, show_progress)
                            if result.success:
                                temp_output.replace(existing_path)
                                _mark_as_synced(existing_path)
                                if _is_subtitle_complete(existing_path, video_duration):
                                    _clear_incomplete(existing_path)
                                    statuses.append((language, 'synced', existing_path))
                                else:
                                    _mark_incomplete(
                                        existing_path,
                                        _subtitle_last_end(existing_path), video_duration)
                                    statuses.append((language, 'incomplete', existing_path))
                                accepted = True
                        finally:
                            temp_output.unlink(missing_ok=True)
                finally:
                    if not same_file:
                        cand_path.unlink(missing_ok=True)
            if not accepted:
                if downloaded and cand_path.resolve() == existing_path.resolve():
                    # Download overwrote the synced file; restore it
                    existing_path.write_bytes(original_bytes)
                _mark_incomplete(existing_path, last_end, video_duration)
                auto = _try_translate_fallback(video_path, language, translator)
                if auto is not None:
                    statuses.append((language, 'translated', auto))
                else:
                    statuses.append((language, 'incomplete', existing_path))
            continue

        # If a pre-existing subtitle exists but is not synced, sync it in place
        if existing_path and (args.force or not _is_already_synced(existing_path)):
            from tempfile import mkstemp
            output_path = existing_path.with_suffix('.srt')
            fd, temp_path = mkstemp(suffix='.srt', dir=str(existing_path.parent))
            os.close(fd)
            temp_output = Path(temp_path)
            
            try:
                result = _sync_with_fallback(engine, video_path, existing_path, temp_output, args, config, show_progress)
                
                if result.success:
                    # Remove old marker if present (it will be recreated below)
                    _sync_marker_path(existing_path).unlink(missing_ok=True)
                    if existing_path != output_path:
                        existing_path.unlink(missing_ok=True)
                    temp_output.replace(output_path)
                    _mark_as_synced(output_path)
                    statuses.append((language, 'synced', output_path))
                else:
                    statuses.append((language, 'sync_failed', output_path))
            except KeyboardInterrupt:
                print(_yellow("\n⚠ Interrupted during sync"))
                temp_output.unlink(missing_ok=True)
                raise
            finally:
                temp_output.unlink(missing_ok=True)
            continue
        
        # Download subtitle for this language
        downloaded = downloader.download_subtitles(
            video_path=video_path,
            languages=[language],
            min_score=args.min_score or config.min_score,
            force=args.force,
            download_multiple=False,
        )
        
        if not downloaded:
            # Fallback: machine-translate from an existing English subtitle
            auto = _try_translate_fallback(video_path, language, translator)
            if auto is not None:
                statuses.append((language, 'translated', auto))
                continue
            statuses.append((language, 'not_found', None))
            continue
        
        subtitle_path, lang_code = downloaded[0]
        output_path = video_path.with_suffix(f'.{lang_code}.srt')
        fd, temp_path = tempfile.mkstemp(suffix='.srt', dir=str(output_path.parent))
        os.close(fd)
        temp_output = Path(temp_path)
        
        # Sync the downloaded subtitle
        try:
            result = _sync_with_fallback(engine, video_path, subtitle_path, temp_output, args, config, show_progress)
        except KeyboardInterrupt:
            print(_yellow("\n⚠ Interrupted during sync"))
            temp_output.unlink(missing_ok=True)
            raise
        except Exception:
            temp_output.unlink(missing_ok=True)
            raise
        
        if result.success:
            temp_output.replace(output_path)
            if subtitle_path != output_path:
                subtitle_path.unlink(missing_ok=True)
            _mark_as_synced(output_path)
            statuses.append((lang_code, 'synced', output_path))
        else:
            temp_output.unlink(missing_ok=True)
            statuses.append((lang_code, 'sync_failed', None))
    
    return statuses


def _print_status(video_path: Path, statuses: List[Tuple[str, str, Optional[Path]]]):
    """Print status line for a video with color-coded language statuses."""
    status_parts = []
    for language, status, path in statuses:
        lang = language.upper()
        if status == 'synced':
            status_parts.append(_green(f"{lang} ✓"))
        elif status == 'existing':
            status_parts.append(_green(f"{lang} existing"))
        elif status == 'not_found':
            status_parts.append(_yellow(f"{lang} not found"))
        elif status == 'incomplete':
            status_parts.append(_yellow(f"{lang} incomplete"))
        elif status == 'sync_failed':
            status_parts.append(_red(f"{lang} sync failed"))
        elif status == 'translated':
            status_parts.append(_yellow(f"{lang} auto"))
        else:
            status_parts.append(_red(f"{lang} {status}"))
    
    print(f"{video_path.name}: {', '.join(status_parts)}")


def main_command(args):
    """Handle the main command - sync or download based on inputs."""
    logger = logging.getLogger(__name__)
    
    # Load config
    config_path = Path(args.config) if args.config else None
    config = Config.load(config_path)
    
    video_path = Path(args.video)
    if not video_path.exists():
        logger.error(f"Video file or directory not found: {video_path}")
        return 1
    
    # If subtitle file provided, sync it
    if args.input:
        if not video_path.is_file():
            logger.error(f"Input subtitle mode requires a video file, not a directory: {video_path}")
            return 1
        
        subtitle_path = Path(args.input)
        if not subtitle_path.exists():
            logger.error(f"Subtitle file not found: {subtitle_path}")
            return 1
        
        logger.info(f"Syncing: {subtitle_path} to {video_path}")
        
        # Determine output path
        if args.output:
            output_path = Path(args.output)
        else:
            # Default: video.srt
            output_path = video_path.with_suffix('.srt')
            
            # If input is video.srt, rename original to video.srt.timestamp
            if subtitle_path == output_path:
                timestamp = datetime.now().strftime('%Y%m%d%H%M%S')
                backup_path = subtitle_path.with_suffix(f'.srt.{timestamp}')
                logger.info(f"Backing up original to: {backup_path}")
                subtitle_path.rename(backup_path)
        
        # Initialize engine
        engine = FFSubsyncEngine()
        if not engine.is_available():
            logger.error("ffsubsync is not installed. Install with: pip install ffsubsync")
            return 1
        
        show_progress = args.debug and not args.no_progress
        
        # Perform synchronization
        result = _sync_with_fallback(engine, video_path, subtitle_path, output_path, args, config, show_progress)
        
        if args.debug:
            print()  # New line after progress
        
        # Analyze confidence
        analyzer = ConfidenceAnalyzer(manual_review_threshold=args.confidence_threshold or config.confidence_threshold)
        confidence_report = analyzer.analyze([result])
        
        # Generate report
        report_generator = ReportGenerator()
        if args.report:
            report_path = Path(args.report)
            report_generator.save_json_report(result, confidence_report, report_path)
            logger.info(f"Report saved to: {report_path}")
        
        # Print summary
        if args.debug:
            print("\n" + "="*60)
            print("SYNCHRONIZATION COMPLETE")
            print("="*60)
            print(f"Success: {result.success}")
            print(f"Output: {output_path}")
            print(f"Offset: {result.offset_seconds:.2f}s")
            print(f"Framerate scale: {result.framerate_scale_factor:.4f}")
            print(f"Confidence: {confidence_report.overall_confidence:.2%}")
            print(f"Problem type: {confidence_report.problem_classification}")
            print(f"Manual review needed: {confidence_report.requires_manual_review}")
            print("="*60)
            
            if confidence_report.requires_manual_review:
                logger.warning("Low confidence - manual review recommended")
            
            # Print viewing commands
            print("\nTo view with subtitles:")
            print(f"  VLC: vlc \"{video_path}\" --sub-file=\"{output_path}\"")
            print(f"  IINA: iina \"{video_path}\" --mpv-sub-file=\"{output_path}\"")
        else:
            # Simplified output
            if result.success:
                print(_green(f"✓ Synced: {output_path}"))
            else:
                print(_red(f"✗ Sync failed: {output_path}"))
        
        return 0 if result.success else 1
    
    # No subtitle provided - download and sync
    else:
        # Initialize downloader
        downloader = SubtitleDownloader(providers=args.providers or config.providers)
        if not downloader.is_available():
            print(_red("✗ Error: subliminal is not installed. Install with: pip install subliminal"))
            return 1
        
        # Initialize engine
        engine = FFSubsyncEngine()
        if not engine.is_available():
            print(_red("✗ Error: ffsubsync is not installed. Install with: pip install ffsubsync"))
            return 1
        
        # Initialize DeepL translator if --translate is requested and an API key is available
        translator = None
        if args.translate:
            deepl_key = config.get_deepl_api_key()
            if deepl_key:
                translator = DeepLTranslator(deepl_key)
            else:
                print(_yellow("⚠ --translate specified but DEEPL_API_KEY is not set"))
        
        # Get effective languages
        languages = config.get_effective_languages(args.languages)
        
        # Determine videos to process
        if video_path.is_dir():
            video_exts = {'.mp4', '.m4v', '.mkv', '.avi', '.mov', '.ts'}
            def _is_hidden_path(p: Path) -> bool:
                return any(part.startswith('.') for part in p.parts)
            video_files = sorted([
                p for p in video_path.rglob('*')
                if p.suffix.lower() in video_exts and not _is_hidden_path(p)
            ])
            if not video_files:
                print(_yellow("No video files found in directory"))
                return 0
        else:
            video_files = [video_path]
        
        # Process each video
        overall_success = True
        for current_video in video_files:
            if args.debug:
                logger.info(f"Processing: {current_video}")
            
            statuses = _process_video(current_video, languages, args, config, downloader, engine, translator)
            _print_status(current_video, statuses)
            
            # If any failed, mark overall as not fully successful
            if any(status in ('not_found', 'sync_failed') for _, status, _ in statuses):
                overall_success = False
        
        return 0 if overall_success else 0  # Return 0 so partial results don't abort batch


def main():
    """Main CLI entry point."""
    parser = argparse.ArgumentParser(
        description="Captioner: Intelligent subtitle synchronization orchestrator",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # Download and sync subtitles (default)
  captioner video.mp4
  captioner video.mp4 -l zho eng
  captioner video.mp4 --force
  
  # Process all video files in a directory (mp4, m4v, mkv, avi, mov, ts)
  captioner /path/to/movies/
  
  # Machine-translate missing Chinese subtitles from existing English subtitles
  captioner /path/to/movies/ --translate
  
  # Sync existing subtitle
  captioner video.mp4 -i subtitles.srt
  captioner video.mp4 -i subtitles.srt -o synced.srt
  captioner video.mp4 -i subtitles.srt --report report.json
        """
    )
    
    parser.add_argument(
        "video",
        help="Video file or directory of video files (mp4, m4v, mkv, avi, mov, ts)"
    )
    
    parser.add_argument(
        "-i", "--input",
        help="Input subtitle file to synchronize (if not provided, will download)"
    )
    
    parser.add_argument(
        "-o", "--output",
        help="Output subtitle file (default: input.synced.srt or video.synced.srt)"
    )
    
    parser.add_argument(
        "-l", "--languages",
        nargs="+",
        help="Language codes for download (e.g., zho eng). Default: Chinese > English"
    )
    
    parser.add_argument(
        "-p", "--providers",
        nargs="+",
        choices=["opensubtitles", "opensubtitlescom", "podnapisi", "tvsubtitles", "addic7ed"],
        help="Subtitle providers to use (default: all)"
    )
    
    parser.add_argument(
        "-m", "--min-score",
        type=int,
        default=0,
        help="Minimum subtitle score (0-100, default: 0)"
    )
    
    parser.add_argument(
        "-f", "--force",
        action="store_true",
        help="Force download even if subtitle already exists"
    )
    
    parser.add_argument(
        "--max-offset-seconds",
        type=int,
        default=300,
        help="Maximum offset to search in seconds (default: 300)"
    )
    
    parser.add_argument(
        "--vad",
        choices=["webrtc", "subs_then_webrtc", "silero", "auditok", "subs_then_auditok"],
        default="subs_then_webrtc",
        help="Voice activity detection method (default: subs_then_webrtc)"
    )
    
    parser.add_argument(
        "--confidence-threshold",
        type=float,
        default=0.7,
        help="Confidence threshold for manual review flag (default: 0.7)"
    )
    
    parser.add_argument(
        "--report",
        help="Path to save JSON report"
    )
    
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="Disable progress bar"
    )
    
    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable verbose logging"
    )
    
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Enable debug output (more verbose than --verbose)"
    )
    
    parser.add_argument(
        "--translate",
        action="store_true",
        help="Machine-translate missing subtitles from existing English subtitles using DeepL"
    )
    
    parser.add_argument(
        "--config",
        help="Path to config file (default: ~/.config/captioner/config.json)"
    )
    
    args = parser.parse_args()
    
    # Setup logging
    setup_logging(args.verbose, args.debug)
    
    # Execute main command
    try:
        return main_command(args)
    except KeyboardInterrupt:
        print(_yellow("\n⚠ Interrupted by user"))
        return 130


if __name__ == "__main__":
    sys.exit(main())
