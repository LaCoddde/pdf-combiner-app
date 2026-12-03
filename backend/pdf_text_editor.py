# backend/pdf_text_editor.py
"""Read and rewrite PDF text while preserving the original typography.

The goal is fidelity. Where possible a replacement is drawn with the page's own
font *resource* - the same `/F1` object the surrounding text uses - so the
result is rendered by exactly the same font, with the same widths and encoding,
and is indistinguishable from text that was never touched. Only when that
resource cannot supply the characters do we re-embed or substitute, and every
such compromise is reported back to the caller.

Three things make this harder than it looks, and each is handled below:

* A run's apparent size is not its font size. `82 Tz /F3 10 Tf` draws 10pt type
  squeezed to 82%, which the text extractor reports as 9.06pt (10 x sqrt(0.82)).
  Redrawing at 9.06pt unscaled gives shorter, lighter, wider text.
* A subset font lies about what it can draw. `has_glyph` answers from the cmap,
  which a subsetter leaves populated while emptying the outlines, so the only
  trustworthy character set is the one the page actually draws.
* Faux bold is invisible to the extractor. Some producers stroke each glyph as
  well as filling it; `get_text` collapses that into one plain span.
"""

import math
import re
from contextlib import contextmanager

import pymupdf

# Span flag bits reported by MuPDF's text extractor.
FLAG_SUPERSCRIPT = 1
FLAG_ITALIC = 2
FLAG_SERIF = 4
FLAG_MONOSPACE = 8
FLAG_BOLD = 16

SUBSET_PREFIX = re.compile(r'^[A-Z]{6}\+')

# Base-14 PostScript names PyMuPDF understands, ordered
# [regular, bold, italic, bold-italic].
BASE14_FAMILIES = {
    'sans': ('helv', 'hebo', 'heit', 'hebi'),
    'serif': ('tiro', 'tibo', 'tiit', 'tibi'),
    'mono': ('cour', 'cobo', 'coit', 'cobi'),
}

SERIF_HINTS = (
    'times', 'serif', 'georgia', 'garamond', 'baskerville', 'cambria', 'book',
    'minion', 'palatino', 'caslon', 'didot', 'merriweather', 'charter',
)
SANS_HINTS = (
    'helvetica', 'arial', 'sfns', 'sf pro', 'sfpro', 'segoe', 'calibri', 'roboto',
    'inter', 'lato', 'opensans', 'open sans', 'nunito', 'verdana', 'tahoma',
    'futura', 'avenir', 'gill', 'franklin', 'univers', 'grotesk', 'gothic', 'sans',
)
MONO_HINTS = ('mono', 'courier', 'consolas', 'menlo', 'monaco', 'inconsolata', 'code')

BOLD_HINTS = ('bold', 'black', 'heavy', 'semibold', 'demibold', 'extrabold', 'ultrabold')
ITALIC_HINTS = ('italic', 'oblique')

# Guardrails so a single request cannot exhaust the server.
MAX_SPANS_PER_DOCUMENT = 8000
MAX_EDITS_PER_REQUEST = 2000
MIN_SHRINK_FONT_SIZE = 4.0
# Above this many glyphs a font is treated as "covers anything you'll type",
# and we stop shipping its character set to the browser.
NARROW_SUBSET_GLYPH_LIMIT = 220

# A redrawn run is stretched horizontally to match the spacing the PDF itself
# used, because a font program's own advances often differ from the /Widths the
# document declares. Ratios outside this range mean we matched the wrong font.
MIN_ADVANCE_SCALE = 0.5
MAX_ADVANCE_SCALE = 2.0

# Stroke widths (as a fraction of font size) tried when matching the weight of
# the original run. PyMuPDF emits `border_width * fontsize` as the PDF line width.
STROKE_CANDIDATES = (0.0, 0.008, 0.016, 0.026, 0.04, 0.058)
WEIGHT_MATCH_DPI = 144
# Below this the two runs are the same weight to the eye; don't add a stroke.
WEIGHT_MATCH_TOLERANCE = 0.08


BFCHAR_NBSP = re.compile(rb'^<([0-9a-fA-F]{4})>\s*<00[aA]0>$')

# Font-setting operators and shown strings, in the order the page draws them.
CONTENT_TOKEN = re.compile(
    rb'/([A-Za-z0-9#_.\-]+)\s+[-\d.]+\s+Tf'      # /F3 10 Tf
    rb'|\((?:\\.|[^\\()])*\)'                    # (literal string)
    rb'|<([0-9A-Fa-f\s]*)>',                       # <hex string>
    re.S,
)
PDF_STRING_ESCAPES = {
    0x6E: 10, 0x72: 13, 0x74: 9, 0x62: 8, 0x66: 12, 0x28: 40, 0x29: 41, 0x5C: 92,
}

# The 14 fonts every PDF reader ships. When one of these is referenced without
# being embedded, the reader supplies the whole font, so any Latin-1 character
# is safe to draw with it.
STANDARD_14 = {
    'courier', 'courierbold', 'courieroblique', 'courierboldoblique', 'couriernew',
    'helvetica', 'helveticabold', 'helveticaoblique', 'helveticaboldoblique', 'arial',
    'arialbold', 'times', 'timesroman', 'timesbold', 'timesitalic', 'timesbolditalic',
    'timesnewroman', 'symbol', 'zapfdingbats',
}

