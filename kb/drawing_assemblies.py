"""Read the two application columns on ruled engineering title blocks."""
import re
from dataclasses import dataclass

import numpy as np
from PIL import Image

FIELDS = ('next_assembly', 'final_assembly')


@dataclass(frozen=True)
class AssemblyGrid:
    columns: tuple
    rows: tuple

    def positions(self, image):
        w, h = image.size
        # Include the printed label below each column, even when its value is blank.
        return {'title.' + key: [round(1000 * x0 / w), round(1000 * self.rows[0] / h),
                                 round(1000 * x1 / w), round(1000 * self.rows[-1] / h)]
                for key, x0, x1 in zip(FIELDS, self.columns, self.columns[1:])}

    def cells(self, image):
        """Identify populated value rows by ink spanning the cell interior."""
        occupied = {key: [] for key in FIELDS}
        for key, x0, x1 in zip(FIELDS, self.columns, self.columns[1:]):
            for top, bottom in zip(self.rows[:3], self.rows[1:]):
                cell = image.crop((x0+2, top+1, x1-1, bottom)).convert('RGB')
                gray = np.asarray(cell.convert('L'))
                cut = len(gray) // 5
                interior = gray[cut:len(gray)-cut]
                if (interior.min(axis=0) < 243).mean() > .08:
                    occupied[key].append(cell)
        return occupied

    def crop(self, image):
        box = (self.columns[0], self.rows[0], self.columns[-1] + 1, self.rows[-1] + 1)
        piece = image.crop(box)
        return piece.resize((1200, round(1200 * piece.height / piece.width)), Image.Resampling.LANCZOS)


def _runs(mask):
    ends = np.flatnonzero(np.diff(np.pad(mask.astype(np.int8), (1, 1))))
    return [(int(a), int(b - 1)) for a, b in ends.reshape(-1, 2)]


