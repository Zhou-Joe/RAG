"""kb.pdf_pages：PDFium（pypdfium2）替代 PyMuPDF 后的整页渲染、页文本与字符级定位框。"""
import io
import random
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from django.test import SimpleTestCase
from PIL import Image

from kb import pdf_pages
from kb.pdf_pages import (
    PdfError, PdfPages, PdfPasswordError, _characters, _line_hits, _lines, render_page_jpeg, render_page_png,
)
from kb.ocr_geometry import label_fields
from kb.tests.pdf_samples import build_pdf, encrypted_pdf, title_block_pdf

CODE = 'SDLDWARMV0222'
PATTERN = re.compile(r'(?<![A-Z0-9])' + CODE + r'(?![A-Z0-9])', re.I)


def ink(png):
    """位图里深色墨迹的包围盒（像素）与位图尺寸。"""
    with Image.open(io.BytesIO(png)) as image:
        return image.convert('L').point(lambda value: 255 if value < 128 else 0).getbbox(), image.size


class RenderTests(SimpleTestCase):
    def test_png_is_capped_at_2x_and_2400px(self):
        png = render_page_png(build_pdf([{'text': [(70, 70, 'hello', 11)]}]), 0)
        self.assertTrue(png.startswith(b'\x89PNG'))
        with Image.open(io.BytesIO(png)) as image:
            self.assertEqual(image.size, (1190, 1684))
        with Image.open(io.BytesIO(render_page_png(build_pdf([{'size': (3000, 1000)}]), 0))) as image:
            self.assertEqual(image.size, (2400, 800))

    def test_jpeg_fits_max_side_and_respects_scale_cap(self):
        with Image.open(io.BytesIO(render_page_jpeg(build_pdf([{'size': (3000, 1000)}]), 0, 1024))) as image:
            self.assertEqual(image.format, 'JPEG')
            self.assertEqual(image.size, (1024, 342))
        with Image.open(io.BytesIO(render_page_jpeg(build_pdf([{'size': (100, 100)}]), 0, 1024))) as image:
            self.assertEqual(image.size, (1024, 1024))
        with Image.open(io.BytesIO(render_page_jpeg(build_pdf([{'size': (100, 100)}]), 0, 1536, scale_cap=1.5))) as image:
            self.assertEqual(image.size, (150, 150))

    def test_visible_page_follows_rotation_and_crop_box(self):
        with PdfPages(build_pdf([{'crop': (60, 600, 500, 760)}])) as pdf:
            self.assertEqual(pdf._page(0).get_size(), (440, 160))
        with PdfPages(build_pdf([{'rotate': 90}])) as pdf:
            self.assertEqual(pdf._page(0).get_size(), (842, 595))
        png = render_page_png(build_pdf([{'image': [(70, 842 - 160, 100, 60, (255, 0, 0))]}]), 0)
        with Image.open(io.BytesIO(png)) as image:
            red, green, blue = image.convert('RGB').getpixel((240, 260))
        self.assertEqual((red, green, blue), (255, 0, 0))
        self.assertEqual(ink(png)[0], (140, 200, 340, 320))

    def test_view_region_matches_displayed_coordinates_after_rotation_and_crop(self):
        for angle in (0, 90, 180, 270):
            data = build_pdf([{'size': (640, 480), 'rotate': angle, 'crop': (40, 40, 600, 440),
                               'image': [(80, 300, 110, 100, (255, 0, 0))]}])
            with PdfPages(data) as pdf:
                full = pdf.render(0, image_format='PNG', max_side=560)
                (x, y, right, bottom), (w, h) = ink(full)
                region = [x*1000/w, y*1000/h, right*1000/w, bottom*1000/h]
                png = pdf.render(0, image_format='PNG', max_side=700, region=region)
                with Image.open(io.BytesIO(png)) as view:
                    self.assertGreaterEqual(max(view.size), 698)
                    self.assertLessEqual(max(view.size), 700)
                    for dx, dy in ((.1, .1), (.9, .9)):
                        self.assertEqual(view.convert('RGB').getpixel((int(dx*view.width), int(dy*view.height))),
                                         (255, 0, 0))

    def test_text_layer_and_images(self):
        data = build_pdf([{'text': [(70, 70, 'Inspection complete. Pressure 42 kPa.', 11)]},
                         {'image': [(0, 0, 595, 842)]}, {}])
        with PdfPages(data) as pdf:
            self.assertEqual(len(pdf), 3)
            self.assertEqual(pdf.page_text(0), 'Inspection complete. Pressure 42 kPa.')
            self.assertEqual(pdf.page_text(1), '')  # 扫描页：没有文字层
            self.assertEqual([pdf.page_has_images(number) for number in range(3)], [False, True, False])

    def test_multiline_text_keeps_line_breaks(self):
        data = build_pdf([{'text': [(70, 70, 'First line.', 11), (70, 90, 'Second line.', 11), (70, 130, 'New paragraph.', 11)]}])
        with PdfPages(data) as pdf:
            self.assertEqual(pdf.page_text(0).split(), ['First', 'line.', 'Second', 'line.', 'New', 'paragraph.'])
            self.assertIn('Second line.\n', pdf.page_text(0))


