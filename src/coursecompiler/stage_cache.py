"""Small persistent audio/ASR cache; only completed, hashed stages are reusable."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import uuid
import zipfile
from urllib.parse import urlsplit, parse_qsl, urlencode

from .asr import ASRResult
from .media import AudioExtractResult
from .safe_io import safe_path, read_bytes, publish_bytes, relative_path, sha256_file


def _media_identity(url: str) -> str:
    parsed = urlsplit(url)
    transient = {'auth_key', 'token', 'access_token', 'signature', 'sig', 'expires', 'expiration', 'api_key', 'cookie'}
    query = [(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
             if key.lower() not in transient and not key.lower().startswith('x-amz-')]
    return parsed._replace(query=urlencode(query), fragment='').geturl()


_FINGERPRINTS: dict[tuple, str] = {}


def asset_fingerprint(path: str | Path) -> str:
    """Content identity excludes private URL query rotation, never stores URLs.

    A standard package is hashed member by member (its video included), and one
    run asks several times, so the result is reused while the file is unchanged.
    """
    resolved = Path(path).resolve()
    status = resolved.stat()
    key = (str(resolved), status.st_size, status.st_mtime_ns)
    if key not in _FINGERPRINTS:
        if len(_FINGERPRINTS) >= 64:
            _FINGERPRINTS.clear()
        _FINGERPRINTS[key] = _asset_fingerprint(resolved)
    return _FINGERPRINTS[key]


def _asset_fingerprint(path: Path) -> str:
    digest = hashlib.sha256()
    with zipfile.ZipFile(path) as archive:
        from coursecompiler_local.assets import _local_budget, standard_manifest_name
        if standard_manifest_name(archive.namelist()) is None:
            from .external_collector import inspect_browser_export
            details = inspect_browser_export(path)
            return details.get("source_fingerprint") or details["source_sha256"]
        infos = archive.infolist()
        from coursecompiler_local.assets import MAX_MEMBERS
        if len(infos) > MAX_MEMBERS or sum(i.file_size for i in infos) > _local_budget():
            raise ValueError('资产超出安全大小限制')
        names = set()
        for info in sorted(infos, key=lambda i: i.filename):
            if info.is_dir():
                continue
            name = relative_path(info.filename)
            if name in names:
                raise ValueError('资产包含重复成员')
            names.add(name)
            digest.update(name.encode('utf-8') + b'\0')
            with archive.open(info) as source:
                for chunk in iter(lambda: source.read(1024 * 1024), b''):
                    digest.update(chunk)
    return digest.hexdigest()


def source_fingerprint(source: str | Path, *, asset: str | Path | None = None) -> str:
    text = str(source)
    parsed = urlsplit(text)
    digest = hashlib.sha256()
    if parsed.scheme.lower() in {'http', 'https'}:
        # Asset contents and media location bind a browser task. Only signature
        # refresh is ignored; no address is written to public metadata.
        identity = _media_identity(text) if asset else text
        digest.update(identity.encode('utf-8'))
    else:
        with Path(source).open('rb') as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b''):
                digest.update(chunk)
    if asset:
        digest.update(asset_fingerprint(asset).encode())
    return digest.hexdigest()


def local_input_fingerprint(primary: str | Path, **extras: str | Path | None) -> str:
    """Bind a loose local source and explicitly selected ancillary materials."""
    digest = hashlib.sha256(source_fingerprint(primary).encode())
    for role, value in sorted(extras.items()):
        if value is None:
            continue
        candidate = Path(value).expanduser()
        if candidate.is_symlink():
            raise FileNotFoundError(f"本地附加材料不存在或不是安全普通路径: {candidate}")
        path = candidate.resolve()
        if not path.exists():
            raise FileNotFoundError(f"本地附加材料不存在或不是安全普通路径: {path}")
        digest.update(role.encode() + b'\0')
        if path.is_file():
            digest.update(path.name.encode() + b'\0' + source_fingerprint(path).encode())
        elif path.is_dir():
            for item in sorted(path.iterdir(), key=lambda entry: entry.name.casefold()):
                if item.is_symlink() or not item.is_file():
                    continue
                digest.update(item.name.encode() + b'\0' + source_fingerprint(item).encode())
        else:
            raise ValueError(f"本地附加材料不是文件或目录: {path}")
    return digest.hexdigest()


ALIAS_RECORD = 'source-alias.json'


class SourceAlias:
    """Collector source fingerprint -> media cache identity plus a slide snapshot.

    A browser export only yields media after the plugin downloads the whole video.
    Once audio for that export is cached, this record lets a rerun skip the
    download: it stores the media identity the audio cache is keyed by and a
    hashed copy of the standard package's slides (images byte-identical to the
    ones the workspace keeps). No URL is stored; the fingerprint is the
    plugin's, which changes whenever the resource or its slides change.
    """

    def __init__(self, root: Path, lecture_id: str, fingerprint: str):
        if not isinstance(fingerprint, str) or not re.fullmatch('[0-9a-f]{64}', fingerprint):
            raise ValueError('来源指纹无效')
        self.root = Path(root).resolve()
        key = hashlib.sha256(('collector-source:' + fingerprint).encode()).hexdigest()
        self.relative = f'.handouter-cache/{lecture_id}/{key}'
        self.fingerprint = fingerprint

    def load(self) -> dict | None:
        """The verified record, or None when absent or not intact (never raises)."""
        try:
            directory = safe_path(self.root, self.relative, missing=True)
            if not (directory / ALIAS_RECORD).is_file():
                return None
            record = json.loads(read_bytes(self.root, self.relative + '/' + ALIAS_RECORD))
            if (not isinstance(record, dict) or record.get('fingerprint') != self.fingerprint
                    or not re.fullmatch('[0-9a-f]{64}', str(record.get('media_identity', '')))
                    or not isinstance(record.get('files'), dict)):
                return None
            for relative, digest in record['files'].items():
                name = relative_path(relative)
                if not (name == 'slides_meta.json' or name.startswith('images/')):
                    return None
                if sha256_file(self.root, f'{self.relative}/{name}') != digest:
                    return None
            images = directory / 'images'
            present = {'images/' + item.name for item in images.iterdir()} if images.is_dir() else set()
            if present != {name for name in record['files'] if name.startswith('images/')}:
                return None  # An unrecorded extra image would leak into the slides.
            return record
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return None

    def slides(self, record: dict) -> tuple[Path | None, Path | None]:
        directory = safe_path(self.root, self.relative)
        names = record['files']
        images = directory / 'images' if any(name.startswith('images/') for name in names) else None
        meta = directory / 'slides_meta.json' if 'slides_meta.json' in names else None
        return images, meta

    def save(self, media_identity: str, slides_dir: Path | None, slides_meta: Path | None) -> None:
        """Best effort: a failure only means the next rerun downloads again."""
        try:
            directory = safe_path(self.root, self.relative, missing=True)
            if directory.exists():
                shutil.rmtree(directory)
            staging = directory.with_name(directory.name + '.tmp-' + uuid.uuid4().hex)
            files = {}
            try:
                if slides_dir is not None and Path(slides_dir).is_dir():
                    (staging / 'images').mkdir(parents=True)
                    for image in sorted(Path(slides_dir).iterdir()):
                        if image.is_file() and not image.is_symlink():
                            shutil.copyfile(image, staging / 'images' / image.name)
                            files['images/' + image.name] = None
                if slides_meta is not None and Path(slides_meta).is_file():
                    staging.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(slides_meta, staging / 'slides_meta.json')
                    files['slides_meta.json'] = None
                staging.mkdir(parents=True, exist_ok=True)
                for name in files:
                    files[name] = hashlib.sha256((staging / name).read_bytes()).hexdigest()
                (staging / ALIAS_RECORD).write_text(json.dumps(
                    {'fingerprint': self.fingerprint, 'media_identity': media_identity, 'files': files},
                    ensure_ascii=False, indent=2), encoding='utf-8')
                os.rename(staging, directory)
            finally:
                if staging.exists():
                    shutil.rmtree(staging, ignore_errors=True)
        except (OSError, ValueError):
            pass


class MaterialCache:
    def __init__(self, root: Path, lecture_id: str, identity: str, params: dict):
        self.root = root.resolve()
        key = hashlib.sha256(json.dumps([identity, params], sort_keys=True).encode()).hexdigest()
        self.relative = f'.handouter-cache/{lecture_id}/{key}'
        self.directory = safe_path(self.root, self.relative, missing=True)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.record_relative = self.relative + '/stages.json'
        record = safe_path(self.root, self.record_relative, missing=True)
        self.records = json.loads(read_bytes(self.root, self.record_relative)) if record.exists() else {}
        if not isinstance(self.records, dict):
            raise ValueError('缓存完成记录无效；请检查缓存，未自动删除')

    def _get(self, stage: str):
        record = self.records.get(stage)
        if not record:
            return None
        if record.get('status') != 'complete' or not str(record.get('path', '')).startswith(self.relative + '/'):
            raise ValueError('缓存阶段记录无效')
        expected = {record['path']} if stage == 'audio' else {
            record['path'] + '/' + name for name in ('raw.json', 'segments.json', 'transcript.txt')}
        if set(record.get('hashes', {})) != expected:
            raise ValueError('缓存阶段文件清单不完整')
        for relative, digest in record['hashes'].items():
            if not relative.startswith(self.relative + '/'):
                raise ValueError('缓存记录越界')
            if sha256_file(self.root, relative) != digest:
                raise ValueError('缓存文件哈希不匹配；拒绝复用，请查看 cache-status')
        return record

    def _save(self, stage: str, paths: list[Path], metadata: dict):
        hashes = {p.relative_to(self.root).as_posix(): sha256_file(self.root, p.relative_to(self.root).as_posix())
                  for p in paths}
        self.records[stage] = {**metadata, 'hashes': hashes, 'status': 'complete'}
        publish_bytes(self.root, self.record_relative,
                      json.dumps(self.records, ensure_ascii=False, indent=2).encode(), replace=True)

    def has_complete(self, stage: str) -> bool:
        return self._get(stage) is not None

    def audio(self, source, extract):
        record = self._get('audio')
        if record:
            path = safe_path(self.root, record['path'])
            return AudioExtractResult(path, record['duration_ms'], path.stat().st_size, record['mode'])
        output = self.directory / ('audio-' + uuid.uuid4().hex + '.m4a')
        result = extract(source, output)
        self._save('audio', [output], {'path': output.relative_to(self.root).as_posix(),
                   'duration_ms': result.duration_ms, 'mode': result.mode})
        return result

    def asr(self, audio, transcribe, **options):
        record = self._get('asr')
        if record:
            directory = safe_path(self.root, record['path'])
            return ASRResult(directory, directory / 'raw.json', directory / 'segments.json',
                             directory / 'transcript.txt', record['segment_count'], record['timestamp_kind'],
                             record['device'], record['elapsed_seconds'])
        output = self.directory / ('asr-' + uuid.uuid4().hex)
        computed = False
        try:
            result = transcribe(audio, output, **options)
            computed = True
            self._save('asr', [result.raw_path, result.segments_path, result.transcript_path],
                       {'path': output.relative_to(self.root).as_posix(), 'segment_count': result.segment_count,
                        'timestamp_kind': result.timestamp_kind, 'device': result.device,
                        'elapsed_seconds': result.elapsed_seconds})
            return result
        except BaseException:
            # Only this invocation's uncommitted attempt is eligible for cleanup.
            if not computed and output.exists() and not output.is_symlink():
                shutil.rmtree(output)
            raise
