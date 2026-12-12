"""Read a PowerPoint Open XML package in slide order without running Office.

Follow only slide content and embedded image/chart/diagram relationships. Notes,
comments, external links, macros and attached documents are never opened.
"""
import base64
import hashlib
import html
import io
import posixpath
import zipfile
import zlib
from pathlib import Path, PurePosixPath
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from .document_formats import MAX_TEXT_CHARS, _checked_text, _source_literal

MAX_PARTS = 5000
# A valid 100 MiB deck can be larger after decompression.
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
MAX_XML_BYTES = 12 * 1024 * 1024
INVALID = 'PPTX 文件损坏或格式不受支持，请用 PowerPoint 重新另存为 .pptx。'
ENCRYPTED = '无法读取加密的 PowerPoint 文件，请先取消密码保护。'
TOO_BIG = 'PPTX 解压内容过大，请拆分后上传。'
EMPTY = '演示文稿没有可读取的文字或图片，请导出为 PDF 后上传。'
TOO_LONG = '演示文稿内容过多，请拆分后上传。'


class _TreeBuilder(ET.TreeBuilder):
    def doctype(self, name, pubid, system):
        raise ValueError(INVALID)


def _local(node):
    return node.tag.rsplit('}', 1)[-1]


def _rel(node, name='id'):
    # sldId has both a numeric id and a namespaced r:id. Accept Strict OOXML too.
    return next((v for k, v in node.attrib.items() if k.endswith('}' + name)), '')


def _paragraph(node):
    parts = []
    for run in node:
        if _local(run) == 'br':
            parts.append('\n')
        elif _local(run) in ('r', 'fld'):
            parts.append(run.findtext('{*}t', ''))
    return ''.join(parts).strip()


def _table(node):
    rows = []
    for row in node.findall('{*}tr'):
        cells = []
        for cell in row.findall('{*}tc'):
            text = '<br>'.join(html.escape(_paragraph(p)) for p in cell.findall('{*}txBody/{*}p'))
            cells.append('<td>' + text.replace('\n', '<br>') + '</td>')
        rows.append('<tr>' + ''.join(cells) + '</tr>')
    return '<table>' + ''.join(rows) + '</table>' if rows else ''


def _chart(node):
    """Use only labels and cached values saved in the chart, never its workbook."""
    for title in node.findall('.//{*}title'):
        labels = [n.text for n in title.iter() if _local(n) in ('t', 'v') and n.text]
        if labels:
            yield _source_literal(' '.join(labels))
    for series in node.findall('.//{*}ser'):
        name = series.findtext('{*}tx//{*}v', '')
        if name:
            yield _source_literal(name)
        categories = {}
        for part in series:
            if _local(part) in ('cat', 'xVal'):
                categories = {p.get('idx'): p.findtext('{*}v', '') for p in part.findall('.//{*}pt')}
            elif _local(part) in ('val', 'yVal'):
                for point in part.findall('.//{*}pt'):
                    label = categories.get(point.get('idx'), '')
                    value = point.findtext('{*}v', '')
                    yield _source_literal((label + ' ' + value).strip())