# Redaction band around a run's baseline, in ems. Fixed-pitch reports set lines
# closer together than the glyph boxes are tall, so a box-sized rect reaches
# into the rows above and below and deletes them. A band hugging the baseline
# still removes the whole glyph - MuPDF drops any glyph whose box it meets -
# while leaving the neighbouring rows alone.
REDACTION_BAND_ABOVE = 0.42
REDACTION_BAND_BELOW = 0.08
# Ink separated by more than this (in ems) is treated as separate runs, so the
# whitespace between columns is never swept.
REDACTION_RUN_GAP = 1.6

# Text after an edit is held at its original position only when it is plainly a
# separate column - this many spaces or more. Ordinary prose flows instead, so
# a shorter replacement closes up rather than leaving a hole mid-sentence.
COLUMN_GAP_SPACES = 3

# Horizontal scaling (Tz) outside this range means the recovery went wrong.
MIN_HORIZONTAL_SCALE = 0.1
MAX_HORIZONTAL_SCALE = 10.0


class PdfTextEditError(ValueError):
    """Raised for problems the user can fix (bad PDF, unknown span, empty edits)."""


def _strip_subset_prefix(name):
    return SUBSET_PREFIX.sub('', name or '').strip()


def _normalize_font_name(name):
    """Fold a font name to a comparable key ('Helvetica-Bold' -> 'helveticabold')."""
    folded = _strip_subset_prefix(name).lower()
    for separator in (' ', '_', '-', ','):
        folded = folded.replace(separator, '')
    return folded


def _classify_family(font_name, flags):
    """Pick sans/serif/mono, trusting the font name over MuPDF's heuristic flags."""
    name = _normalize_font_name(font_name)
    if any(hint.replace(' ', '') in name for hint in MONO_HINTS):
        return 'mono'
    if any(hint.replace(' ', '') in name for hint in SANS_HINTS):
        return 'sans'
    if any(hint.replace(' ', '') in name for hint in SERIF_HINTS):
        return 'serif'
    if flags & FLAG_MONOSPACE:
        return 'mono'
    if flags & FLAG_SERIF:
        return 'serif'
    return 'sans'


def _is_bold(font_name, flags):
    name = _normalize_font_name(font_name)
    if any(hint in name for hint in BOLD_HINTS):
        return True
    return bool(flags & FLAG_BOLD)


def _is_italic(font_name, flags):
    name = _normalize_font_name(font_name)
    if any(hint in name for hint in ITALIC_HINTS):
        return True
    return bool(flags & FLAG_ITALIC)


def _substitute_base14(font_name, flags):
    family = BASE14_FAMILIES[_classify_family(font_name, flags)]
    index = (1 if _is_bold(font_name, flags) else 0) + (2 if _is_italic(font_name, flags) else 0)
    return family[index]


def _css_font_stack(font_name, flags):
    """A browser-side approximation so the editing overlay looks like the page."""
    family = _classify_family(font_name, flags)
    readable = _strip_subset_prefix(font_name).replace('"', '')
    quoted = f'"{readable}", ' if readable else ''
    if family == 'mono':
        return f'{quoted}ui-monospace, "SF Mono", Menlo, Consolas, monospace'
    if family == 'serif':
        return f'{quoted}Georgia, "Times New Roman", Times, serif'
    return f'{quoted}-apple-system, "Segoe UI", Roboto, Helvetica, Arial, sans-serif'


def _color_to_hex(srgb_int):
    value = int(srgb_int or 0) & 0xFFFFFF
    return f'#{value:06x}'


def _span_id(page_number, block_index, line_index, span_index):
    return f'p{page_number}b{block_index}l{line_index}s{span_index}'


@contextmanager
def _unrotated(page):
    """Work in the page's native coordinate space, restoring /Rotate afterwards."""
    rotation = page.rotation
    if rotation:
        page.set_rotation(0)
    try:
        yield
    finally:
        if rotation and page.rotation != rotation:
            page.set_rotation(rotation)


def _open_document(pdf_bytes):
    try:
        document = pymupdf.open(stream=pdf_bytes, filetype='pdf')
    except Exception as error:
        raise PdfTextEditError('The selected file is not a valid, readable PDF.') from error

    if document.needs_pass and not document.authenticate(''):
        document.close()
        raise PdfTextEditError('Password-protected PDFs are not supported yet.')
    return document


def _iter_spans(page):
    """Yield (block_index, line_index, span_index, line, span) in extraction order.

    The indices are derived purely from MuPDF's deterministic extraction order,
    so the ids handed to the browser still resolve on the follow-up edit request.
    """
    page_dict = page.get_text('rawdict')
    for block_index, block in enumerate(page_dict.get('blocks', [])):
        if block.get('type') != 0:
            continue
        for line_index, line in enumerate(block.get('lines', [])):
            for span_index, span in enumerate(line.get('spans', [])):
                # rawdict reports characters rather than a joined string; the
                # per-character boxes are what make a precise redaction possible.
                if 'text' not in span:
                    span['text'] = ''.join(char['c'] for char in span.get('chars', []))
                yield block_index, line_index, span_index, line, span


