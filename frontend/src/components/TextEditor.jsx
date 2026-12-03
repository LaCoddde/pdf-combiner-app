import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import pdfjs from '../pdf';
import './TextEditor.css';

const CANVAS_SUPERSAMPLE = 2;
const MAX_STAGE_WIDTH = 900;

/** Characters we never warn about, because the renderer handles them itself. */
const ALWAYS_AVAILABLE = new Set([' ', ' ', '\t']);

/**
 * Characters the user typed that the PDF's own font cannot draw. Anything the
 * line already contained is safe by definition, whatever the font report says.
 */
const findUnavailableCharacters = (text, span) => {
  if (!span.usableCharacters) return [];
  const available = new Set([...span.usableCharacters, ...span.text, ...ALWAYS_AVAILABLE]);
  const missing = new Set();
  for (const character of text) {
    if (!available.has(character)) missing.add(character);
  }
  return [...missing];
};

/**
 * Sample the page background around a run of text so an edit box can cover the
 * original glyphs without hiding the artwork they sat on.
 */
const sampleBackgroundColor = (canvas, span, scale) => {
  const context = canvas.getContext('2d', { willReadFrequently: true });
  if (!context) return null;

  const [x0, y0, x1, y1] = span.bbox;
  const ratio = (canvas.width / (canvas.clientWidth || 1)) || CANVAS_SUPERSAMPLE;
  const toDevice = (value) => Math.round(value * scale * ratio);
  const probes = [
    [toDevice((x0 + x1) / 2), toDevice(y0) - Math.round(2 * ratio)],
    [toDevice((x0 + x1) / 2), toDevice(y1) + Math.round(2 * ratio)],
    [toDevice(x0) - Math.round(3 * ratio), toDevice((y0 + y1) / 2)],
    [toDevice(x1) + Math.round(3 * ratio), toDevice((y0 + y1) / 2)],
  ];

  const samples = [];
  for (const [x, y] of probes) {
    if (x < 0 || y < 0 || x >= canvas.width || y >= canvas.height) continue;
    try {
      const [r, g, b] = context.getImageData(x, y, 1, 1).data;
      samples.push([r, g, b]);
    } catch {
      return null;
    }
  }
  if (!samples.length) return null;

  const average = samples
    .reduce((total, sample) => total.map((value, index) => value + sample[index]), [0, 0, 0])
    .map((value) => Math.round(value / samples.length));
  return `rgb(${average.join(', ')})`;
};

const EditableSpan = ({ span, scale, value, isEdited, background, onChange, onRevert }) => {
  const elementRef = useRef(null);
  const [isFocused, setIsFocused] = useState(false);

  // Only write into the DOM when the value diverges, so the caret stays put.
  useEffect(() => {
    const element = elementRef.current;
    if (element && element.textContent !== value) element.textContent = value;
  }, [value]);

  const size = span.fontSize * scale;
  const ascent = (span.ascender ?? 0.8) * span.fontSize;
  const descent = (span.descender ?? -0.2) * span.fontSize;
  const top = Math.min(span.bbox[1], span.origin[1] - ascent);
  const bottom = Math.max(span.bbox[3], span.origin[1] - descent);
  const covered = isFocused || isEdited;
  const missing = findUnavailableCharacters(value, span);

  const style = {
    left: `${span.bbox[0] * scale}px`,
    top: `${top * scale}px`,
    minWidth: `${Math.max(span.bbox[2] - span.bbox[0], 6) * scale}px`,
    height: `${(bottom - top) * scale}px`,
    lineHeight: `${(bottom - top) * scale}px`,
    fontSize: `${size}px`,
    fontFamily: span.cssFontFamily,
    fontWeight: span.bold ? 700 : 400,
    fontStyle: span.italic ? 'italic' : 'normal',
    color: covered ? span.color : 'transparent',
    background: covered ? background || '#ffffff' : 'transparent',
    transform: span.angle ? `rotate(${span.angle}deg)` : undefined,
    transformOrigin: 'left center',
  };

  return (
    <div className="span-slot" style={style}>
      <div
        ref={elementRef}
        className={`span-input${isEdited ? ' edited' : ''}${missing.length ? ' unsupported' : ''}`}
        contentEditable
        suppressContentEditableWarning
        spellCheck={false}
        role="textbox"
        tabIndex={0}
        aria-label={`Edit text: ${span.text}`}
        title={`${span.text}\n${span.fontName} · ${span.fontSize}pt${
          span.fontEmbedded
            ? ' · embedded in this PDF'
            : span.fontSupplied
              ? ' · standard font, supplied by the reader'
              : ' · not embedded (edits use a close substitute)'
        }`}
        onFocus={() => setIsFocused(true)}
        onBlur={() => setIsFocused(false)}
        onInput={(event) => onChange(span, event.currentTarget.textContent ?? '')}
        onPaste={(event) => {
          event.preventDefault();
          const plain = event.clipboardData.getData('text/plain').replace(/\s*\n\s*/g, ' ');
          document.execCommand('insertText', false, plain);
        }}
        onKeyDown={(event) => {
          if (event.key === 'Enter') {
            event.preventDefault();
            event.currentTarget.blur();
          }
          if (event.key === 'Escape') {
            event.preventDefault();
            onRevert(span);
            event.currentTarget.blur();
          }
        }}
      />
      {isEdited && (
        <button
          type="button"
          className="span-revert"
          title={`Undo this change (back to "${span.text}")`}
          aria-label={`Undo change to ${span.text}`}
          onMouseDown={(event) => event.preventDefault()}
          onClick={() => onRevert(span)}
        >
          ↺
        </button>
      )}
    </div>
  );
};