class ErrorTests(SimpleTestCase):
    def test_password_protected_pdf_is_rejected_but_an_owner_lock_alone_is_not(self):
        with self.assertRaises(PdfPasswordError):
            PdfPages(encrypted_pdf('secret', 'owner'))
        with PdfPages(encrypted_pdf('', 'owner')) as pdf:
            self.assertEqual(len(pdf), 1)
            self.assertIn('Encrypted sample.', pdf.page_text(0))

    def test_damaged_files_are_reported_as_pdf_errors(self):
        for payload in (b'', b'hello world', b'%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n'):
            with self.assertRaises(PdfError):
                PdfPages(payload)

    def test_pages_outside_the_document_raise_index_error(self):
        with PdfPages(build_pdf([{}, {}])) as pdf:
            for number in (-1, 2, 99):
                with self.assertRaises(IndexError):
                    pdf.page_text(number)
                with self.assertRaises(IndexError):
                    pdf.render(number, image_format='PNG', max_side=100)

    def test_source_file_is_released_after_use(self):
        # Windows 下句柄不释放，原文就没法替换或删除
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'sample.pdf'
            path.write_bytes(build_pdf([{}]))
            render_page_png(path, 0)
            path.unlink()


class _LockSpy:
    """替下模块里那把锁：记下每一次进 PDFium 的调用，和调用时没拿着锁的。"""

    def __init__(self):
        self.depth, self.calls, self.unlocked = 0, [], []

    def __enter__(self):
        self.depth += 1

    def __exit__(self, *_exc):
        self.depth -= 1

    def note(self, call):
        self.calls.append(call)
        if not self.depth:
            self.unlocked.append(call)


def _fake_pdfium(spy):
    """假的 pypdfium2.PdfDocument：每个方法只报一声自己被调了。"""

    class Bitmap:
        def to_pil(self):
            spy.note('to_pil')
            return Image.new('RGB', (4, 4))

        def close(self):
            spy.note('bitmap.close')

    class TextPage:
        def get_text_range(self, *_args, **_kwargs):
            spy.note('get_text_range')
            return ''

        def close(self):
            spy.note('textpage.close')

    class Page:
        def get_size(self):
            spy.note('get_size')
            return 100.0, 200.0

        def get_cropbox(self):
            spy.note('get_cropbox')
            return 0.0, 0.0, 100.0, 200.0

        def get_rotation(self):
            spy.note('get_rotation')
            return 0

        def render(self, scale=1, may_draw_forms=True, crop=(0, 0, 0, 0)):
            spy.note('render')
            return Bitmap()

        def get_textpage(self):
            spy.note('get_textpage')
            return TextPage()

        def get_objects(self, filter=None, max_depth=15):
            spy.note('get_objects')
            return iter([object()])

        def close(self):
            spy.note('page.close')

    class Document:
        def __init__(self, _source):
            spy.note('open')

        def __len__(self):
            spy.note('len')
            return 3

        def __getitem__(self, _number):
            spy.note('page')
            return Page()

        def close(self):
            spy.note('document.close')

        def init_forms(self):
            spy.note('document.init_forms')

    return Document


