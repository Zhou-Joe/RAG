"""Read PowerPoint 97–2003 slide text offline, without running Office or embedded objects."""
import io
import struct
from pathlib import Path

import olefile

from . import document_formats as formats


# MS-PPT record types. See [MS-PPT] sections 2.3, 2.4.14 and 2.9.
_DOCUMENT, _SLIDE, _SLIDE_PERSIST = 1000, 1006, 1011
_TEXT_CHARS, _TEXT_BYTES = 4000, 4008
_SLIDE_LIST, _USER_EDIT, _CURRENT_USER = 4080, 4085, 4086
_PERSIST_DIRECTORY = (6001, 6002)
_DRAWING_CONTAINERS = {1036, 0xF002, 0xF003, 0xF004}  # PPDrawing, Dg, Spgr, Sp
_CLIENT_TEXTBOX = 0xF00D
_INVALID = '无法读取此 PPT，请在 PowerPoint 中另存为 PPTX 或 PDF 后上传。'
_ENCRYPTED = '无法读取加密的 PPT，请先取消密码保护。'


def _record(data, offset):
    if offset + 8 > len(data):
        raise ValueError(_INVALID)
    flags, kind, size = struct.unpack_from('<HHI', data, offset)
    end = offset + 8 + size
    if end > len(data):
        raise ValueError(_INVALID)
    return kind, flags >> 4, data[offset + 8:end], end


def _children(data):
    offset = 0
    while offset < len(data):
        kind, instance, payload, offset = _record(data, offset)
        yield kind, instance, payload


def _current_objects(data, edit):
    """Follow incremental saves newest first. Older offsets must never replace live objects."""
    offsets = {}
    document_id = None
    while edit:
        kind, _, atom, _ = _record(data, edit)
        if kind != _USER_EDIT or len(atom) not in (28, 32):
            raise ValueError(_INVALID)
        if len(atom) == 32 and any(atom[28:]):
            raise ValueError(_ENCRYPTED)
        previous, directory, doc = struct.unpack_from('<III', atom, 8)
        if document_id is None:
            document_id = doc
        if not previous < directory < edit:
            raise ValueError(_INVALID)
        kind, _, entries, end = _record(data, directory)
        if kind not in _PERSIST_DIRECTORY or end > edit:
            raise ValueError(_INVALID)
        index = 0
        while index < len(entries):
            packed, = struct.unpack_from('<I', entries, index)
            start, count = packed & 0xFFFFF, packed >> 20
            index += 4
            if not start or not count or index + 4 * count > len(entries):
                raise ValueError(_INVALID)
            for key in range(start, start + count):
                offset, = struct.unpack_from('<I', entries, index)
                offsets.setdefault(key, offset)
                index += 4
            if len(offsets) > 100_000:
                raise ValueError(_INVALID)
        edit = previous
    return offsets, offsets[document_id]


def _text(kind, payload):
    # TextBytesAtom stores the low bytes of UTF-16 characters with zero high bytes.
    encoding = 'utf-16-le' if kind == _TEXT_CHARS else 'latin-1'
    return '\n'.join(bytes(payload).decode(encoding).replace('\0', '').splitlines()).strip()


def _shape_text(data, depth=0):
    if depth > 64:
        raise ValueError(_INVALID)
    for kind, _, payload in _children(data):
        if kind in _DRAWING_CONTAINERS:
            yield from _shape_text(payload, depth + 1)
        elif kind == _CLIENT_TEXTBOX:
            for atom, _, text in _children(payload):
                if atom in (_TEXT_CHARS, _TEXT_BYTES):
                    yield _text(atom, text)


def _slide_text(data, edit):
    offsets, document = _current_objects(data, edit)
    kind, _, body, _ = _record(data, document)
    if kind != _DOCUMENT:
        raise ValueError(_INVALID)
    # Instance zero is the ordered slide list. Other lists describe masters or notes.
    slides = next((part for kind, instance, part in _children(body)
                   if kind == _SLIDE_LIST and instance == 0), None)
    if slides is None:
        raise ValueError(_INVALID)
    remaining = len(data)
    local = None
    number = 0
    for kind, _, atom in _children(slides):
        if kind == _SLIDE_PERSIST:
            if local is not None:
                yield from ((number, text) for text in _shape_text(local))
            number += 1
            ref, = struct.unpack_from('<I', atom)
            record, _, local, _ = _record(data, offsets[ref])
            # Bound work even when a corrupt list repeatedly points at the same large shape tree.
            remaining -= len(local) + 8
            if record != _SLIDE or remaining < 0:
                raise ValueError(_INVALID)
        elif kind in (_TEXT_CHARS, _TEXT_BYTES) and local is not None:
            yield number, _text(kind, atom)
    if local is not None:
        yield from ((number, text) for text in _shape_text(local))


def _stream(archive, name, size):
    if not archive.exists(name) or not 0 < archive.get_size(name) <= size:
        raise ValueError(_INVALID)
    return memoryview(archive.openstream(name).read())


def _streams(raw):
    try:
        size = len(raw) if isinstance(raw, bytes) else raw.stat().st_size
        with olefile.OleFileIO(io.BytesIO(raw) if isinstance(raw, bytes) else str(raw)) as archive:
            if not archive.exists('EncryptedPackage') and not archive.exists('EncryptionInfo'):
                return (_stream(archive, 'Current User', size),
                        _stream(archive, 'PowerPoint Document', size))
    except (OSError, ValueError, struct.error, IndexError, KeyError, RecursionError, OverflowError) as exc:
        raise ValueError(_INVALID) from exc
    raise ValueError(_ENCRYPTED)


def read_ppt(raw: bytes | Path) -> tuple[str, dict]:
    current, data = _streams(raw)
    try:
        kind, _, atom, _ = _record(current, 0)
        if kind != _CURRENT_USER:
            raise ValueError(_INVALID)
        token, edit = struct.unpack_from('<II', atom, 4)
        if token == 0xF3D1C4DF:
            raise ValueError(_ENCRYPTED)
        if token != 0xE391C05F:
            raise ValueError(_INVALID)

        blocks = []
        last = size = 0
        for number, text in _slide_text(data, edit):
            if not text:
                continue
            if number != last:
                blocks.append(f'## Slide {number}')
                last = number
            size += len(text)
            if size > formats.MAX_TEXT_CHARS:
                raise ValueError('提取内容超过 500 万字符，请拆分文件后上传；未保存截断内容。')
            blocks.append(formats._source_literal(text))
    except (struct.error, KeyError, UnicodeError) as exc:
        raise ValueError(_INVALID) from exc
    if not blocks:
        raise ValueError('PPT 中没有可读取的幻灯片文字，请另存为 PDF 后上传。')
    return formats._checked_text('\n\n'.join(blocks)), {}