const TextEditor = ({ file, apiBaseUrl, edits, onEditsChange }) => {
  const [analysis, setAnalysis] = useState(null);
  const [status, setStatus] = useState('loading');
  const [errorMessage, setErrorMessage] = useState('');
  const [pdf, setPdf] = useState(null);
  const [pageNumber, setPageNumber] = useState(1);
  const [scale, setScale] = useState(1);
  const [backgrounds, setBackgrounds] = useState({});

  const stageRef = useRef(null);
  const canvasRef = useRef(null);

  // Load the page text and the rendered pages together.
  useEffect(() => {
    let cancelled = false;
    let loadingTask;

    setStatus('loading');
    setErrorMessage('');
    setAnalysis(null);
    setPdf(null);
    setPageNumber(1);
    onEditsChange([]);

    const load = async () => {
      try {
        const formData = new FormData();
        formData.append('file', file);
        const [response, buffer] = await Promise.all([
          fetch(`${apiBaseUrl}/api/edit/analyze`, { method: 'POST', body: formData }),
          file.arrayBuffer(),
        ]);
        if (!response.ok) throw new Error((await response.text()) || 'Could not read this PDF.');
        const payload = await response.json();
        if (cancelled) return;

        loadingTask = pdfjs.getDocument({ data: buffer });
        const loadedPdf = await loadingTask.promise;
        if (cancelled) {
          await loadedPdf.destroy();
          return;
        }

        setAnalysis(payload);
        setPdf(loadedPdf);
        setStatus('ready');
      } catch (error) {
        if (cancelled) return;
        setErrorMessage(error.message || 'Could not read this PDF.');
        setStatus('error');
      }
    };

    load();
    return () => {
      cancelled = true;
      loadingTask?.destroy();
    };
  }, [file, apiBaseUrl, onEditsChange]);

  const page = useMemo(
    () => analysis?.pages.find((item) => item.number === pageNumber) ?? null,
    [analysis, pageNumber],
  );

  // Fit the page to the available width.
  useEffect(() => {
    if (!page) return undefined;
    const element = stageRef.current?.parentElement;
    if (!element) return undefined;

    const resize = () => {
      const available = Math.min(element.clientWidth, MAX_STAGE_WIDTH);
      if (available > 0) setScale(available / page.width);
    };
    resize();

    const observer = new ResizeObserver(resize);
    observer.observe(element);
    return () => observer.disconnect();
  }, [page]);

  // Render the current page and sample the colour behind each run of text.
  useEffect(() => {
    if (!pdf || !page || scale <= 0) return undefined;
    let cancelled = false;
    let renderTask;

    const render = async () => {
      try {
        const pdfPage = await pdf.getPage(pageNumber);
        const viewport = pdfPage.getViewport({ scale });
        const canvas = canvasRef.current;
        if (!canvas || cancelled) return;

        canvas.width = Math.ceil(viewport.width * CANVAS_SUPERSAMPLE);
        canvas.height = Math.ceil(viewport.height * CANVAS_SUPERSAMPLE);
        canvas.style.width = `${viewport.width}px`;
        canvas.style.height = `${viewport.height}px`;

        renderTask = pdfPage.render({
          canvasContext: canvas.getContext('2d', { willReadFrequently: true }),
          viewport,
          transform: [CANVAS_SUPERSAMPLE, 0, 0, CANVAS_SUPERSAMPLE, 0, 0],
        });
        await renderTask.promise;
        if (cancelled) return;

        const sampled = {};
        for (const span of page.spans) {
          sampled[span.id] = sampleBackgroundColor(canvas, span, scale);
        }
        setBackgrounds(sampled);
        pdfPage.cleanup();
      } catch (error) {
        if (!cancelled && error?.name !== 'RenderingCancelledException') {
          setErrorMessage('This page could not be displayed.');
        }
      }
    };

    render();
    return () => {
      cancelled = true;
      renderTask?.cancel();
    };
  }, [pdf, page, pageNumber, scale]);

  const editsById = useMemo(
    () => new Map(edits.map((edit) => [edit.id, edit])),
    [edits],
  );

  const handleChange = useCallback((span, text) => {
    const remaining = edits.filter((edit) => edit.id !== span.id);
    onEditsChange(
      text === span.text
        ? remaining
        : [...remaining, { id: span.id, page: span.page, text, originalText: span.text }],
    );
  }, [edits, onEditsChange]);

  const handleRevert = useCallback((span) => {
    onEditsChange(edits.filter((edit) => edit.id !== span.id));
  }, [edits, onEditsChange]);

  if (status === 'loading') {
    return <p className="text-editor-status">Reading the text and fonts in this PDF...</p>;
  }
  if (status === 'error' || !analysis || !page) {
    return (
      <p className="text-editor-status error">
        {errorMessage || 'The text in this PDF could not be read.'}
      </p>
    );
  }

  const unsupportedEdits = edits.filter((edit) => {
    const span = page.spans.find((item) => item.id === edit.id);
    return span && findUnavailableCharacters(edit.text, span).length > 0;
  });
  const editableSpanCount = analysis.pages.reduce((total, item) => total + item.spans.length, 0);
  // What limits an edit is the character set a subset carries, not whether the
  // font is embedded: a standard font the reader supplies can draw anything.
  const restrictedCount = page.spans.filter((span) => span.usableCharacters).length;

  return (
    <section className="text-editor" aria-labelledby="text-editor-title">
      <div className="text-editor-header">
        <div>
          <h3 id="text-editor-title">Click any text to edit it</h3>
          <p>
            {edits.length} {edits.length === 1 ? 'change' : 'changes'} across{' '}
            {analysis.pageCount} {analysis.pageCount === 1 ? 'page' : 'pages'}
          </p>
        </div>
        <div className="text-editor-actions">
          <button
            type="button"
            onClick={() => setPageNumber((current) => Math.max(1, current - 1))}
            disabled={pageNumber === 1}
          >
            ‹ Prev
          </button>
          <span className="page-indicator">Page {pageNumber} / {analysis.pageCount}</span>
          <button
            type="button"
            onClick={() => setPageNumber((current) => Math.min(analysis.pageCount, current + 1))}
            disabled={pageNumber === analysis.pageCount}
          >
            Next ›
          </button>
          <button type="button" onClick={() => onEditsChange([])} disabled={edits.length === 0}>
            Reset all
          </button>
        </div>
      </div>

      <div className="page-stage-wrap">
        <div
          ref={stageRef}
          className="page-stage"
          style={{ width: `${page.width * scale}px`, height: `${page.height * scale}px` }}
        >
          <canvas ref={canvasRef} />
          <div className="span-layer">
            {page.spans.map((span) => (
              <EditableSpan
                key={span.id}
                span={span}
                scale={scale}
                value={editsById.get(span.id)?.text ?? span.text}
                isEdited={editsById.has(span.id)}
                background={backgrounds[span.id]}
                onChange={handleChange}
                onRevert={handleRevert}
              />
            ))}
          </div>
        </div>
      </div>

      {page.spans.length === 0 && (
        <p className="text-editor-note warning">
          No editable text on this page. Scanned pages hold pictures of words rather than text.
        </p>
      )}

      {unsupportedEdits.length > 0 && (
        <p className="text-editor-note warning">
          {unsupportedEdits.length === 1 ? 'One line uses' : `${unsupportedEdits.length} lines use`}{' '}
          characters this PDF never embedded. Those lines will be saved in a close substitute font
          instead of the original.
        </p>
      )}

      {restrictedCount > 0 && (
        <p className="text-editor-note warning">
          {restrictedCount === page.spans.length
            ? 'Every line on this page uses'
            : `${restrictedCount} of ${page.spans.length} lines on this page use`}{' '}
          a font this PDF embeds only in part. Those lines are outlined in amber the moment you
          type a character it does not carry, and such a line falls back to a close substitute.
        </p>
      )}

      {analysis.truncated && (
        <p className="text-editor-note warning">
          This PDF has more text than the editor loads at once, so later pages were left out.
        </p>
      )}

      <p className="text-editor-note">
        {editableSpanCount} editable lines. The preview below your cursor is an approximation — the
        saved PDF reuses the document&apos;s own embedded fonts, sizes, colours and baselines.
      </p>
    </section>
  );
};

export default TextEditor;
