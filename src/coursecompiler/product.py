"""User-facing product helpers for simple input/output directory workflows."""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import re
import shlex
import zipfile
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class AssetIdentity:
    course_title: str | None
    lecture_id: str
    lecture_date: str | None = None
    source_kind: str = "zhiyun_asset_zip"
    has_slides: bool | None = True


@dataclass(frozen=True)
class ProductArtifacts:
    workspace: Path
    exporter_script: Path | None
    prompt: Path
    transcript: Path
    slides: Path
    notes: Path
    expected_notes: dict[str, Path]

    @property
    def expected_note(self) -> Path:
        """Compatibility alias for the first selected deliverable."""
        return next(iter(self.expected_notes.values()))

    def as_dict(self) -> dict[str, Any]:
        from .organization import package_for_workspace
        package = package_for_workspace(self.workspace)
        return {
            "collection": str(package) if package else None,
            "exporter_script": str(self.exporter_script) if self.exporter_script else None,
            "prompt": str(self.prompt),
            "transcript": str(self.transcript),
            "slides": str(self.slides),
            "notes": str(self.notes),
            "expected_note": str(self.expected_note),
            "expected_notes": {mode: str(path) for mode, path in self.expected_notes.items()},
        }


def exporter_script_path() -> Path | None:
    """Return only the script explicitly supplied with the external plugin."""
    from .external_collector import configured_exporter_script
    return configured_exporter_script()


def inspect_asset_zip(asset_zip: str | Path) -> AssetIdentity:
    """Get a browser export's display metadata from its configured plugin."""
    from .external_collector import inspect_browser_export
    details = inspect_browser_export(asset_zip)
    return AssetIdentity(details["course_title"], details.get("source_id") or "browser-" + details["source_sha256"][:12], details["lecture_date"])


def inspect_input_source(source: str | Path, *, source_kind: str | None = None) -> AssetIdentity:
    """Inspect a site ZIP or a direct local audio/media/transcript input."""
    candidate = Path(source).expanduser()
    if candidate.is_symlink():
        raise FileNotFoundError(f"输入不存在或不是普通文件: {candidate}")
    path = candidate.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"输入不存在或不是普通文件: {path}")
    from .importers import (standard_manifest_name, LOCAL_AUDIO_SUFFIXES, LOCAL_MEDIA_SUFFIXES,
                            LOCAL_TRANSCRIPT_SUFFIXES)
    suffix = path.suffix.lower()
    kind = source_kind
    if kind is None and suffix == ".zip":
        with zipfile.ZipFile(path) as archive:
            kind = "local_asset_package" if standard_manifest_name(archive.namelist()) else "zhiyun_asset_zip"
    elif kind is None and suffix in LOCAL_AUDIO_SUFFIXES:
        kind = "local_audio"
    elif kind is None and suffix in LOCAL_MEDIA_SUFFIXES:
        kind = "local_media"
    elif kind is None and suffix in LOCAL_TRANSCRIPT_SUFFIXES:
        kind = "local_transcript"
    if kind == "zhiyun_asset_zip":
        return inspect_asset_zip(path)
    if kind == "local_asset_package":
        from coursecompiler_local.assets import peek
        metadata = peek(path)
        from .stage_cache import asset_fingerprint
        fingerprint = asset_fingerprint(path)
        return AssetIdentity(metadata["course_title"], metadata["lecture_id"] or "local-" + fingerprint[:12],
                             metadata["lecture_date"], kind, metadata["has_slides"])
    allowed = {
        "local_audio": LOCAL_AUDIO_SUFFIXES,
        "local_media": LOCAL_MEDIA_SUFFIXES | LOCAL_AUDIO_SUFFIXES,
        "local_transcript": LOCAL_TRANSCRIPT_SUFFIXES,
    }
    if kind not in allowed or suffix not in allowed[kind]:
        raise ValueError("输入类型与文件扩展名不匹配；请使用受支持的音频、视频、UTF-8 TXT 或资产 ZIP")
    from .stage_cache import source_fingerprint
    fingerprint = source_fingerprint(path)
    return AssetIdentity(path.stem.strip() or None, "local-" + fingerprint[:12], None, kind, False)


def _relative_input(input_dir: str | Path | None, candidate: Path, *, cwd_first: bool | str) -> Path:
    """Resolve a relative input path.

    Command-line users expect paths relative to the current directory, while
    the TUI asks for a file name inside the configured input directory. With
    ``cwd_first`` an existing file under the current directory wins; otherwise
    the input directory is used, and a missing input directory is only an
    error when the file was not found elsewhere.
    """
    local = Path.cwd() / candidate
    if cwd_first == 'fallback':
        # An explicit --input-dir is searched first; the current directory is
        # only a fallback, so a same-named file in cwd never silently wins.
        directory = Path(input_dir if input_dir is not None else ".").expanduser().resolve()
        inside = directory / candidate
        if inside.is_file() or inside.is_symlink() or not (local.is_file() or local.is_symlink()):
            if not directory.is_dir():
                raise NotADirectoryError(f"输入目录不存在或不是目录: {directory}")
            return inside
        return local
    if cwd_first:
        if local.is_file() or local.is_symlink():
            return local
    directory = Path(input_dir if input_dir is not None else ".").expanduser().resolve()
    if not directory.is_dir():
        if cwd_first:
            raise FileNotFoundError(f"输入不存在或不是普通文件: {(Path.cwd() / candidate).resolve()}"
                                    f"（相对路径按当前目录解析；输入目录 {directory} 也不存在）")
        raise NotADirectoryError(f"输入目录不存在或不是目录: {directory}")
    return directory / candidate