class _FontResolver:
    """Decides how to redraw a run: reuse the page's font, re-embed, or substitute."""

    def __init__(self, document):
        self._document = document
        self._pages = {}
        self._base14_cache = {}
        self._render_cache = {}

    def _base14(self, name):
        if name not in self._base14_cache:
            self._base14_cache[name] = pymupdf.Font(name)
        return self._base14_cache[name]

    def page_info(self, page):
        """Font resources and renderer-level runs for a page, built once."""
        if page.number in self._pages:
            return self._pages[page.number]

        charsets = _resource_charsets(page)
        resources = []
        for entry in page.get_fonts(full=True):
            xref, extension, _type, basefont, refname = entry[0], entry[1], entry[2], entry[3], entry[4]
            normalized = _normalize_font_name(basefont)
            embedded = extension not in ('', 'n/a')

            font = None
            if embedded:
                try:
                    _, _, _, buffer = self._document.extract_font(xref)
                    font = pymupdf.Font(fontbuffer=buffer) if buffer else None
                except Exception:
                    font = None

            resources.append({
                'ref': refname,
                'xref': xref,
                'basefont': _strip_subset_prefix(basefont),
                'normalized': normalized,
                'embedded': embedded,
                # A standard font that is not embedded is supplied in full by
                # the reader, so it can draw anything in Latin-1.
                'standard': (not embedded) and normalized in STANDARD_14,
                'charset': charsets.get(refname),
                'font': font,
                'metrics': font or self._base14(_substitute_base14(basefont, 0)),
            })

        info = {'resources': resources, 'runs': _trace_runs(page)}
        self._pages[page.number] = info
        return info

    def _renders(self, font, character):
        """Whether a font program actually draws ink for a character.

        Subset fonts keep cmap entries for glyphs whose outlines were stripped,
        so `has_glyph` is not enough - the glyph has to be drawn to be sure.
        """
        if character.isspace():
            return True
        key = (id(font), character)
        if key in self._render_cache:
            return self._render_cache[key]

        result = False
        if font.has_glyph(ord(character)):
            probe = pymupdf.open()
            try:
                probe_page = probe.new_page(width=60, height=60)
                probe_page.insert_font(fontname='Probe', fontbuffer=font.buffer)
                probe_page.insert_text((8, 44), character, fontname='Probe', fontsize=28)
                pixmap = probe_page.get_pixmap(colorspace=pymupdf.csGRAY, alpha=False)
                result = any(value < 250 for value in pixmap.samples)
            except Exception:
                result = False
            finally:
                probe.close()

        self._render_cache[key] = result
        return result

    def _resource_covers(self, resource, text):
        characters = {char for char in text if char not in '\r\n'}
        if resource['standard']:
            return all(ord(char) < 256 for char in characters)

        charset = resource['charset']
        if charset is None:
            return False
        unseen = characters - charset
        if not unseen:
            return True
        # Characters the page never drew may still be in the subset; the only
        # way to know is to draw them.
        font = resource['font']
        return bool(font) and all(self._renders(font, char) for char in unseen)

    def _matching_resources(self, page, span):
        """Resources whose base font matches the one the span reports."""
        wanted = _normalize_font_name(span.get('font'))
        resources = self.page_info(page)['resources']
        if not wanted:
            return []
        exact = [item for item in resources if item['normalized'] == wanted]
        if exact:
            return exact
        return [
            item for item in resources
            if item['normalized'].startswith(wanted) or wanted.startswith(item['normalized'])
        ]

    def _rank(self, candidates, span):
        """Favour whichever candidate best explains the run already on the page."""
        if len(candidates) <= 1:
            return candidates

        text = span.get('text') or ''
        size = span.get('size') or 1.0
        observed = span['bbox'][2] - span['bbox'][0]

        def score(item):
            drawable = 0 if self._resource_covers(item, text) else 1
            try:
                error = abs(item['metrics'].text_length(text, fontsize=size) - observed)
            except Exception:
                error = float('inf')
            return (drawable, error)

        return sorted(candidates, key=score)

    def describe(self, page, span):
        """What this run is set in, for the editor to show before anything changes."""
        ranked = self._rank(self._matching_resources(page, span), span)
        for resource in ranked:
            if not self._resource_covers(resource, span.get('text') or ''):
                continue
            charset = resource['charset']
            usable = None
            if not resource['standard'] and charset is not None:
                usable = ''.join(sorted(
                    char for char in charset if char.isprintable()
                )) or None
            return {
                'embedded': resource['embedded'],
                # A standard font the reader supplies needs no embedding to be
                # reused, so "not embedded" is not by itself a limitation.
                'supplied': resource['standard'],
                'fontName': resource['basefont'] or _strip_subset_prefix(span['font']),
                'usableCharacters': usable,
            }
        return {
            'embedded': False,
            'supplied': False,
            'fontName': _strip_subset_prefix(span['font']),
            'usableCharacters': None,
        }

    def resolve(self, page, span, text):
        """Choose how to draw `text` in place of `span`.

        Returns a plan: either reuse one of the page's own font resources (by
        far the best outcome - identical font object, widths and encoding), or
        re-embed the extracted program, or fall back to a standard face.
        """
        warnings = []
        ranked = self._rank(self._matching_resources(page, span), span)
        identified = [r for r in ranked if self._resource_covers(r, span.get('text') or '')]
        pool = identified or ranked

        preferred = pool[0] if pool else None
        for resource in pool:
            if self._resource_covers(resource, text):
                if preferred is not None and resource is not preferred:
                    warnings.append(
                        'The exact copy of this font used on this line could not draw all the '
                        'new characters, so another copy of the same family in this PDF was '
                        'used. Its weight may look slightly different.'
                    )
                return {
                    'mode': 'resource',
                    'ref': resource['ref'],
                    'font': resource['font'],
                    'metrics': resource['metrics'],
                    'label': resource['basefont'] or resource['ref'],
                    'source': 'original-resource',
                    'warnings': warnings,
                }

        # The page's own resource cannot draw the new characters. Re-embedding
        # the extracted program is the next best thing.
        for resource in pool:
            font = resource['font']
            if font and all(self._renders(font, char) for char in text if char not in '\r\n'):
                warnings.append(
                    'The new characters are not in the subset this PDF embeds, so the font '
                    'was re-embedded to include them. Spacing may shift very slightly.'
                )
                return {
                    'mode': 'font', 'ref': None, 'font': font, 'metrics': font,
                    'label': resource['basefont'], 'source': 'embedded',
                    'warnings': warnings,
                }

        original_name = _strip_subset_prefix(span.get('font')) or 'this font'
        if pool:
            missing = sorted({
                char for char in text
                if char not in '\r\n' and not any(
                    r['font'] and self._renders(r['font'], char) for r in pool
                )
            })
            warnings.append(
                f'{original_name} is embedded in this PDF only as a subset, with no glyph for '
                f"{', '.join(repr(char) for char in missing)}. A close substitute font was "
                'used for this line so it stays readable.'
            )
        else:
            warnings.append(
                f'This PDF does not embed {original_name}, so this line was redrawn in the '
                'closest standard font. Its weight and letter shapes may differ a little '
                'from the rest of the page.'
            )

        substitute_name = _substitute_base14(span.get('font'), span.get('flags', 0))
        substitute = self._base14(substitute_name)
        if not all(substitute.has_glyph(ord(c)) for c in text if c not in '\r\n'):
            try:
                fallback = self._base14('cjk')
            except Exception:
                fallback = None
            if fallback is not None:
                warnings.append('Some characters needed a Unicode fallback font.')
                return {
                    'mode': 'font', 'ref': None, 'font': fallback, 'metrics': fallback,
                    'label': 'Droid Sans Fallback', 'source': 'substituted',
                    'warnings': warnings,
                }
        return {
            'mode': 'font', 'ref': None, 'font': substitute, 'metrics': substitute,
            'label': substitute_name, 'source': 'substituted', 'warnings': warnings,
        }


