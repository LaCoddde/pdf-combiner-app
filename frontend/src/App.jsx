import { useCallback, useEffect, useState } from 'react';
import FileUpload from './components/FileUpload';
import FileList from './components/FileList';
import PageSelector from './components/PageSelector';
import TextEditor from './components/TextEditor';
import './App.css';

const API_BASE_URL = (import.meta.env.VITE_API_BASE_URL || 'http://127.0.0.1:5000').replace(/\/$/, '');
const API_URLS = {
  combine: `${API_BASE_URL}/api/combine`,
  compress: `${API_BASE_URL}/api/compress`,
  extract: `${API_BASE_URL}/api/extract`,
  edit: `${API_BASE_URL}/api/edit/apply`,
};

const SUPPORTED_MIME_TYPES = [
  'application/pdf',
  'image/png',
  'image/jpeg',
  'image/jpg',
  'image/heic',
  'image/heif',
  'image/webp',
  'image/tiff',
  'image/x-tiff',
];

const SUPPORTED_EXTENSIONS = [
  'pdf',
  'png',
  'jpg',
  'jpeg',
  'heic',
  'heif',
  'webp',
  'tif',
  'tiff',
];

const getExtension = (filename = '') =>
  filename.includes('.') ? filename.split('.').pop().toLowerCase() : '';

const isPdf = (file) => file.type === 'application/pdf' || getExtension(file.name) === 'pdf';

const isSupportedFile = (file) =>
  SUPPORTED_MIME_TYPES.includes(file.type) || SUPPORTED_EXTENSIONS.includes(getExtension(file.name));