def resolve_input_source(input_dir: str | Path, source: str | Path, *, source_kind: str | None = None,
                         cwd_first: bool | str = False) -> Path:
    normalized = normalize_terminal_path(source)
    candidate = Path(normalized)
    if candidate.is_absolute():
        unresolved = candidate
    else:
        unresolved = _relative_input(input_dir, candidate, cwd_first=cwd_first)
    if unresolved.is_symlink():
        raise FileNotFoundError(f"输入不存在或不是普通文件: {unresolved}")
    candidate = unresolved.resolve()
    inspect_input_source(candidate, source_kind=source_kind)
    return candidate


def _strip_matching_quotes(text: str) -> str:
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    return text


def _normalize_windows_terminal_path(text: str) -> str:
    text = _strip_matching_quotes(text.strip())
    if text.lower().startswith("file://"):
        split = urlsplit(text)
        decoded = unquote(split.path)
        if split.netloc and split.netloc.lower() not in {"", "localhost"}:
            return str(PureWindowsPath(f"//{split.netloc}{decoded}"))
        if re.match(r"^/[A-Za-z]:/", decoded):
            decoded = decoded[1:]
        return str(PureWindowsPath(decoded))
    return str(PureWindowsPath(text))


def _normalize_posix_terminal_path(text: str) -> str:
    if text.startswith("file://"):
        split = urlsplit(text)
        text = unquote(split.path)
    else:
        try:
            parsed = shlex.split(text)
        except ValueError:
            parsed = []
        if len(parsed) == 1 and (text[:1] in {"'", '"'} or "\\" in text):
            text = parsed[0]
        else:
            text = _strip_matching_quotes(text)
    return posixpath.expanduser(text)


def normalize_terminal_path(value: str | Path, *, platform_name: str | None = None) -> str:
    """Normalize a path pasted or dropped by common macOS/Windows terminals."""
    text = str(value).strip()
    if not text:
        return ""
    platform_key = (platform_name or os.name).lower()
    if platform_key in {"nt", "windows", "win32"}:
        return _normalize_windows_terminal_path(text)
    return _normalize_posix_terminal_path(text)


def normalize_dropped_path(value: str | Path) -> str:
    """Backward-compatible alias for older callers/tests."""
    return normalize_terminal_path(value)


def discover_asset_zips(input_dir: str | Path) -> list[Path]:
    directory = Path(input_dir).expanduser()
    if not directory.is_dir():
        raise NotADirectoryError(f"输入目录不存在或不是目录: {directory}")
    return sorted(
        (path for path in directory.iterdir() if path.is_file() and path.suffix.lower() == ".zip"),
        key=lambda path: (-path.stat().st_mtime_ns, path.name.casefold()),
    )


def resolve_asset_zip(input_dir: str | Path = ".", asset: str | Path | None = None, *,
                      cwd_first: bool = False) -> Path:
    if asset is not None and str(asset).strip():
        normalized = normalize_terminal_path(asset)
        candidate = Path(normalized)
        if candidate.is_absolute():
            candidate = candidate.resolve()
        else:
            candidate = _relative_input(input_dir, candidate, cwd_first=cwd_first).resolve()
        if not candidate.is_file() or candidate.suffix.lower() != ".zip":
            raise FileNotFoundError(f"找不到资产 ZIP: {candidate}")
        return candidate

    directory = Path(input_dir).expanduser().resolve()
    if not directory.is_dir():
        raise NotADirectoryError(f"输入目录不存在或不是目录: {directory}")
    candidates = discover_asset_zips(directory)
    if not candidates:
        raise FileNotFoundError(f"输入目录没有 ZIP: {directory}")
    if len(candidates) > 1:
        names = ", ".join(path.name for path in candidates[:8])
        extra = " …" if len(candidates) > 8 else ""
        raise ValueError(f"输入目录有多个 ZIP，请明确选择资产文件: {names}{extra}")
    return candidates[0]


def product_artifacts(workspace: str | Path) -> ProductArtifacts:
    from .organization import resolve_workspace, package_for_workspace
    root = resolve_workspace(workspace)
    package = package_for_workspace(root)
    state_path = root / "state.json"
    if not state_path.is_file():
        raise FileNotFoundError(f"工作区缺少 state.json: {root}")
    state: dict[str, Any] = json.loads(state_path.read_text(encoding="utf-8"))
    handoff = state.get("handoff")
    if not isinstance(handoff, dict) or handoff.get("status") != "ready":
        raise ValueError("工作区还没有可用 Prompt")
    raw_outputs = handoff.get("expected_outputs")
    if isinstance(raw_outputs, dict) and raw_outputs:
        expected_outputs = {
            str(mode): root / str(relative)
            for mode, relative in raw_outputs.items()
            if isinstance(mode, str) and isinstance(relative, str) and relative
        }
    else:
        expected = handoff.get("expected_output")
        if not isinstance(expected, str) or not expected:
            raise ValueError("handoff 缺少 expected_output(s)")
        expected_outputs = {str(handoff.get("mode") or "deep"): root / expected}
    if not expected_outputs:
        raise ValueError("handoff 没有有效 expected_outputs")
    return ProductArtifacts(
        workspace=root,
        exporter_script=exporter_script_path(),
        prompt=root / str(handoff.get("prompt_path", "handoff/PROMPT.md")),
        transcript=root / "transcript" / "transcript.txt",
        slides=root / "slides" / "images",
        notes=(package / '成果/notes') if package else root / "notes",
        expected_notes=({mode: package / '成果' / path.relative_to(root)
                         for mode, path in expected_outputs.items()} if package else expected_outputs),
    )