def _decode_pdf_string(raw):
    """Turn a literal PDF string's bytes into text, resolving backslash escapes."""
    out = bytearray()
    index = 0
    while index < len(raw):
        byte = raw[index]
        if byte != 0x5C or index + 1 >= len(raw):
            out.append(byte)
            index += 1
            continue

        nxt = raw[index + 1]
        if nxt in PDF_STRING_ESCAPES:
            out.append(PDF_STRING_ESCAPES[nxt])
            index += 2
        elif 0x30 <= nxt <= 0x37:
            digits = bytearray()
            cursor = index + 1
            while cursor < len(raw) and len(digits) < 3 and 0x30 <= raw[cursor] <= 0x37:
                digits.append(raw[cursor])
                cursor += 1
            out.append(int(digits, 8) & 0xFF)
            index = cursor
        else:
            index += 2
    return out.decode('cp1252', 'replace')


def _resource_charsets(page):
    """Characters each font resource on this page is actually used to draw.

    This is the only dependable account of what a subset font can render:
    `Font.has_glyph` answers from the cmap, which subsetters leave populated
    even after stripping the outlines, so it cheerfully reports glyphs that
    draw nothing. A resource mapped to ``None`` could not be read confidently.
    """
    charsets = {}
    try:
        content = page.read_contents()
    except Exception:
        return charsets

    current = None
    for match in CONTENT_TOKEN.finditer(content):
        resource, hex_string = match.group(1), match.group(2)
        if resource is not None:
            current = resource.decode('latin-1')
            charsets.setdefault(current, set())
        elif current is None:
            continue
        elif hex_string is not None:
            # Hex strings are glyph codes; without the font's CMap we cannot
            # tell which characters they were, so make no claim at all.
            charsets[current] = None
        elif charsets.get(current) is not None:
            charsets[current] |= set(_decode_pdf_string(match.group(0)[1:-1]))
    return charsets


def _trace_runs(page):
    """Text runs with their true font size, as the renderer sees them."""
    try:
        return [
            {
                'rect': pymupdf.Rect(run['bbox']),
                'font': _normalize_font_name(run.get('font')),
                'size': run.get('size', 0.0),
                'stroked': run.get('type') in (1, 2),
            }
            for run in page.get_texttrace()
            if run.get('size')
        ]
    except Exception:
        return []


def _span_geometry(span, runs):
    """Recover a span's real font size and horizontal scaling.

    `get_text` folds a `Tz` horizontal squeeze into the size it reports:
    it gives ``fontsize * sqrt(Tz)`` while `get_texttrace` gives
    ``fontsize * Tz``. Together the two pin down both numbers exactly.
    """
    apparent = span.get('size') or 0.0
    if apparent <= 0:
        return apparent, 1.0, False

    rect = pymupdf.Rect(span['bbox'])
    wanted = _normalize_font_name(span.get('font'))
    best = None
    # Faux bold draws the same run twice, filled and then stroked, so the
    # stroke has to be looked for across every run that covers this span.
    stroked = False
    for run in runs:
        if run['font'] != wanted:
            continue
        overlap = pymupdf.Rect(rect) & run['rect']
        if overlap.is_empty or overlap.get_area() <= 0:
            continue
        stroked = stroked or run['stroked']
        if best is None or overlap.get_area() > best[0]:
            best = (overlap.get_area(), run)

    if best is None:
        return apparent, 1.0, False

    scale = (best[1]['size'] / apparent) ** 2
    if scale < MIN_HORIZONTAL_SCALE or scale > MAX_HORIZONTAL_SCALE:
        return apparent, 1.0, stroked
    return apparent / math.sqrt(scale), scale, stroked