const formatFileSize = (bytes) => {
  if (!Number.isFinite(bytes)) return '';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`;
};

const DOWNLOAD_NAMES = {
  combine: () => 'combined.pdf',
  compress: (stem) => `${stem}-compressed.pdf`,
  extract: (stem) => `${stem}-selected-pages.pdf`,
  edit: (stem) => `${stem}-edited.pdf`,
};

/** Count how many rewritten lines kept the PDF's own font versus a substitute. */
const summarizeFontSources = (header) => {
  if (!header) return null;
  try {
    const report = JSON.parse(header);
    const own = report.filter((item) => item.fontSource === 'original-resource').length;
    const reused = report.filter(
      (item) => item.fontSource === 'original-resource' || item.fontSource === 'embedded',
    ).length;
    return { own, reused, substituted: report.length - reused, total: report.length };
  } catch {
    return null;
  }
};

/** Pull the fidelity warnings out of the server's edit report, one per line. */
const parseEditWarnings = (header) => {
  if (!header) return [];
  try {
    const seen = new Set();
    return JSON.parse(header)
      .flatMap((item) =>
        (item.warnings ?? []).map((warning) => ({
          key: `${item.id}:${warning}`,
          line: item.originalText ?? '',
          warning,
        })),
      )
      .filter(({ key }) => !seen.has(key) && seen.add(key));
  } catch {
    return [];
  }
};

const MODE_CONTENT = {
  combine: {
    title: 'Combine files',
    description: 'Merge PDFs and common image formats into one PDF in the order selected.',
    uploadLabel: 'Choose PDFs or images to combine',
    action: 'Combine Files',
    loading: 'Combining...',
  },
  compress: {
    title: 'Compress a PDF',
    description: 'Reduces file size while keeping text sharp and images readable. Already optimized PDFs may not shrink.',
    uploadLabel: 'Choose one PDF to compress',
    action: 'Compress PDF',
    loading: 'Compressing...',
  },
  extract: {
    title: 'Extract pages',
    description: 'Choose the pages you want and save them as a new PDF without changing their quality.',
    uploadLabel: 'Choose one PDF to select pages from',
    action: 'Save Selected Pages',
    loading: 'Saving pages...',
  },
  edit: {
    title: 'Edit text',
    description: "Click any line on the page and retype it. Replacements reuse the PDF's own embedded font, size, colour and baseline, so the page keeps its original look.",
    uploadLabel: 'Choose one PDF to edit',
    action: 'Save Edited PDF',
    loading: 'Saving changes...',
  },
};

function App() {
  const [mode, setMode] = useState('combine');
  const [selectedFiles, setSelectedFiles] = useState([]);
  const [selectedPages, setSelectedPages] = useState([]);
  const [textEdits, setTextEdits] = useState([]);
  const [isLoading, setIsLoading] = useState(false);
  const [download, setDownload] = useState(null);

  useEffect(() => () => {
    if (download?.url) window.URL.revokeObjectURL(download.url);
  }, [download]);

  const clearDownload = () => setDownload(null);

  // Stable identity so the editor does not re-analyze the PDF on every render.
  const handleTextEditsChange = useCallback((nextEdits) => {
    setTextEdits(nextEdits);
    setDownload(null);
  }, []);

  const handleModeChange = (nextMode) => {
    if (nextMode === mode) return;
    clearDownload();
    setSelectedFiles([]);
    setSelectedPages([]);
    setTextEdits([]);
    setMode(nextMode);
  };

  const handleFilesSelected = (files) => {
    clearDownload();

    if (mode !== 'combine') {
      const pdfFiles = files.filter(isPdf);
      const rejected = files.filter((file) => !isPdf(file));

      if (rejected.length) {
        alert(`This tool currently supports PDFs only. Skipped: ${rejected.map((file) => file.name).join(', ')}`);
      }
      if (pdfFiles.length > 1) {
        alert('Please choose one PDF at a time. The first PDF was selected.');
      }
      if (pdfFiles.length) {
        setSelectedFiles([pdfFiles[0]]);
        setSelectedPages([]);
        setTextEdits([]);
      }
      return;
    }

    const validFiles = files.filter(isSupportedFile);
    const rejected = files.filter((file) => !isSupportedFile(file));

    if (rejected.length) {
      alert(`These files were skipped because they are not supported: ${rejected.map((file) => file.name).join(', ')}`);
    }
    if (validFiles.length) {
      setSelectedFiles((previousFiles) => [...previousFiles, ...validFiles]);
    }
  };

  const handleRemoveFile = (fileIndex) => {
    clearDownload();
    setSelectedFiles((previousFiles) => previousFiles.filter((_, index) => index !== fileIndex));
    if (mode === 'extract') setSelectedPages([]);
    if (mode === 'edit') setTextEdits([]);
  };

  const handleProcess = async () => {
    setIsLoading(true);
    clearDownload();

    const formData = new FormData();
    if (mode === 'combine') {
      selectedFiles.forEach((file) => formData.append('files', file));
    } else {
      formData.append('file', selectedFiles[0]);
      if (mode === 'extract') formData.append('pages', selectedPages.join(','));
      if (mode === 'edit') formData.append('edits', JSON.stringify(textEdits));
    }

    try {
      const response = await fetch(API_URLS[mode], {
        method: 'POST',
        body: formData,
      });

      if (!response.ok) {
        const message = await response.text();
        throw new Error(message || 'The server could not process the file.');
      }

      const blob = await response.blob();
      const url = window.URL.createObjectURL(blob);
      const originalSizeHeader = response.headers.get('X-Original-Size');
      const compressedSizeHeader = response.headers.get('X-Compressed-Size');
      const savingsHeader = response.headers.get('X-Savings-Percent');
      const editsAppliedHeader = response.headers.get('X-Edits-Applied');
      const editReportHeader = response.headers.get('X-Edit-Report');
      const sourceName = selectedFiles[0]?.name.replace(/\.pdf$/i, '') || 'document';

      setDownload({
        url,
        filename: DOWNLOAD_NAMES[mode](sourceName),
        originalSize: originalSizeHeader ? Number(originalSizeHeader) : null,
        compressedSize: compressedSizeHeader ? Number(compressedSizeHeader) : null,
        savingsPercent: savingsHeader ? Number(savingsHeader) : null,
        selectedPageCount: mode === 'extract' ? selectedPages.length : null,
        editsApplied: editsAppliedHeader ? Number(editsAppliedHeader) : null,
        editWarnings: parseEditWarnings(editReportHeader),
        fontSources: summarizeFontSources(editReportHeader),
        mode,
      });
      setSelectedFiles([]);
      setSelectedPages([]);
      setTextEdits([]);
    } catch (error) {
      console.error(`Error processing PDF in ${mode} mode:`, error);
      alert(error.message);
    } finally {
      setIsLoading(false);
    }
  };

  const isSinglePdfMode = mode !== 'combine';
  const content = MODE_CONTENT[mode];
  const actionDisabled =
    selectedFiles.length === 0 ||
    isLoading ||
    (mode === 'extract' && selectedPages.length === 0) ||
    (mode === 'edit' && textEdits.length === 0);

  return (
    <div className={`app-container${mode === 'edit' ? ' wide' : ''}`}>
      <header className="app-header">
        <h1>PDF Toolkit 📄</h1>
        <p>Combine, compress, extract pages, or edit the text inside a PDF.</p>
      </header>

      <div className="mode-switcher" aria-label="Choose a PDF tool">
        {[
          ['combine', 'Combine'],
          ['compress', 'Compress'],
          ['extract', 'Extract Pages'],
          ['edit', 'Edit Text'],
        ].map(([value, label]) => (
          <button
            key={value}
            type="button"
            className={`mode-button ${mode === value ? 'active' : ''}`}
            onClick={() => handleModeChange(value)}
            aria-pressed={mode === value}
          >
            {label}
          </button>
        ))}
      </div>

      <main className="app-main">
        {download ? (
          <div className="download-container" aria-live="polite">
            <h2>Your file is ready!</h2>
            {download.mode === 'compress' && (
              <div className="compression-result">
                <div>
                  <span>Before</span>
                  <strong>{formatFileSize(download.originalSize)}</strong>
                </div>
                <span className="result-arrow" aria-hidden="true">→</span>
                <div>
                  <span>After</span>
                  <strong>{formatFileSize(download.compressedSize)}</strong>
                </div>
                <p>
                  {download.savingsPercent > 0
                    ? `${download.savingsPercent.toFixed(1)}% smaller with high-quality compression.`
                    : 'This PDF was already optimized, so the original quality and size were preserved.'}
                </p>
              </div>
            )}
            {download.mode === 'extract' && (
              <p className="extract-result">
                Saved {download.selectedPageCount} selected {download.selectedPageCount === 1 ? 'page' : 'pages'} as a new PDF.
              </p>
            )}
            {download.mode === 'edit' && (
              <div className="edit-result">
                <p>
                  Rewrote {download.editsApplied} {download.editsApplied === 1 ? 'line' : 'lines'},
                  keeping the original sizes, colours, spacing and positions.
                </p>
                {download.fontSources && (
                  <p className="font-source-summary">
                    {download.fontSources.own === download.fontSources.total
                      ? `Drawn with this PDF's own font, so ${download.fontSources.total === 1 ? 'the line is' : 'the lines are'} rendered exactly like the text around ${download.fontSources.total === 1 ? 'it' : 'them'}.`
                      : download.fontSources.reused === 0
                        ? `This PDF has no font that can draw the characters you typed, so ${download.fontSources.total === 1 ? 'the line was' : 'they were'} redrawn in the closest standard match.`
                        : `${download.fontSources.reused} of ${download.fontSources.total} lines kept this PDF's own font; the rest fell back to a close substitute.`}
                  </p>
                )}
                {download.editWarnings.length > 0 && (
                  <ul className="edit-warnings">
                    {download.editWarnings.map(({ key, line, warning }) => (
                      <li key={key}>
                        {line && <strong>&ldquo;{line}&rdquo;</strong>} {warning}
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            )}
            <div className="download-actions">
              <a href={download.url} download={download.filename} className="download-button">
                Download
              </a>
              <button type="button" onClick={clearDownload} className="start-over-button">
                Start Over
              </button>
            </div>
          </div>
        ) : (
          <>
            <div className="tool-description">
              <h2>{content.title}</h2>
              <p>{content.description}</p>
            </div>

            <FileUpload
              onFilesSelected={handleFilesSelected}
              accept={isSinglePdfMode ? '.pdf,application/pdf' : '.pdf,image/*'}
              multiple={!isSinglePdfMode}
              label={content.uploadLabel}
            />

            <div className="file-list-container">
              <h2>Selected {isSinglePdfMode ? 'PDF' : `Files (${selectedFiles.length})`}</h2>
              {selectedFiles.length > 0 ? (
                <FileList files={selectedFiles} onRemoveFile={handleRemoveFile} />
              ) : (
                <p>No file selected yet.</p>
              )}
            </div>

            {mode === 'extract' && selectedFiles[0] && (
              <PageSelector
                file={selectedFiles[0]}
                selectedPages={selectedPages}
                onSelectionChange={setSelectedPages}
              />
            )}

            {mode === 'edit' && selectedFiles[0] && (
              <TextEditor
                file={selectedFiles[0]}
                apiBaseUrl={API_BASE_URL}
                edits={textEdits}
                onEditsChange={handleTextEditsChange}
              />
            )}

            <button
              className="primary-action-button"
              onClick={handleProcess}
              disabled={actionDisabled}
            >
              {isLoading ? content.loading : content.action}
            </button>
          </>
        )}
      </main>
    </div>
  );
}

export default App;