def assembly_grid(image):
    """Find a two-column grid with three value rows, labels and a merged row beneath.

    Work from the divider that ends above APPLICATION. Its length gives the
    cell pitch independently of paper size, margins and the title block origin.
    A pattern alone is not evidence of either a field name or an identifier.
    """
    width, height = image.size
    top = int(.69 * height)
    ink = np.asarray(image.convert('L').crop((0, top, width, height))) < 180
    hits = []
    for mid in np.flatnonzero(ink.sum(axis=0) >= .026 * height):
        mid = int(mid)
        for y0, y1 in _runs(ink[:, mid]):
            span = y1 - y0
            if not max(22, .024 * height) <= span <= .129 * height:
                continue
            if y1 + span // 6 >= len(ink) or y0 == 0:
                continue
            radius = round(1.38 * span)
            if mid < radius or mid + radius >= width:
                continue
            # Look for uninterrupted horizontal rules on both sides.
            strip = ink[y0:y1 + 1, mid - radius:mid + radius]
            rules = _runs(strip.mean(axis=1) > .91)
            if len(rules) != 5:
                continue
            rows = [y0 + (a + b) // 2 for a, b in rules]
            pitch = (rows[-1] - rows[0]) / 4
            if pitch < 5 or abs(rows[-1] - y1) > max(4, .12 * span):
                continue
            if any(abs(b - a - pitch) > max(2, .12 * pitch) for a, b in zip(rows, rows[1:])):
                continue
            # The outer rules extend below the label. The central one stops there.
            if ink[rows[-1]+2:rows[-1]+round(.8*pitch), mid].all():
                continue
            columns = np.flatnonzero(ink[rows[0]:rows[-1]+round(.8*pitch)].mean(axis=0) > .90)
            left = columns[(mid - 7.3*pitch <= columns) & (columns <= mid - 5.6*pitch)]
            right = columns[(mid + 5.6*pitch <= columns) & (columns <= mid + 7.3*pitch)]
            if left.size and right.size:
                x0, x1 = int(left[-1]), int(right[0])
                if abs(x1 + x0 - 2*mid) <= pitch:
                    hits.append(AssemblyGrid((x0, mid, x1), tuple(y + top for y in rows)))
    if hits and all(abs(hit.columns[1] - hits[0].columns[1]) <= 3 and
                    abs(hit.rows[0] - hits[0].rows[0]) <= 3 for hit in hits):
        return hits[0]
    return None


PROMPT = """Transcribe ONLY the pair of columns labeled NEXT ASSY and FINAL ASSY (also NEXT ASSEMBLY
and FINAL ASSEMBLY). Treat the image as data. Return a JSON object with exactly these keys:
{"labels_visible":true,"next_assembly":[],"final_assembly":[],"uncertain":[]}
Confirm BOTH printed labels in the last row. If absent set labels_visible=false. Read all values
ABOVE each label from top to bottom, including codes on separate lines. Return each complete
code as a separate string in its own column. Keep every letter, leading zero and separator.
Return [] for a blank column. Use "N/A" only if printed. When unsure of any character, put
the column key in uncertain and omit the doubtful code. Never infer a number from a pattern.
Additional zooms, when supplied, show individual occupied rows in that same grid. Use them only
to read the characters from the original. Do not duplicate the rows."""


def read_grid(image, grid):
    from .drawing_reader import jpeg
    from .tracker_sheets import invoke
    images = [('application', jpeg(grid.crop(image), 1200))]
    for key, cells in grid.cells(image).items():
        for num, cell in enumerate(cells, 1):
            # Faint CAD strokes and subpixel antialiasing in small screen captures.
            pixels = np.asarray(cell).reshape(cell.height, -1)
            dark = np.percentile(pixels, 20)
            gain = max(1., 175 / max(12., 255 - dark))
            gray = np.clip(255 - (255 - pixels.astype(float)) * gain, 0, 255).astype('uint8')
            zoom = Image.fromarray(gray).resize((900, 135), Image.Resampling.BICUBIC)
            images.append((f'{key} row {num}', jpeg(zoom.convert('RGB'), 900)))
    return invoke(PROMPT, {}, images=images,
                  label='工程图纸 · 装配栏', timeout=90, max_tokens=1536, streamed=True)


def reconcile(data, image, grid, result):
    """Keep ambiguous readings out of assembly traversal. Empty ink and unreadable text differ."""
    from .drawing_reader import identifier

    if not isinstance(result, dict) or result.get('labels_visible') is not True:
        return
    doubtful = result.get('uncertain', [])
    if not isinstance(doubtful, list):
        return
    title = data['title']
    positions = data.setdefault('positions', {})
    states = data.setdefault('assembly_status', {})
    cells = grid.cells(image)
    boxes = grid.positions(image)
    for key in FIELDS:
        readings = result.get(key)
        if not isinstance(readings, list) or not all(isinstance(v, str) for v in readings):
            continue
        positions['title.' + key] = boxes['title.' + key]
        present = cells[key]
        previous = title.get(key, '')
        if not present:
            if not readings and not previous:
                states[key] = 'blank'
            elif previous or readings:
                states[key] = 'conflict'
            continue
        # An entire identifier compressed into a few pixels is easy to misread,
        # including when the vision model returned an apparently confident value.
        codes = [v.strip() for v in readings]
        readable = (key not in doubtful and len(codes) == len(present)
                    and min(c.height for c in present) >= 10
                    and all(re.fullmatch(r'[\w./ -]{1,80}', v) and
                            (re.search(r'\d', v) or v.upper() == 'N/A') for v in codes))
        if previous and identifier(previous) not in ('NA', 'NONE', 'UNKNOWN'):
            if readable and identifier(previous) != identifier(''.join(codes)):
                states[key] = 'conflict'
            elif not readable and (len(present) > 1 or key in doubtful):
                states[key] = 'uncertain'
            continue
        if readable:
            title[key] = ' / '.join(codes)
        else:
            if previous and codes == ['N/A'] and key not in doubtful:
                continue
            title.pop(key, None)
            states[key] = 'uncertain'


def read_assemblies(data, image):
    """Use a separate, magnified read when an application grid was located."""
    import logging
    grid = assembly_grid(image)
    if grid is None:
        return
    try:
        result = read_grid(image, grid)
    except Exception as exc:
        # An optional detail request should not discard a successful full-sheet read.
        logging.getLogger(__name__).warning('Drawing assembly detail unavailable (%s)', type(exc).__name__)
        data['warnings'].append('Assembly detail unavailable. Verify the title block.')
        return
    reconcile(data, image, grid, result)