def _repair_space_mappings(document, first_new_xref, fonts):
    """Make re-inserted spaces extract as U+0020 instead of U+00A0.

    Most fonts point both space and no-break space at a single glyph. When
    PyMuPDF builds a ToUnicode map for the re-embedded subset it can pick the
    no-break space, which would quietly break text search and copy-paste on
    every line we rewrote.
    """
    space_glyphs = set()
    for font in fonts:
        try:
            glyph = font.has_glyph(0x20)
        except Exception:
            glyph = 0
        if glyph:
            space_glyphs.add(glyph)
    if not space_glyphs:
        return

    for xref in range(max(first_new_xref, 1), document.xref_length()):
        try:
            if not document.xref_is_stream(xref):
                continue
            stream = document.xref_stream(xref)
        except Exception:
            continue
        if not stream or b'begincmap' not in stream or b'<0020>' in stream.lower():
            continue

        changed = False
        lines = stream.split(b'\n')
        for index, line in enumerate(lines):
            match = BFCHAR_NBSP.match(line.strip())
            if match and int(match.group(1), 16) in space_glyphs:
                lines[index] = b'<%s> <0020>' % match.group(1)
                changed = True
        if changed:
            try:
                document.update_stream(xref, b'\n'.join(lines))
            except Exception:
                continue


def _advance_scale(font, span, size, horizontal_scale):
    """Residual spacing correction for a run we could not draw with its own font.

    A font program's advances and the /Widths a PDF declares for that same font
    often disagree, badly so for condensed and monospaced report faces. Measure
    the original run against the font we are about to use and correct for it.
    """
    original = span.get('text') or ''
    observed = span['bbox'][2] - span['bbox'][0]
    if len(original.strip()) < 2 or size <= 0 or observed <= 0:
        return 1.0

    try:
        predicted = font.text_length(original, fontsize=size) * horizontal_scale
    except Exception:
        return 1.0
    if predicted <= 0:
        return 1.0

    scale = observed / predicted
    if scale < MIN_ADVANCE_SCALE or scale > MAX_ADVANCE_SCALE:
        return 1.0
    return scale


def _gray_samples(page, rect, dpi=WEIGHT_MATCH_DPI):
    """Greyscale pixels for a small region of a page."""
    pixmap = page.get_pixmap(clip=rect, dpi=dpi, colorspace=pymupdf.csGRAY, alpha=False)
    return pixmap.samples, pixmap.width, pixmap.height


def _ink_against(samples, background):
    """Total darkness of `samples` relative to a background value or image."""
    if isinstance(background, int):
        return sum(abs(value - background) for value in samples)
    return sum(abs(a - b) for a, b in zip(samples, background))


def _measure_stroke_width(page, background_page, span, draw, color):
    """Find the stroke width that gives a redraw the same weight as the original.

    Some PDFs fake a bold face by drawing each glyph filled *and* stroked. That
    second pass is invisible to the text extractor, so a plain refill comes out
    noticeably lighter than the rest of the page. The line width MuPDF reports
    is a default rather than the real value, so compare ink instead.
    """
    rect = pymupdf.Rect(span['bbox'])
    if rect.is_empty or rect.width <= 0 or rect.height <= 0:
        return 0.0

    try:
        before, width, height = _gray_samples(page, rect)
        after, _, _ = _gray_samples(background_page, rect)
        if not before or len(before) != len(after):
            return 0.0

        original_ink = _ink_against(before, after)
        if original_ink <= 0:
            return 0.0

        backdrop = round(sum(after) / len(after))
        baseline_y = span['origin'][1] - rect.y0

        best = (0.0, None)
        for candidate in STROKE_CANDIDATES:
            probe = pymupdf.open()
            try:
                probe.insert_pdf(page.parent, from_page=page.number, to_page=page.number)
                probe_page = probe[0]
                # Blank the page but keep its font resources available.
                probe_page.add_redact_annot(probe_page.rect, fill=(1, 1, 1))
                probe_page.apply_redactions()
                shade = backdrop / 255.0
                probe_page.draw_rect(probe_page.rect, color=None, fill=(shade, shade, shade))
                _draw_run(
                    probe_page, pymupdf.Point(span['origin']),
                    [(span['origin'][0], span['text'])],
                    draw['plan'], draw['size'], color, draw['hscale'], draw['tracking'],
                    (1.0, 0.0), candidate,
                )
                sample, probe_width, probe_height = _gray_samples(probe_page, rect)
            except Exception:
                continue
            finally:
                probe.close()

            if probe_width != width or probe_height != height:
                continue
            error = abs(_ink_against(sample, backdrop) / original_ink - 1.0)
            if best[1] is None or error < best[1]:
                best = (candidate, error)

        if best[1] is None or best[1] > 0.6:
            return 0.0
        return best[0] if best[1] > WEIGHT_MATCH_TOLERANCE or best[0] == 0 else best[0]
    except Exception:
        return 0.0


def _character_offsets(text, font, size, scale):
    """Baseline offsets for each character once a spacing correction is applied.

    Spacing is corrected by moving glyphs, never by stretching them: a scaled
    text matrix would distort the letterforms and would also change the font
    size readers extract. (A genuine `Tz` from the document is different - that
    *is* a glyph scale, and is reproduced as one.)
    """
    offsets = []
    cursor = 0.0
    for character in text:
        offsets.append(cursor)
        try:
            advance = font.glyph_advance(ord(character))
        except Exception:
            advance = 0.5
        cursor += advance * size * scale
    return offsets