class ThreadSafetyTests(SimpleTestCase):
    """PDFium 不是线程安全的，pypdfium2 自己也不加锁。线上每个请求一个线程：文档查看页滚动时，
    同一份原文会被同时打开、同时渲染。进 PDFium 的调用都得排同一把锁。"""

    def test_every_call_into_pdfium_is_made_holding_the_lock(self):
        # 假库只记账：不看时序，每次跑都一样
        spy = _LockSpy()
        with patch.object(pdf_pages, '_PDFIUM_LOCK', spy), \
                patch.object(pdf_pages.pdfium, 'PdfDocument', _fake_pdfium(spy)):
            with pdf_pages.PdfPages('sample.pdf') as pdf:
                len(pdf)
                pdf.render(0, image_format='JPEG', max_side=2000)
                pdf.render(0, image_format='PNG', max_side=2000, region=[50, 100, 500, 700])
                pdf.page_text(0)
                pdf.page_has_images(1)
                pdf.find_text(2, PATTERN, CODE)
            pdf_pages.render_page_jpeg('sample.pdf', 1, max_side=2000)
            pdf_pages.render_page_png('sample.pdf', 2)
            opened = pdf_pages.PdfPages('sample.pdf')
            del opened   # 没用 with：对象被回收时关文档，也在锁里
        self.assertEqual(spy.unlocked, [])
        self.assertEqual([spy.calls[0], spy.calls[-1]], ['open', 'document.close'])
        self.assertEqual(spy.calls.count('open'), spy.calls.count('document.close'))
        for call in ('len', 'page', 'get_size', 'render', 'to_pil', 'get_textpage', 'get_objects', 'get_text_range'):
            self.assertIn(call, spy.calls)
        self.assertGreater(len(spy.calls), 40)

    def test_many_threads_can_read_the_same_pdf_at_once(self):
        # 加锁前这样跑：几百次里坏几百次（Data format error、读非法内存），进程都可能直接退掉
        data = build_pdf([{'text': [(70, 70, f'Page {number}', 11)]} for number in range(6)])
        expected = [render_page_jpeg(data, number, max_side=400) for number in range(6)]
        start = Barrier(8, timeout=30)

        def read(number):
            start.wait()   # 8 个线程一起冲进去
            with PdfPages(data) as pdf:
                return pdf.page_text(number), pdf.render(number, image_format='JPEG', max_side=400)

        with ThreadPoolExecutor(max_workers=8) as pool:
            read_back = list(pool.map(read, [number % 6 for number in range(48)]))
        self.assertEqual([text for text, _image in read_back], [f'Page {number % 6}' for number in range(48)])
        self.assertEqual([image for _text, image in read_back], expected * 8)