class _Deck:
    def __init__(self, archive, include_images):
        self.archive = archive
        self.include_images = include_images
        self.has_images = False
        parts = archive.infolist()
        if len(parts) > MAX_PARTS or sum(p.file_size for p in parts) > MAX_EXPANDED_BYTES:
            raise ValueError(TOO_BIG)
        if any(p.flag_bits & 1 for p in parts):
            raise ValueError(ENCRYPTED)
        if any(p.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for p in parts):
            raise ValueError(INVALID)
        self.names = set(archive.namelist())
        if len(self.names) != len(parts):
            raise ValueError(INVALID)
        self.remaining = MAX_EXPANDED_BYTES
        self.files = {}
        self.images = {}

    def read(self, path):
        # Count repeated references too. Never unpack a path onto the filesystem.
        self.remaining -= self.archive.getinfo(path).file_size
        if self.remaining < 0:
            raise ValueError(TOO_BIG)
        return self.archive.read(path)

    def xml(self, path):
        if self.archive.getinfo(path).file_size > MAX_XML_BYTES:
            raise ValueError(TOO_BIG)
        return ET.fromstring(self.read(path), parser=ET.XMLParser(target=_TreeBuilder()))

    def relationships(self, path):
        folder, filename = posixpath.split(path)
        rels = posixpath.join(folder, '_rels', filename + '.rels')
        result = {}
        if rels in self.names:
            for item in self.xml(rels):
                if item.get('TargetMode', 'Internal') != 'Internal':
                    continue
                target = unquote(item.get('Target', ''))
                path = posixpath.normpath(posixpath.join(folder, target)).lstrip('/')
                if path.startswith('ppt/') and path in self.names:
                    result[item.get('Id')] = path
        return result

    def image(self, path):
        if path in self.files:
            return self.files[path]
        suffix = PurePosixPath(path).suffix.lower()
        if not path.startswith('ppt/media/'):
            return ''
        self.has_images = True
        if not self.include_images or suffix not in ('.png', '.jpg', '.jpeg', '.webp'):
            return ''
        raw = self.read(path)
        # A relationship alone does not establish that this is an inline bitmap.
        signatures = {'.png': b'\x89PNG\r\n\x1a\n', '.jpg': b'\xff\xd8', '.jpeg': b'\xff\xd8', '.webp': b'RIFF'}
        if not raw.startswith(signatures[suffix]) or (suffix == '.webp' and raw[8:12] != b'WEBP'):
            return ''
        name = hashlib.sha256(raw).hexdigest() + suffix
        mime = 'jpeg' if suffix == '.jpg' else suffix[1:]
        self.images[name] = 'data:image/' + mime + ';base64,' + base64.b64encode(raw).decode('ascii')
        self.files[path] = '![](images/' + name + ')'
        return self.files[path]

    def blocks(self, slide, rels):
        # Walk in drawing order, including grouped shapes. A table consumes its
        # children here so its text never appears a second time as paragraphs.
        stack = [slide]
        while stack:
            node = stack.pop()
            kind = _local(node)
            if kind == 'p':
                yield _source_literal(_paragraph(node))
            elif kind == 'tbl':
                yield _table(node)
            elif kind == 'blip':
                yield self.image(rels.get(_rel(node, 'embed'), ''))
            elif kind == 'chart':
                target = rels.get(_rel(node), '')
                if target.startswith('ppt/charts/'):
                    yield from _chart(self.xml(target))
            elif kind == 'relIds':
                target = rels.get(_rel(node, 'dm'), '')
                if target.startswith('ppt/diagrams/'):
                    for para in self.xml(target).findall('.//{*}p'):
                        yield _source_literal(_paragraph(para))
            elif kind == 'AlternateContent':
                # The fallback often repeats the same text as an Office extension.
                if len(node):
                    stack.append(node[0])
            elif kind not in ('extLst', 'timing', 'transition', 'oleObj'):
                stack.extend(reversed(node))

    def markdown(self):
        main = 'ppt/presentation.xml'
        ids = self.xml(main).find('{*}sldIdLst')
        if ids is None:
            raise ValueError(INVALID)
        links = self.relationships(main)
        used = set()
        sections = []
        length = 0
        for number, entry in enumerate(ids.findall('{*}sldId'), 1):
            path = links.get(_rel(entry), '')
            if not path.startswith('ppt/slides/') or path in used:
                raise ValueError(INVALID)
            used.add(path)
            slide = self.xml(path)
            content = slide.find('{*}cSld')
            if _local(slide) != 'sld' or content is None:
                raise ValueError(INVALID)
            blocks = []
            for block in self.blocks(content, self.relationships(path)):
                if block:
                    length += len(block) + 2
                    if length > MAX_TEXT_CHARS:
                        raise ValueError(TOO_LONG)
                    blocks.append(block)
            if blocks:
                # ## is EnGenie's chunk boundary. Keep the source numbering even
                # when the previous slide was blank or contained only a video.
                sections.append(f'## Slide {number}\n\n' + '\n\n'.join(blocks))
        if not sections:
            raise ValueError(EMPTY)
        return _checked_text('\n\n'.join(sections)), self.images if self.include_images else self.has_images


def read_pptx(raw: bytes | Path, *, include_images=True):
    try:
        with (io.BytesIO(raw) if isinstance(raw, bytes) else raw.open('rb')) as source:
            # The encrypted OOXML container uses OLE directory entries aligned to 128 bytes.
            if source.read(8) == b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1':
                source.seek(0)
                marker = 'EncryptedPackage'.encode('utf-16le')
                if any(marker in block for block in iter(lambda: source.read(65536), b'')):
                    raise ValueError(ENCRYPTED)
            with zipfile.ZipFile(source) as archive:
                return _Deck(archive, include_images).markdown()
    except (zipfile.BadZipFile, zipfile.LargeZipFile, LookupError, ET.ParseError,
            NotImplementedError, zlib.error, EOFError, OSError) as exc:
        raise ValueError(INVALID) from exc