def _edit_core(span, new_text):
    """Narrow an edit to the characters that actually differ.

    A fixed-pitch report draws a whole row - several columns - as one run. If
    the entire run is rewritten, every column after the edited words shifts by
    the change in length. Keeping the shared prefix and suffix exactly where
    they are leaves the other columns untouched.

    Returns ``(prefix, replacement, suffix, core_x, suffix_x)`` in page
    coordinates, or ``None`` if the two texts are identical. The whole run is
    still redrawn - that keeps it one searchable piece of text - but the
    prefix and suffix are pinned to where they already were.
    """
    old = span.get('text') or ''
    chars = span.get('chars') or []
    if new_text == old:
        return None
    if len(chars) != len(old):
        # Without a box per character nothing can be pinned, so redraw plainly.
        return '', new_text, '', span['origin'][0], None

    head = 0
    while head < len(old) and head < len(new_text) and old[head] == new_text[head]:
        head += 1
    tail = 0
    while (tail < len(old) - head and tail < len(new_text) - head
           and old[-1 - tail] == new_text[-1 - tail]):
        tail += 1

    core_chars = chars[head:len(old) - tail]
    replacement = new_text[head:len(new_text) - tail]
    if core_chars:
        core_x = core_chars[0]['bbox'][0]
    elif head > 0:
        core_x = chars[head - 1]['bbox'][2]
    else:
        core_x = span['origin'][0]

    suffix = old[len(old) - tail:]
    # Hold the tail in place only if it is a column of its own; otherwise let
    # it flow on from the replacement as running text would.
    if tail and suffix.startswith(' ' * COLUMN_GAP_SPACES):
        return old[:head], replacement, suffix, core_x, chars[len(old) - tail]['bbox'][0]
    return old[:head], replacement + suffix, '', core_x, None


def _redaction_rects(span, size, chars=None):
    """The smallest areas that cover this run's glyphs and nothing else.

    Two things make the span's own bounding box unusable. Fixed-pitch reports
    pad a line with spaces, so a run's box can stretch the width of the page
    and swallow every label beside it; and lines are set closer together than
    the glyph boxes are tall, so a full-height box eats its neighbours.
    """
    source = span.get('chars', []) if chars is None else chars
    chars = [char for char in source if not char['c'].isspace()]
    baseline = span['origin'][1]
    fallback = pymupdf.Rect(span['bbox'])
    if not chars or size <= 0:
        return []

    top = baseline - REDACTION_BAND_ABOVE * size
    bottom = baseline + REDACTION_BAND_BELOW * size
    if bottom <= top:
        return [fallback]
    # Never reach beyond the glyphs themselves.
    top = max(top, fallback.y0)
    bottom = min(bottom, fallback.y1)
    if bottom <= top:
        top, bottom = fallback.y0, fallback.y1

    gap_limit = REDACTION_RUN_GAP * size
    rects = []
    start = end = None
    for char in chars:
        x0, x1 = char['bbox'][0], char['bbox'][2]
        if start is None:
            start, end = x0, x1
        elif x0 - end > gap_limit:
            rects.append(pymupdf.Rect(start, top, end, bottom))
            start, end = x0, x1
        else:
            end = max(end, x1)
    if start is not None:
        rects.append(pymupdf.Rect(start, top, end, bottom))
    return [rect for rect in rects if rect.width > 0 and rect.height > 0] or [fallback]


def _run_matrix(horizontal_scale, direction):
    """The glyph transform for a run: the page's own Tz, then its writing angle."""
    matrix = None
    if abs(horizontal_scale - 1.0) > 1e-6:
        matrix = pymupdf.Matrix(horizontal_scale, 0, 0, 1, 0, 0)
    dx, dy = direction
    if abs(dy) > 1e-6:
        rotation = pymupdf.Matrix(dx, dy, -dy, dx, 0, 0)
        matrix = rotation if matrix is None else matrix * rotation
    return matrix


def _draw_run(page, origin, pieces, plan, size, color, horizontal_scale, tracking,
              direction, stroke_width):
    """Draw a run as pieces, each starting at a given pen position.

    `pieces` is a list of ``(pen_x, text)``. Splitting a run this way is what
    lets the words before and after an edit stay exactly where they were while
    the edited words are replaced.
    """
    matrix = _run_matrix(horizontal_scale, direction)
    morph = (origin, matrix) if matrix is not None else None
    placed = [(pen_x, text) for pen_x, text in pieces if text]
    if not placed:
        return

    if plan['mode'] == 'resource':
        # The page already carries this font; referencing it means identical
        # glyphs, widths and encoding, with nothing new embedded.
        for pen_x, text in placed:
            page.insert_text(
                pymupdf.Point(pen_x, origin.y), text,
                fontname=f"/{plan['ref']}", fontsize=size,
                color=color, fill=color, morph=morph,
                render_mode=2 if stroke_width > 0 else 0,
                border_width=stroke_width or 0.05,
            )
        return

    font = plan['font']
    spread = []
    for pen_x, text in placed:
        if abs(tracking - 1.0) > 0.005:
            spread.extend(
                (pen_x + offset, character)
                for offset, character in zip(
                    _character_offsets(text, font, size, tracking), text)
            )
        else:
            spread.append((pen_x, text))

    if stroke_width > 0:
        name = f'PTE{abs(hash(font.buffer)) % 10_000_000}'
        page.insert_font(fontname=name, fontbuffer=font.buffer)
        for pen_x, text in spread:
            page.insert_text(
                pymupdf.Point(pen_x, origin.y), text,
                fontname=name, fontsize=size, color=color, fill=color,
                render_mode=2, border_width=stroke_width, morph=morph,
            )
        return

    writer = pymupdf.TextWriter(page.rect)
    for pen_x, text in spread:
        writer.append(pymupdf.Point(pen_x, origin.y), text, font=font, fontsize=size)
    writer.write_text(page, color=color, morph=morph)


