import io
import json
import os
import unittest
from pathlib import Path

import pymupdf
from PyPDF2 import PdfReader

import app as app_module
import pdf_text_editor


FIXTURE_PATH = Path(__file__).with_name('test.pdf')


class PdfApiTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()

    def test_compress_pdf_preserves_pages_and_never_increases_size(self):
        original = FIXTURE_PATH.read_bytes()

        compressed = app_module.compress_pdf(original)

        self.assertLessEqual(len(compressed), len(original))
        self.assertEqual(
            len(PdfReader(io.BytesIO(compressed)).pages),
            len(PdfReader(io.BytesIO(original)).pages),
        )

    def test_compress_endpoint_returns_pdf_and_size_metadata(self):
        original = FIXTURE_PATH.read_bytes()

        response = self.client.post(
            '/api/compress',
            data={'file': (io.BytesIO(original), 'Sample Document.pdf')},
            content_type='multipart/form-data',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'application/pdf')
        self.assertEqual(int(response.headers['X-Original-Size']), len(original))
        self.assertLessEqual(int(response.headers['X-Compressed-Size']), len(original))
        self.assertIn('Sample Document-compressed.pdf', response.headers['Content-Disposition'])
        self.assertEqual(len(PdfReader(io.BytesIO(response.data)).pages), 3)

    def test_compress_endpoint_rejects_non_pdf(self):
        response = self.client.post(
            '/api/compress',
            data={'file': (io.BytesIO(b'not a pdf'), 'notes.txt')},
            content_type='multipart/form-data',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b'Only PDF files', response.data)

    def test_compress_endpoint_rejects_invalid_pdf_content(self):
        response = self.client.post(
            '/api/compress',
            data={'file': (io.BytesIO(b'not a pdf'), 'fake.pdf')},
            content_type='multipart/form-data',
        )

        self.assertEqual(response.status_code, 400)

    def test_download_name_removes_path_and_unsafe_characters(self):
        unsafe_name = os.path.join('folder', 'taxes (final)!?.pdf')
        self.assertEqual(
            app_module.compressed_download_name(unsafe_name),
            'taxes final-compressed.pdf',
        )

    def test_page_selection_supports_ranges_and_removes_duplicates(self):
        self.assertEqual(
            app_module.parse_page_selection('3, 1-2, 3', page_count=3),
            [3, 1, 2],
        )

    def test_extract_pdf_pages_preserves_selected_order(self):
        original = FIXTURE_PATH.read_bytes()
        original_reader = PdfReader(io.BytesIO(original))

        extracted = app_module.extract_pdf_pages(original, [3, 1])
        extracted_reader = PdfReader(io.BytesIO(extracted))

        self.assertEqual(len(extracted_reader.pages), 2)
        self.assertEqual(
            extracted_reader.pages[0].mediabox,
            original_reader.pages[2].mediabox,
        )
        self.assertEqual(
            extracted_reader.pages[1].mediabox,
            original_reader.pages[0].mediabox,
        )

    def test_extract_endpoint_returns_selected_pages(self):
        original = FIXTURE_PATH.read_bytes()

        response = self.client.post(
            '/api/extract',
            data={
                'file': (io.BytesIO(original), 'Report.pdf'),
                'pages': '1,3',
            },
            content_type='multipart/form-data',
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.mimetype, 'application/pdf')
        self.assertEqual(response.headers['X-Selected-Pages'], '1,3')
        self.assertEqual(response.headers['X-Page-Count'], '2')
        self.assertEqual(len(PdfReader(io.BytesIO(response.data)).pages), 2)

    def test_extract_endpoint_rejects_out_of_range_page(self):
        original = FIXTURE_PATH.read_bytes()

        response = self.client.post(
            '/api/extract',
            data={
                'file': (io.BytesIO(original), 'Report.pdf'),
                'pages': '4',
            },
            content_type='multipart/form-data',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b'outside this PDF', response.data)


