"""Offline PowerPoint tests with real CFB streams and deterministic MS-PPT records."""
import struct
from unittest.mock import patch

from django.test import SimpleTestCase

from kb.md2html import md_to_html
from kb.ppt_binary import read_ppt
from kb.tests.test_document_formats import msg_payload as compound_document


def record(kind, body, instance=0, *, container=False):
    flags = (instance << 4) | (15 if container else 0)
    return struct.pack('<HHI', flags, kind, len(body)) + body


def shape(text):
    textbox = record(3999, bytes(4)) + record(4000, text.encode('utf-16-le'))
    child = record(0xF00D, textbox)
    for kind in (0xF004, 0xF003, 0xF002, 1036):
        child = record(kind, child, container=True)
    return child


def ppt_payload(*, blank=False, encrypted=False, bad_ref=False, cycle=False):
    """The last incremental edit moves a slide. Its earlier content is still in the file."""
    def slide_ref(key):
        return record(1011, struct.pack('<I', key) + bytes(16))

    outline = slide_ref(3) + (b'' if blank else record(3999, bytes(4)) + record(4008, b'Caf\xe9'))
    outline += slide_ref(99 if bad_ref else 2)
    notes = slide_ref(4) + record(4000, 'Presenter notes'.encode('utf-16-le'))
    document = record(1000, record(4080, notes, 2, container=True)
                      + record(4080, outline, container=True), container=True)
    stream = bytearray()

    def add(value):
        start = len(stream)
        stream.extend(value)
        return start

    def edit(directory, previous):
        return record(4085, bytes(8) + struct.pack('<III', previous, directory, 1) + bytes(8))

    offsets = [add(document),
               add(record(1006, b'' if blank else shape('结束'), container=True)),
               add(record(1006, shape('Obsolete slide text'), container=True)),
               add(record(1008, shape('Speaker only'), container=True))]
    directory = add(record(6002, struct.pack('<5I', (4 << 20) | 1, *offsets)))
    previous = add(edit(directory, 0))
    current = add(record(1006, b'' if blank else shape('报告\r更新\v![x](https://example.org)'), container=True))
    delta = add(record(6002, struct.pack('<II', (1 << 20) | 3, current)))
    latest = add(edit(delta, len(stream) if cycle else previous))
    token = 0xF3D1C4DF if encrypted else 0xE391C05F
    user = record(4086, struct.pack('<III', 20, token, latest) + bytes(12))
    return compound_document({'Current User': user, 'PowerPoint Document': bytes(stream)})


class LegacyPresentationTests(SimpleTestCase):
    def test_current_slides_in_presentation_order_without_notes_or_stale_text(self):
        md, images = read_ppt(ppt_payload())
        self.assertEqual(md, '## Slide 1\n\nCafé\n\n报告\n更新\n' + r'\!\[x\]\(https://example.org\)'
                         + '\n\n## Slide 2\n\n结束')
        self.assertNotIn('<img', md_to_html(md))
        self.assertEqual(images, {})

    def test_reject_unreadable_or_dangling_records_without_partial_text(self):
        for raw in (b'Not PowerPoint', compound_document({'WordDocument': b'Word'}),
                    ppt_payload(cycle=True), ppt_payload(bad_ref=True)):
            with self.assertRaisesMessage(ValueError, 'PPTX 或 PDF'):
                read_ppt(raw)

    def test_encrypted_and_image_only_slides_supply_next_steps(self):
        with self.assertRaisesMessage(ValueError, '取消密码保护'):
            read_ppt(ppt_payload(encrypted=True))
        with self.assertRaisesMessage(ValueError, '另存为 PDF'):
            read_ppt(ppt_payload(blank=True))

    def test_text_limit_applies_across_slides(self):
        with patch('kb.document_formats.MAX_TEXT_CHARS', 35):
            with self.assertRaisesMessage(ValueError, '提取内容超过'):
                read_ppt(ppt_payload())