def analyze_pdf(pdf_bytes, page_numbers=None):
    """Describe every editable run of text, with the typography needed to redraw it."""
    document = _open_document(pdf_bytes)
    try:
        if document.page_count == 0:
            raise PdfTextEditError('This PDF has no pages.')

        wanted = set(page_numbers) if page_numbers else None
        resolver = _FontResolver(document)
        pages = []
        span_budget = MAX_SPANS_PER_DOCUMENT
        truncated = False

        for page_index in range(document.page_count):
            page_number = page_index + 1
            page = document[page_index]
            display_rect = page.rect

            if wanted is not None and page_number not in wanted:
                pages.append({
                    'number': page_number,
                    'width': display_rect.width,
                    'height': display_rect.height,
                    'rotation': page.rotation,
                    'analyzed': False,
                    'spans': [],
                })
                continue

            with _unrotated(page):
                raw_spans = list(_iter_spans(page))
                runs = resolver.page_info(page)['runs']
                geometry = {
                    (block_index, line_index, span_index): _span_geometry(span, runs)
                    for block_index, line_index, span_index, _line, span in raw_spans
                }
            rotation_matrix = page.rotation_matrix

            spans = []
            for block_index, line_index, span_index, line, span in raw_spans:
                text = span.get('text', '')
                if not text.strip():
                    continue
                if span_budget <= 0:
                    truncated = True
                    break
                span_budget -= 1

                bbox = pymupdf.Rect(span['bbox'])
                origin = pymupdf.Point(span['origin'])
                display_bbox = bbox * rotation_matrix
                display_origin = origin * rotation_matrix
                direction = line.get('dir', (1.0, 0.0))
                flags = span.get('flags', 0)
                font_info = resolver.describe(page, span)
                resolved_name = font_info['fontName'] or _strip_subset_prefix(span['font'])
                true_size, horizontal_scale, _ = geometry[(block_index, line_index, span_index)]

                spans.append({
                    'id': _span_id(page_number, block_index, line_index, span_index),
                    'page': page_number,
                    'text': text,
                    'bbox': [display_bbox.x0, display_bbox.y0, display_bbox.x1, display_bbox.y1],
                    'origin': [display_origin.x, display_origin.y],
                    'fontSize': round(true_size, 3),
                    'horizontalScale': round(horizontal_scale, 4),
                    'ascender': round(span.get('ascender', 0.8), 4),
                    'descender': round(span.get('descender', -0.2), 4),
                    'fontName': resolved_name or 'Unknown',
                    'bold': _is_bold(span['font'], flags),
                    'italic': _is_italic(span['font'], flags),
                    'family': _classify_family(span['font'], flags),
                    'cssFontFamily': _css_font_stack(resolved_name, flags),
                    'color': _color_to_hex(span.get('color', 0)),
                    'angle': round(math.degrees(math.atan2(direction[1], direction[0])), 2),
                    'fontEmbedded': font_info['embedded'],
                    'fontSupplied': font_info['supplied'],
                    'usableCharacters': font_info['usableCharacters'],
                })

            pages.append({
                'number': page_number,
                'width': display_rect.width,
                'height': display_rect.height,
                'rotation': page.rotation,
                'analyzed': True,
                'spans': spans,
            })

            if truncated:
                break

        return {
            'pageCount': document.page_count,
            'pages': pages,
            'truncated': truncated,
            'spanLimit': MAX_SPANS_PER_DOCUMENT,
        }
    finally:
        document.close()


def _resolve_edits_for_page(page, page_number, page_edits):
    """Match this page's edits to live spans, returning the work to carry out."""
    by_id = {}
    for block_index, line_index, span_index, line, span in _iter_spans(page):
        by_id[_span_id(page_number, block_index, line_index, span_index)] = (line, span)

    resolved = []
    for edit in page_edits:
        span_id = edit['id']
        entry = by_id.get(span_id)
        if entry is None:
            raise PdfTextEditError(
                f'Could not find the text "{edit.get("originalText") or span_id}" on page '
                f'{page_number}. Re-open the PDF in the editor and try again.'
            )

        line, span = entry
        original = edit.get('originalText')
        if original is not None and original != span['text']:
            raise PdfTextEditError(
                f'The text on page {page_number} changed since it was loaded. '
                'Re-open the PDF in the editor and try again.'
            )
        if edit['text'] == span['text']:
            continue
        resolved.append((edit, line, span))
    return resolved