def build_synthetic_pdf():
    """A PDF with base-14 (non-embedded) fonts, sideways text and a rotated page."""
    document = pymupdf.open()
    page = document.new_page(width=400, height=300)
    page.insert_text((50, 80), 'Plain Helvetica heading', fontname='helv', fontsize=18,
                     color=(0.1, 0.2, 0.6))
    page.insert_text((50, 120), 'Times italic body copy', fontname='tiit', fontsize=11)

    writer = pymupdf.TextWriter(page.rect)
    writer.append(pymupdf.Point(360, 250), 'sideways', font=pymupdf.Font('cour'), fontsize=10)
    writer.write_text(page, morph=(pymupdf.Point(360, 250), pymupdf.Matrix(0, -1, 1, 0, 0, 0)))

    rotated = document.new_page(width=400, height=300)
    rotated.insert_text((40, 60), 'Rotated page heading', fontname='hebo', fontsize=14)
    rotated.set_rotation(90)

    try:
        return document.tobytes()
    finally:
        document.close()


class PdfTextEditingWithoutEmbeddedFontsTests(unittest.TestCase):
    """PDFs that rely on the base-14 fonts, sideways text and rotated pages."""

    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()
        self.original = build_synthetic_pdf()

    def analyze(self):
        response = self.client.post(
            '/api/edit/analyze',
            data={'file': (io.BytesIO(self.original), 'Synthetic.pdf')},
            content_type='multipart/form-data',
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.get_json()

    def test_rotated_page_is_measured_in_the_orientation_it_is_displayed(self):
        payload = self.analyze()
        rotated = payload['pages'][1]

        self.assertEqual(rotated['rotation'], 90)
        self.assertAlmostEqual(rotated['width'], 300.0, places=1)
        self.assertAlmostEqual(rotated['height'], 400.0, places=1)

    def test_sideways_text_reports_its_writing_angle(self):
        spans = self.analyze()['pages'][0]['spans']

        sideways = next(span for span in spans if span['text'].startswith('sideways'))
        self.assertEqual(abs(sideways['angle']), 90.0)

    def test_a_standard_font_is_reused_rather_than_embedded(self):
        payload = self.analyze()
        spans = payload['pages'][0]['spans']
        heading = spans[0]
        self.assertFalse(heading['fontEmbedded'])

        response = self.client.post(
            '/api/edit/apply',
            data={
                'file': (io.BytesIO(self.original), 'Synthetic.pdf'),
                'edits': json.dumps([
                    {
                        'id': heading['id'], 'page': 1,
                        'text': 'Rewritten heading', 'originalText': heading['text'],
                    },
                    {
                        'id': payload['pages'][1]['spans'][0]['id'], 'page': 2,
                        'text': 'Rotated rewrite',
                        'originalText': payload['pages'][1]['spans'][0]['text'],
                    },
                ]),
            },
            content_type='multipart/form-data',
        )

        self.assertEqual(response.status_code, 200, response.data)
        report = json.loads(response.headers['X-Edit-Report'])
        # A standard font the reader supplies is referenced, never re-embedded,
        # so the rewritten text is drawn by exactly the same font as its page.
        self.assertEqual(
            [item['fontSource'] for item in report],
            ['original-resource', 'original-resource'],
        )
        self.assertEqual([item['fontName'] for item in report], ['Helvetica', 'Helvetica-Bold'])
        self.assertFalse(
            [item for item in report if item['warnings']],
            'reusing the page font needs no caveat',
        )

        edited = pymupdf.open(stream=response.data, filetype='pdf')
        try:
            self.assertEqual(edited[1].rotation, 90)
            self.assertIn('Rewritten heading', edited[0].get_text())
            self.assertIn('Rotated rewrite', edited[1].get_text())
            self.assertNotIn('Plain Helvetica heading', edited[0].get_text())
            self.assertIn('Times italic body copy', edited[0].get_text())
            # Nothing new was embedded to do it.
            self.assertEqual(
                {name for _, _, _, name, *_ in edited[0].get_fonts(full=True)},
                {'Helvetica', 'Times-Italic', 'Courier'},
            )
        finally:
            edited.close()


def build_payroll_pdf(border_width=0.03):
    """A monospaced printout whose font is not embedded and is faux-bolded.

    This is the shape of a lot of real-world payroll and mainframe output: the
    weight comes from stroking each glyph, which the text extractor cannot see.
    """
    document = pymupdf.open()
    page = document.new_page(width=330, height=120)
    rows = [
        ('COMPANY:', 'Can-Tech Services'),
        ('NAME, FIRST NAME:', 'Bitara, Bismark'),
        ('EMPL.NO:', '000028714'),
        ('FUNCTION:', 'General Labour'),
    ]
    y = 28
    for label, value in rows:
        for x, text in ((18, label), (135, value)):
            page.insert_text((x, y), text, fontname='cour', fontsize=8.5,
                             render_mode=2, border_width=border_width)
        y += 16
    try:
        return document.tobytes()
    finally:
        document.close()


def build_condensed_pdf():
    """Monospaced text squeezed with `Tz`, the way fixed-pitch reports are set."""
    document = pymupdf.open()
    page = document.new_page(width=330, height=120)
    page.insert_text((18, 40), 'CONDENSED ROW ONE', fontname='cour', fontsize=10,
                     render_mode=0)
    page.insert_text((18, 60), 'PLAIN ROW', fontname='cour', fontsize=10)
    raw = document.tobytes().replace(b'BT\n', b'BT\n82 Tz\n')
    document.close()
    return raw


def build_fixed_pitch_report_pdf():
    """A payroll-style report: labels in one column, values padded with spaces.

    Two traps live here. Each value line starts at the left margin and is
    padded out with spaces, so its bounding box spans the labels beside it;
    and the rows sit 9pt apart while the glyph boxes are ~12.5pt tall, so
    neighbouring rows overlap vertically.
    """
    document = pymupdf.open()
    page = document.new_page(width=420, height=140)
    labels = ['COMPANY:', 'NAME, FIRST NAME:', 'EMPL.NO:', 'FUNCTION:']
    values = ['Can-Tech Services', 'Bitara, Bismark', '000028714', 'General Labour']
    y = 30
    for label, value in zip(labels, values):
        page.insert_text((18, y), label, fontname='helv', fontsize=8)
        # The value line is one run that starts at the margin, exactly as a
        # fixed-pitch report emits it.
        page.insert_text((18, y), f'{"":>24}{value}{"":>20}ADJ.:',
                         fontname='cour', fontsize=10)
        y += 9
    try:
        return document.tobytes()
    finally:
        document.close()


def ink_per_character(pdf_bytes, text):
    """Average darkness per visible character of a run, for weight comparisons."""
    document = pymupdf.open(stream=pdf_bytes, filetype='pdf')
    try:
        matches = document[0].search_for(text)
        if not matches:
            raise AssertionError(f'{text!r} is not on the page')
        rect = matches[0]
        rect.y0 -= 3
        rect.y1 += 3
        pixmap = document[0].get_pixmap(clip=rect, dpi=300,
                                        colorspace=pymupdf.csGRAY, alpha=False)
        return sum(255 - value for value in pixmap.samples) / len(text.replace(' ', ''))
    finally:
        document.close()


class PdfTextFidelityTests(unittest.TestCase):
    """Regressions for edits that came out lighter, wider or silently restyled."""

    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()
        self.original = build_payroll_pdf()

    def span_for(self, pdf_bytes, prefix):
        response = self.client.post(
            '/api/edit/analyze',
            data={'file': (io.BytesIO(pdf_bytes), 'Payroll.pdf')},
            content_type='multipart/form-data',
        )
        self.assertEqual(response.status_code, 200, response.data)
        spans = response.get_json()['pages'][0]['spans']
        return next(span for span in spans if span['text'].startswith(prefix))

    def rewrite(self, pdf_bytes, span, text):
        response = self.client.post(
            '/api/edit/apply',
            data={
                'file': (io.BytesIO(pdf_bytes), 'Payroll.pdf'),
                'edits': json.dumps([{
                    'id': span['id'], 'page': 1,
                    'text': text, 'originalText': span['text'],
                }]),
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.data, json.loads(response.headers['X-Edit-Report'])[0]

    def test_a_standard_font_is_reused_so_the_line_matches_its_neighbours(self):
        span = self.span_for(self.original, 'Bitara')
        self.assertFalse(span['fontEmbedded'])

        edited, report = self.rewrite(self.original, span, 'Stephen, Afful')

        # Courier is not embedded, but the reader supplies it: referencing the
        # page's own resource means the line is drawn by the very same font as
        # the rows above and below it.
        self.assertEqual(report['fontSource'], 'original-resource')
        self.assertEqual(report['fontName'], 'Courier')
        self.assertEqual(
            len(pymupdf.open(stream=edited, filetype='pdf')[0].get_fonts()),
            len(pymupdf.open(stream=self.original, filetype='pdf')[0].get_fonts()),
            'no extra font should be embedded',
        )

    def test_a_font_change_is_never_made_silently(self):
        """Anything other than the page's own font has to be declared."""
        source = FIXTURE_PATH.read_bytes()
        response = self.client.post(
            '/api/edit/analyze',
            data={'file': (io.BytesIO(source), 'Sample.pdf')},
            content_type='multipart/form-data',
        )
        span = response.get_json()['pages'][0]['spans'][0]

        for replacement in ('Q!Q!Q!', 'Annual Document Centre', 'Document Analyzer'):
            with self.subTest(replacement=replacement):
                applied = self.client.post(
                    '/api/edit/apply',
                    data={
                        'file': (io.BytesIO(source), 'Sample.pdf'),
                        'edits': json.dumps([{
                            'id': span['id'], 'page': 1,
                            'text': replacement, 'originalText': span['text'],
                        }]),
                    },
                    content_type='multipart/form-data',
                )
                self.assertEqual(applied.status_code, 200, applied.data)
                item = json.loads(applied.headers['X-Edit-Report'])[0]
                if item['fontSource'] != 'original-resource':
                    self.assertTrue(
                        item['warnings'],
                        f"{item['fontSource']} must be reported to the user",
                    )

    def test_a_condensed_run_keeps_its_real_size_and_squeeze(self):
        """`82 Tz /F3 10 Tf` is 10pt at 82%, not 9.06pt at 100%."""
        condensed = build_condensed_pdf()
        span = self.span_for(condensed, 'CONDENSED')

        self.assertAlmostEqual(span['fontSize'], 10.0, places=2)
        self.assertAlmostEqual(span['horizontalScale'], 0.82, places=3)

        edited, report = self.rewrite(condensed, span, 'CONDENSED ROW TWO')
        self.assertAlmostEqual(report['fontSize'], 10.0, places=2)
        self.assertAlmostEqual(report['horizontalScale'], 0.82, places=3)

        rewritten = self.span_for(edited, 'CONDENSED ROW TWO')
        self.assertAlmostEqual(rewritten['fontSize'], 10.0, places=2)
        self.assertAlmostEqual(rewritten['horizontalScale'], 0.82, places=3)

    def test_a_condensed_run_keeps_the_original_character_pitch(self):
        condensed = build_condensed_pdf()
        span = self.span_for(condensed, 'CONDENSED')
        pitch = (span['bbox'][2] - span['bbox'][0]) / len(span['text'])

        edited, _ = self.rewrite(condensed, span, 'CONDENSED ROW TWO')

        rewritten = self.span_for(edited, 'CONDENSED ROW TWO')
        new_pitch = (rewritten['bbox'][2] - rewritten['bbox'][0]) / len(rewritten['text'])
        self.assertAlmostEqual(new_pitch, pitch, delta=0.02)

    def test_faux_bold_weight_is_matched_instead_of_coming_out_lighter(self):
        span = self.span_for(self.original, 'Bitara')
        reference = ink_per_character(self.original, 'General Labour')

        edited, report = self.rewrite(self.original, span, 'Stephen, Afful')

        self.assertGreater(report['strokeWidth'], 0, 'the stroked original must be detected')
        weight = ink_per_character(edited, 'Stephen, Afful') / reference
        self.assertGreater(weight, 0.85, f'rewritten line is too light ({weight:.0%})')
        self.assertLess(weight, 1.15, f'rewritten line is too heavy ({weight:.0%})')

    def test_plain_text_is_not_given_a_stroke_it_never_had(self):
        plain = build_payroll_pdf(border_width=0)
        span = self.span_for(plain, 'Bitara')

        _, report = self.rewrite(plain, span, 'Stephen, Afful')

        self.assertEqual(report['strokeWidth'], 0.0)

    def test_a_shorter_replacement_is_not_reported_as_wider(self):
        span = self.span_for(self.original, 'Bitara')

        _, report = self.rewrite(self.original, span, 'Stephen, Afful')

        self.assertFalse(
            [warning for warning in report['warnings'] if 'wider' in warning],
            'a 14-character replacement for 15 characters cannot be wider',
        )

    def test_replacement_keeps_the_documents_own_letter_spacing(self):
        span = self.span_for(self.original, 'Bitara')
        original_width = span['bbox'][2] - span['bbox'][0]
        per_character = original_width / len(span['text'])

        edited, _ = self.rewrite(self.original, span, 'Stephen, Afful')

        rewritten = self.span_for(edited, 'Stephen')
        new_per_character = (rewritten['bbox'][2] - rewritten['bbox'][0]) / len(rewritten['text'])
        self.assertAlmostEqual(new_per_character, per_character, delta=0.05)

    def test_respacing_does_not_change_the_font_size_readers_see(self):
        span = self.span_for(self.original, 'Bitara')

        edited, report = self.rewrite(self.original, span, 'Stephen, Afful')

        self.assertEqual(report['appliedFontSize'], report['fontSize'])
        self.assertAlmostEqual(self.span_for(edited, 'Stephen')['fontSize'],
                               span['fontSize'], places=2)


class PdfRedactionScopeTests(unittest.TestCase):
    """Replacing one run must not disturb anything else on the page."""

    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()
        self.original = build_fixed_pitch_report_pdf()

    def rewrite(self, old, new):
        response = self.client.post(
            '/api/edit/analyze',
            data={'file': (io.BytesIO(self.original), 'Report.pdf')},
            content_type='multipart/form-data',
        )
        self.assertEqual(response.status_code, 200, response.data)
        span = next(
            item for item in response.get_json()['pages'][0]['spans']
            if old in item['text']
        )
        applied = self.client.post(
            '/api/edit/apply',
            data={
                'file': (io.BytesIO(self.original), 'Report.pdf'),
                'edits': json.dumps([{
                    'id': span['id'], 'page': 1,
                    'text': span['text'].replace(old, new),
                    'originalText': span['text'],
                }]),
            },
            content_type='multipart/form-data',
        )
        self.assertEqual(applied.status_code, 200, applied.data)
        return applied.data

    @staticmethod
    def text_of(pdf_bytes):
        document = pymupdf.open(stream=pdf_bytes, filetype='pdf')
        try:
            return document[0].get_text().replace('\xa0', ' ')
        finally:
            document.close()

    def test_editing_a_padded_line_keeps_the_labels_beside_it(self):
        edited = self.text_of(self.rewrite('Bitara, Bismark', 'Afful Stephen'))

        self.assertIn('Afful Stephen', edited)
        for label in ('COMPANY:', 'NAME, FIRST NAME:', 'EMPL.NO:', 'FUNCTION:'):
            self.assertIn(label, edited, f'{label} was swept up by the redaction')

    def test_editing_a_line_keeps_the_rows_above_and_below(self):
        edited = self.text_of(self.rewrite('Bitara, Bismark', 'Afful Stephen'))

        for neighbour in ('Can-Tech Services', '000028714', 'General Labour'):
            self.assertIn(neighbour, edited, f'{neighbour} was swept up by the redaction')

    def test_nothing_but_the_edited_words_is_removed(self):
        before = self.text_of(self.original).split()
        after = self.text_of(self.rewrite('Bitara, Bismark', 'Afful Stephen')).split()

        lost = [
            word for word in set(before)
            if before.count(word) > after.count(word) and word not in ('Bitara,', 'Bismark')
        ]
        self.assertEqual(lost, [], f'unexpectedly removed: {lost}')

    def test_the_trailing_column_on_the_edited_line_survives(self):
        edited = self.text_of(self.rewrite('Bitara, Bismark', 'Afful Stephen'))

        self.assertEqual(edited.count('ADJ.:'), self.text_of(self.original).count('ADJ.:'))


class PdfTextEditingTests(unittest.TestCase):
    """The editor's promise is that replaced text keeps the original typography."""

    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()
        self.original = FIXTURE_PATH.read_bytes()

    def analyze(self, **form):
        response = self.client.post(
            '/api/edit/analyze',
            data={'file': (io.BytesIO(self.original), 'Report.pdf'), **form},
            content_type='multipart/form-data',
        )
        self.assertEqual(response.status_code, 200, response.data)
        return response.get_json()

    def apply(self, edits, **form):
        return self.client.post(
            '/api/edit/apply',
            data={
                'file': (io.BytesIO(self.original), 'Report.pdf'),
                'edits': json.dumps(edits),
                **form,
            },
            content_type='multipart/form-data',
        )

    def first_span(self, payload, page_number=1):
        page = next(page for page in payload['pages'] if page['number'] == page_number)
        return page['spans'][0]

    def test_analyze_reports_typography_for_every_run_of_text(self):
        payload = self.analyze()

        self.assertEqual(payload['pageCount'], 3)
        self.assertFalse(payload['truncated'])

        page = payload['pages'][0]
        self.assertTrue(page['analyzed'])
        self.assertGreater(len(page['spans']), 0)
        self.assertAlmostEqual(page['width'], 792.0, places=1)

        span = self.first_span(payload)
        for key in ('id', 'text', 'bbox', 'origin', 'fontSize', 'fontName', 'color', 'cssFontFamily'):
            self.assertIn(key, span)
        self.assertGreater(span['fontSize'], 0)
        self.assertRegex(span['color'], r'^#[0-9a-f]{6}$')
        self.assertTrue(span['fontEmbedded'])

    def test_analyze_can_be_limited_to_chosen_pages(self):
        payload = self.analyze(pages='2')

        analyzed = [page['number'] for page in payload['pages'] if page['analyzed']]
        self.assertEqual(analyzed, [2])
        self.assertEqual(payload['pages'][0]['spans'], [])

    def test_edit_keeps_font_size_colour_and_baseline(self):
        span = self.first_span(self.analyze())
        replacement = ', '.join(['Donut'] * 2)  # uses only glyphs the subset has

        response = self.apply([{
            'id': span['id'],
            'page': 1,
            'text': replacement,
            'originalText': span['text'],
        }])

        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.headers['X-Edits-Applied'], '1')
        self.assertIn('Report-edited.pdf', response.headers['Content-Disposition'])

        edited = pymupdf.open(stream=response.data, filetype='pdf')
        try:
            self.assertEqual(edited.page_count, 3)
            match = next(
                new
                for block in edited[0].get_text('dict')['blocks'] if block['type'] == 0
                for line in block['lines'] for new in line['spans']
                if new['text'].startswith('Donut')
            )
            self.assertAlmostEqual(match['size'], span['fontSize'], places=2)
            self.assertAlmostEqual(match['origin'][0], span['origin'][0], places=2)
            self.assertAlmostEqual(match['origin'][1], span['origin'][1], places=2)
            self.assertEqual(pdf_text_editor._color_to_hex(match['color']), span['color'])
        finally:
            edited.close()

    def test_edit_leaves_the_rest_of_the_page_untouched(self):
        payload = self.analyze()
        span = self.first_span(payload)
        others = {other['text'] for other in payload['pages'][0]['spans'] if other['id'] != span['id']}

        response = self.apply([{
            'id': span['id'],
            'page': 1,
            'text': 'Donut',
            'originalText': span['text'],
        }])
        self.assertEqual(response.status_code, 200, response.data)

        edited = pymupdf.open(stream=response.data, filetype='pdf')
        try:
            blocks = edited[0].get_text('dict')['blocks']
            remaining = {
                new['text']
                for block in blocks if block['type'] == 0
                for line in block['lines'] for new in line['spans']
            }
            self.assertTrue(others.issubset(remaining))
            self.assertNotIn(span['text'], remaining)
            self.assertEqual(
                sum(1 for block in blocks if block['type'] == 1),
                sum(
                    1 for block in pymupdf.open(stream=self.original, filetype='pdf')[0]
                    .get_text('dict')['blocks'] if block['type'] == 1
                ),
            )
        finally:
            edited.close()

    def test_edited_text_stays_searchable_with_ordinary_spaces(self):
        span = self.first_span(self.analyze())

        response = self.apply([{
            'id': span['id'],
            'page': 1,
            'text': 'Donut and cream',
            'originalText': span['text'],
        }])
        self.assertEqual(response.status_code, 200, response.data)

        edited = pymupdf.open(stream=response.data, filetype='pdf')
        try:
            self.assertNotIn('\xa0', edited[0].get_text())
            self.assertTrue(edited[0].search_for('Donut and cream'))
        finally:
            edited.close()

    def test_edit_reports_when_a_substitute_font_was_needed(self):
        payload = self.analyze()
        span = next(
            item for item in payload['pages'][0]['spans']
            if item['usableCharacters'] and '#' not in item['usableCharacters']
        )

        response = self.apply([{
            'id': span['id'],
            'page': 1,
            'text': '###',
            'originalText': span['text'],
        }])

        self.assertEqual(response.status_code, 200, response.data)
        report = json.loads(response.headers['X-Edit-Report'])
        self.assertEqual(len(report), 1)
        self.assertTrue(report[0]['warnings'])

    def test_shrink_to_fit_reduces_the_size_only_when_asked(self):
        span = self.first_span(self.analyze())
        long_text = 'Donut ' * 12

        kept = json.loads(self.apply([{
            'id': span['id'], 'page': 1, 'text': long_text, 'originalText': span['text'],
        }]).headers['X-Edit-Report'])
        shrunk = json.loads(self.apply([{
            'id': span['id'], 'page': 1, 'text': long_text, 'originalText': span['text'],
        }], shrinkToFit='true').headers['X-Edit-Report'])

        self.assertEqual(kept[0]['appliedFontSize'], kept[0]['fontSize'])
        self.assertLess(shrunk[0]['appliedFontSize'], shrunk[0]['fontSize'])

    def test_edit_rejects_text_that_has_moved_on(self):
        span = self.first_span(self.analyze())

        response = self.apply([{
            'id': span['id'],
            'page': 1,
            'text': 'Donut',
            'originalText': 'something else entirely',
        }])

        self.assertEqual(response.status_code, 400)
        self.assertIn(b'changed since it was loaded', response.data)

    def test_edit_rejects_an_unknown_span(self):
        response = self.apply([{'id': 'p1b999l0s0', 'page': 1, 'text': 'Donut'}])

        self.assertEqual(response.status_code, 400)
        self.assertIn(b'Could not find', response.data)

    def test_edit_rejects_a_page_outside_the_document(self):
        response = self.apply([{'id': 'p9b0l0s0', 'page': 9, 'text': 'Donut'}])

        self.assertEqual(response.status_code, 400)
        self.assertIn(b'not in this PDF', response.data)

    def test_edit_rejects_an_empty_change_list(self):
        response = self.apply([])

        self.assertEqual(response.status_code, 400)
        self.assertIn(b'No text changes', response.data)

    def test_edit_rejects_a_change_that_changes_nothing(self):
        span = self.first_span(self.analyze())

        response = self.apply([{
            'id': span['id'], 'page': 1, 'text': span['text'], 'originalText': span['text'],
        }])

        self.assertEqual(response.status_code, 400)
        self.assertIn(b'differ from the original', response.data)

    def test_edit_endpoint_rejects_non_pdf(self):
        response = self.client.post(
            '/api/edit/analyze',
            data={'file': (io.BytesIO(b'not a pdf'), 'notes.txt')},
            content_type='multipart/form-data',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn(b'Only PDF files', response.data)


if __name__ == '__main__':
    unittest.main()