class FindTextTests(SimpleTestCase):
    def find(self, spec):
        with PdfPages(build_pdf([spec])) as pdf:
            return pdf.find_text(0, PATTERN, CODE)

    def test_boxes_line_up_with_rendered_pixels_for_every_rotation_and_crop(self):
        for rotate in (0, 90, 180, 270):
            for crop in (None, (60, 600, 500, 760)):
                spec = {'size': (600, 800), 'rotate': rotate, 'text': [(80, 120, CODE, 14)], **({'crop': crop} if crop else {})}
                with PdfPages(build_pdf([spec])) as pdf:
                    (quote, [x0, y0, x1, y1]), = pdf.find_text(0, PATTERN, CODE)
                    self.assertEqual(pdf.text_boxes(0, [CODE]), [[x0, y0, x1, y1]], (rotate, crop))
                    box, (width, height) = ink(pdf.render(0, image_format='PNG', max_side=100000, scale_cap=1.0))
                left, top, right, bottom = (x0 / 1000 * width, y0 / 1000 * height, x1 / 1000 * width, y1 / 1000 * height)
                # 框比墨迹四周各宽 1pt：把墨迹完全包住，又不会宽到带进别的东西
                self.assertLessEqual(left - 1.5, box[0], (rotate, crop))
                self.assertLessEqual(top - 1.5, box[1], (rotate, crop))
                self.assertGreaterEqual(right + 1.5, box[2], (rotate, crop))
                self.assertGreaterEqual(bottom + 1.5, box[3], (rotate, crop))
                self.assertLessEqual(box[0] - 4.5, left, (rotate, crop))
                self.assertLessEqual(box[1] - 4.5, top, (rotate, crop))
                self.assertGreaterEqual(box[2] + 4.5, right, (rotate, crop))
                self.assertGreaterEqual(box[3] + 4.5, bottom, (rotate, crop))

    def test_literal_boxes_require_a_unique_match_and_preserve_signs_and_decimals(self):
        spec = {'text': [(60, 60, 'Part -1.20', 12), (60, 90, 'Part 1.20', 12)]}
        with PdfPages(build_pdf([spec])) as pdf:
            negative, positive, repeated, wrong = pdf.text_boxes(0, ['Part -1.20', 'Part 1.20', '1.20', 'Part -120'])
        self.assertTrue(negative and positive)
        self.assertNotEqual(negative, positive)
        self.assertIsNone(repeated)
        self.assertIsNone(wrong)

    def test_one_line_means_one_baseline_regardless_of_font_size(self):
        # 8 / 14 / 8 / 6 号字排在同一条基线上：仍是同一行，留了空隙的地方是词边界
        (quote, _box), = self.find({'size': (600, 300), 'text': [
            (60, 100, 'DWG ', 8), (85, 100, CODE, 14), (250, 100, ' REV', 8), (300, 100, 'A', 6)]})
        self.assertEqual(quote, f'DWG {CODE} REV A')
        # 同一 x 位置、紧挨着的下一行：拼起来像图号也不算
        self.assertEqual(self.find({'size': (600, 300), 'text': [(80, 100, 'SDLDWARMV', 14), (80, 112, '0222', 7)]}), [])

    def test_vertical_and_upside_down_text_is_read_in_writing_order(self):
        for matrix, origin in (((0, 1, -1, 0), (760, 500)), ((0, -1, 1, 0), (40, 100)), ((-1, 0, 0, -1), (300, 150))):
            with self.subTest(matrix=matrix):
                (quote, [x0, y0, x1, y1]), = self.find({'size': (800, 600), 'text': [(*origin, CODE, 14, matrix)]})
                self.assertEqual(quote, CODE)
                self.assertTrue(0 <= x0 < x1 <= 1000 and 0 <= y0 < y1 <= 1000)

    def test_hits_run_top_to_bottom_with_line_context(self):
        hits = self.find({'size': (600, 300), 'text': [(80, 100, f'dwg {CODE} note', 12), (80, 130, f'see {CODE}-A remark', 12)]})
        self.assertEqual([quote for quote, _box in hits], [f'dwg {CODE} note', f'see {CODE}-A remark'])

    def test_word_boundaries_and_case(self):
        # 后接数字、前接字母都不算；小写算
        hits = self.find({'size': (600, 300), 'text': [(80, 100, f'{CODE}0 {CODE.lower()} x{CODE}', 12)]})
        self.assertEqual(len(hits), 1)
        self.assertEqual(self.find({'text': [(70, 70, 'nothing to see here 0222', 11)]}), [])

    def test_word_gaps_without_space_glyphs_are_word_boundaries(self):
        # Word / PowerPoint 导出常见：词与词之间靠定位留出空隙，页面上没有空格字形。
        # PDFium 把这类空隙记成它自己补的空白——同样是词边界。
        hits = self.find({'size': (600, 300), 'text': [(80, 100, f'({CODE}', 12), (260, 100, 'Oct 31)', 12)]})
        self.assertEqual([quote for quote, _box in hits], [f'({CODE} Oct 31)'])
        # 紧挨着排的不是一个词：图号后面直接跟字母，不算命中
        self.assertEqual(self.find({'size': (600, 300), 'text': [(80, 100, f'({CODE}', 12), (180, 100, 'Oct 31)', 12)]}), [])

    def test_unmappable_glyphs_never_leave_a_noncharacter_in_page_text(self):
        # 认不出 Unicode 的字形（如不换行连字符）PDFium 记成 U+FFFE
        import pypdfium2
        real = pypdfium2.PdfTextPage.get_text_range
        data = build_pdf([{'text': [(70, 70, 'in-plane edge', 11)]}])
        with patch.object(pypdfium2.PdfTextPage, 'get_text_range',
                          lambda self, *args, **kwargs: real(self, *args, **kwargs).replace('in-', 'in\ufffe', 1)):
            with PdfPages(data) as pdf:
                self.assertEqual(pdf.page_text(0), 'inplane edge')

    def test_only_the_neighbourhood_of_a_hit_is_analysed_and_it_matches_a_full_scan(self):
        words = ['valve', 'torque', CODE, 'pressure', CODE + '0', 'x' + CODE, 'rev', 'note', '42', 'Nm']
        random.seed(7)
        for _ in range(12):
            lines = [(30 + random.randint(0, 500), 30 + 18 * row,
                      ' '.join(random.choice(words) for _ in range(random.randint(1, 60))), random.choice([6, 8, 10, 12, 14]))
                     for row in range(random.randint(2, 40))]
            data = build_pdf([{'size': (800, 800), 'text': lines}])
            with PdfPages(data) as pdf:
                windowed = pdf.find_text(0, PATTERN, CODE)
                # 参照：整页逐字分行
                page = pdf._page(0)
                textpage = page.get_textpage()
                whole = []
                for line in _lines(_characters(textpage, 0, textpage.count_chars())):
                    whole.extend(_line_hits(line, PATTERN, page.get_cropbox(), page.get_rotation(), page.get_size()))
            self.assertEqual(windowed, whole)

    def test_a_hit_at_the_very_start_of_the_page_text_is_found(self):
        (quote, _box), = self.find({'text': [(60, 60, CODE, 12)]})
        self.assertEqual(quote, CODE)