def apply_text_edits(pdf_bytes, edits, shrink_to_fit=False):
    """Replace the given runs of text, keeping font, size, colour and baseline.

    Returns ``(pdf_bytes, report)``; the report records, per edit, which font was
    actually used and any fidelity compromise that had to be made.
    """
    if not edits:
        raise PdfTextEditError('No text changes were submitted.')
    if len(edits) > MAX_EDITS_PER_REQUEST:
        raise PdfTextEditError(
            f'Too many changes in one request (limit {MAX_EDITS_PER_REQUEST}).'
        )

    document = _open_document(pdf_bytes)
    try:
        edits_by_page = {}
        for edit in edits:
            page_number = edit['page']
            if page_number < 1 or page_number > document.page_count:
                raise PdfTextEditError(f'Page {page_number} is not in this PDF.')
            edits_by_page.setdefault(page_number, []).append(edit)

        resolver = _FontResolver(document)
        report = []
        applied_count = 0
        fonts_used = []
        first_new_xref = document.xref_length()

        for page_number, page_edits in sorted(edits_by_page.items()):
            page = document[page_number - 1]
            with _unrotated(page):
                resolved = _resolve_edits_for_page(page, page_number, page_edits)
                if not resolved:
                    continue

                # Work out every replacement before touching the page, because
                # extracting a font after redaction is no longer reliable.
                runs = resolver.page_info(page)['runs']
                drawings = []
                for edit, line, span in resolved:
                    text = edit['text']
                    size, hscale, stroked = _span_geometry(span, runs)
                    core = _edit_core(span, text)
                    if core is None:
                        continue
                    prefix, replacement, suffix, core_x, suffix_x = core
                    plan = resolver.resolve(page, span, text)
                    warnings = plan['warnings']

                    # Reusing the page's own font means its own widths apply, so
                    # no spacing correction is needed or wanted.
                    tracking = 1.0
                    if plan['mode'] != 'resource':
                        tracking = _advance_scale(plan['metrics'], span, size, hscale)

                    # The replacement has to fit between the pinned prefix and
                    # the pinned suffix, not merely inside the whole run.
                    available = ((suffix_x - core_x) if suffix_x is not None
                                 else (span['bbox'][2] - core_x))
                    try:
                        needed = (plan['metrics'].text_length(replacement, fontsize=size)
                                  * hscale * tracking)
                    except Exception:
                        needed = available
                    applied_size = size
                    if needed > available > 0:
                        if shrink_to_fit:
                            applied_size = max(MIN_SHRINK_FONT_SIZE, size * available / needed)
                            warnings.append(
                                f'Shrunk from {size:.1f}pt to {applied_size:.1f}pt to fit the '
                                'original space.'
                            )
                        elif needed - available > 0.5:
                            warnings.append(
                                f'The new text is about {needed - available:.0f}pt wider than the '
                                'text it replaced, so it may overlap what sits beside it.'
                            )

                    entry = {
                        'id': edit['id'],
                        'page': page_number,
                        'originalText': span['text'][:80],
                        'fontName': plan['label'],
                        'fontSource': plan['source'],
                        'fontSize': round(size, 2),
                        'appliedFontSize': round(applied_size, 2),
                        'horizontalScale': round(hscale, 4),
                        'tracking': round(tracking, 4),
                        'strokeWidth': 0.0,
                        'warnings': warnings,
                    }
                    drawings.append({
                        'span': span,
                        'line': line,
                        'plan': plan,
                        'prefix': prefix,
                        'replacement': replacement,
                        'suffix': suffix,
                        'core_x': core_x,
                        'suffix_x': suffix_x,
                        'size': applied_size,
                        'hscale': hscale,
                        'tracking': tracking,
                        'text': text,
                        'stroked': stroked,
                        'color': pymupdf.sRGB_to_pdf(span.get('color', 0)),
                        'report': entry,
                    })
                    report.append(entry)

                # A copy of the page with the old text still on it, so each
                # run's weight can be measured against what is about to go.
                snapshot = None
                before_page = None
                try:
                    snapshot = pymupdf.open()
                    snapshot.insert_pdf(document, from_page=page.number, to_page=page.number)
                    before_page = snapshot[0]
                except Exception:
                    if snapshot is not None:
                        snapshot.close()
                    snapshot, before_page = None, None

                # Remove the old glyphs only; images and vector art stay untouched.
                for drawing in drawings:
                    for rect in _redaction_rects(drawing['span'], drawing['size']):
                        page.add_redact_annot(rect, fill=False, cross_out=False)
                page.apply_redactions(
                    images=pymupdf.PDF_REDACT_IMAGE_NONE,
                    graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
                    text=pymupdf.PDF_REDACT_TEXT_REMOVE,
                )

                for drawing in drawings:
                    span = drawing['span']
                    # The renderer reliably reports *whether* a run is stroked,
                    # though not how thickly; only then is it worth measuring.
                    stroke = 0.0
                    if before_page is not None and drawing['stroked']:
                        stroke = _measure_stroke_width(
                            before_page, page, span, drawing, drawing['color'],
                        )
                    if stroke > 0:
                        drawing['report']['strokeWidth'] = round(stroke, 4)
                        drawing['report']['warnings'].append(
                            'The original was drawn with a stroked, heavier weight, which was '
                            'matched so the line does not look lighter than the rest of the page.'
                        )

                    # The glyph scale pivots on the run's origin, so a pen
                    # position partway along it has to be un-scaled first.
                    origin_x = span['origin'][0]
                    scale = drawing['hscale'] or 1.0

                    def pen_at(page_x, _origin_x=origin_x, _scale=scale):
                        return _origin_x + (page_x - _origin_x) / _scale

                    pieces = [(origin_x, drawing['prefix']),
                              (pen_at(drawing['core_x']), drawing['replacement'])]
                    if drawing['suffix_x'] is not None:
                        pieces.append((pen_at(drawing['suffix_x']), drawing['suffix']))

                    _draw_run(
                        page,
                        pymupdf.Point(span['origin']),
                        pieces,
                        drawing['plan'],
                        drawing['size'],
                        drawing['color'],
                        drawing['hscale'],
                        drawing['tracking'],
                        drawing['line'].get('dir', (1.0, 0.0)),
                        stroke,
                    )
                    if drawing['plan']['mode'] != 'resource':
                        fonts_used.append(drawing['plan']['font'])
                    applied_count += 1

                if snapshot is not None:
                    snapshot.close()

        if applied_count == 0:
            raise PdfTextEditError('None of the submitted changes differ from the original text.')

        _repair_space_mappings(document, first_new_xref, fonts_used)
        output = document.tobytes(garbage=3, deflate=True)
        return output, {'edits': report, 'appliedCount': applied_count}
    finally:
        document.close()