class TextRunTests(SimpleTestCase):
    def test_runs_keep_phrases_together_and_split_at_table_gaps_and_line_breaks(self):
        texts = ['NEXT ASSEMBLY', 'REV', 'Notes 12']
        with PdfPages(build_pdf([{'size': (600, 300), 'text': [(80, 100, texts[0], 12), (300, 100, texts[1], 12),
                                                               (80, 130, texts[2], 12)]}])) as pdf:
            runs = pdf.text_runs(0)
            boxes = pdf.text_boxes(0, texts)
        self.assertEqual([text for text, _box in runs], texts)
        for run, box in zip(runs, boxes):  # 与 text_boxes / render() 同一坐标系（text_boxes 四周各宽 1pt）
            self.assertTrue(all(abs(a - b) <= 3.5 for a, b in zip(run[1], box)), (run, box))  # 1pt = 1000/300
        with PdfPages(build_pdf([{'fill': (1, 1, 1)}])) as scanned:
            self.assertEqual(scanned.text_runs(0), [])


class SavedFieldLabelTests(SimpleTestCase):
    """CAD 图框：表单字段名是属性名（Approval、DWG_NO），图上印的是 REV、DWG NO.。"""
    NAMES = ['DWG_NO：SDLTRON000000', 'Approval：0', 'DATE：06/09/1993', 'Qty1：12']

    def test_a_field_whose_pdf_name_is_not_printed_gets_the_label_beside_it(self):
        with PdfPages(title_block_pdf()) as pdf:
            saved = pdf.saved_inputs(0)
            self.assertEqual([entry['text'] for entry in saved], self.NAMES)
            label_fields(pdf.text_runs(0), saved)
        self.assertEqual([entry['text'] for entry in saved], [
            'DWG NO.：SDLTRON000000（PDF 字段名 DWG_NO）', 'REV：0（PDF 字段名 Approval）',
            'DATE：06/09/1993',  # 名字原样印在图上：不动
            'NEXT ASSEMBLY：12（PDF 字段名 Qty1）'])

    def test_without_a_text_layer_or_a_box_the_field_keeps_its_name(self):
        with PdfPages(title_block_pdf()) as pdf:
            saved, runs = pdf.saved_inputs(0), pdf.text_runs(0)
        scanned = [dict(entry) for entry in saved]
        label_fields([], scanned)  # 扫描件没有文字层，不猜
        self.assertEqual([entry['text'] for entry in scanned], self.NAMES)
        boxless = [dict(entry) for entry in saved]
        for entry in boxless:
            entry.pop('bbox')
        label_fields(runs, boxless)
        self.assertEqual([entry['text'] for entry in boxless], self.NAMES)

    def test_the_label_is_taken_from_the_left_then_above_then_below_never_from_a_value(self):
        def field():
            return {'type': 'text', 'text': 'F：x', 'page_idx': 0, 'pdf_input': 'field', 'bbox': [100, 50, 300, 110]}
        runs = [('LEFT', [0, 0, 50, 40]), ('x', [150, 60, 160, 90]), ('06/09', [0, 50, 90, 110]),
                ('ABOVE', [100, 0, 150, 40]), ('BELOW', [100, 120, 150, 160])]
        for expected in ('LEFT', 'ABOVE', 'BELOW'):
            entry = field()
            label_fields(runs, [entry])
            self.assertEqual(entry['text'], f'{expected}：x（PDF 字段名 F）')
            runs = [run for run in runs if run[0] != expected]
