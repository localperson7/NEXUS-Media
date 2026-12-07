import { useCallback, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  Check,
  Compass,
  Copy,
  Download,
  Eye,
  Hand,
  Loader2,
  RotateCcw,
  Share,
  X,
} from 'lucide-react';
import { formatBytes, getJobDownloadUrl } from '../api';
import type { JobResponse } from '../types';
import {
  IOS_SHARE_MAX_BYTES,
  buildSafeSafariClipboardTarget,
  inferMediaMimeType,
  isStandalonePWA,
  selectIOSDownloadStrategy,
} from '../utils/platform';

interface IOSDownloadSheetProps {
  job: JobResponse | null;
  authRequired: boolean;
  onClose: () => void;
  isStandaloneOverride?: boolean;
}

type SharePrepState =
  | { kind: 'idle' }
  | { kind: 'loading' }
  | { kind: 'ready'; file: File }
  | { kind: 'fallback_needed'; reason: 'too_large' | 'unsupported' }
  | { kind: 'error'; message: string };

async function copyTextSafely(text: string): Promise<boolean> {
  try {
    if (
      typeof navigator !== 'undefined' &&
      navigator.clipboard &&
      typeof navigator.clipboard.writeText === 'function'
    ) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Fall through to legacy selection copy fallback
  }

  try {
    const textarea = document.createElement('textarea');
    textarea.value = text;
    textarea.setAttribute('readonly', 'true');
    textarea.style.position = 'fixed';
    textarea.style.top = '-9999px';
    textarea.style.opacity = '0';
    document.body.appendChild(textarea);
    textarea.focus();
    textarea.select();
    const ok = document.execCommand('copy');
    document.body.removeChild(textarea);
    return ok;
  } catch {
    return false;
  }
}

export function IOSDownloadSheet({
  job,
  authRequired,
  onClose,
  isStandaloneOverride,
}: IOSDownloadSheetProps) {
  const [prep, setPrep] = useState<SharePrepState>({ kind: 'idle' });
  const [shareFeedback, setShareFeedback] = useState<string | null>(null);
  const [showPreview, setShowPreview] = useState(false);
  const [copyStatus, setCopyStatus] = useState<'idle' | 'copied' | 'failed'>(
    'idle'
  );
  const [longPressHint, setLongPressHint] = useState(false);

  const abortRef = useRef<AbortController | null>(null);

  const isStandalone = isStandaloneOverride ?? isStandalonePWA();
  const supportsWebShare =
    typeof navigator !== 'undefined' &&
    typeof navigator.share === 'function' &&
    typeof File !== 'undefined';

  const strategy = selectIOSDownloadStrategy({
    fileSizeBytes: job?.file_size_bytes,
    isStandalone,
    supportsWebShare,
  });

  const canOfferOptionalSafariShare =
    strategy === 'safari_stream' &&
    supportsWebShare &&
    (job?.file_size_bytes === undefined ||
      job?.file_size_bytes === null ||
      job.file_size_bytes <= IOS_SHARE_MAX_BYTES);

  const prepareShareFile = useCallback(async (targetJob: JobResponse) => {
    abortRef.current?.abort();

    // Never buffer files larger than the safe in-memory ceiling (25 MB) into JS RAM
    if (
      typeof targetJob.file_size_bytes === 'number' &&
      targetJob.file_size_bytes > IOS_SHARE_MAX_BYTES
    ) {
      setPrep({ kind: 'fallback_needed', reason: 'too_large' });
      return;
    }

    if (
      typeof navigator === 'undefined' ||
      typeof navigator.share !== 'function' ||
      typeof File === 'undefined'
    ) {
      setPrep({ kind: 'fallback_needed', reason: 'unsupported' });
      return;
    }

    const controller = new AbortController();
    abortRef.current = controller;
    setPrep({ kind: 'loading' });
    setShareFeedback(null);

    try {
      const resp = await fetch(getJobDownloadUrl(targetJob.job_id), {
        credentials: 'same-origin',
        signal: controller.signal,
      });

      if (!resp.ok) {
        let errMsg = `Не удалось получить файл с сервера (HTTP ${resp.status}).`;
        try {
          const body = await resp.json();
          errMsg = body?.detail?.message || body?.message || errMsg;
        } catch {
          // Keep HTTP status fallback
        }
        if (!controller.signal.aborted) {
          setPrep({ kind: 'error', message: errMsg });
        }
        return;
      }

      const clHeader = resp.headers.get('content-length');
      if (clHeader && Number(clHeader) > IOS_SHARE_MAX_BYTES) {
        try {
          await resp.body?.cancel();
        } catch {
          // Ignore stream cancel errors
        }
        if (!controller.signal.aborted) {
          setPrep({ kind: 'fallback_needed', reason: 'too_large' });
        }
        return;
      }

      const blob = await resp.blob();
      if (controller.signal.aborted) return;

      if (blob.size > IOS_SHARE_MAX_BYTES) {
        setPrep({ kind: 'fallback_needed', reason: 'too_large' });
        return;
      }

      const safeFilename =
        targetJob.filename ||
        `${targetJob.title}.${targetJob.output_ext || 'mp4'}`;
      const mime = inferMediaMimeType(targetJob.output_ext, blob.type);
      const file = new File([blob], safeFilename, { type: mime });

      if (
        typeof navigator.canShare === 'function' &&
        !navigator.canShare({ files: [file] })
      ) {
        setPrep({ kind: 'fallback_needed', reason: 'unsupported' });
        return;
      }

      setPrep({ kind: 'ready', file });
    } catch (err) {
      if (controller.signal.aborted) return;
      setPrep({
        kind: 'error',
        message:
          err instanceof Error
            ? `Ошибка подготовки файла для «Поделиться»: ${err.message}`
            : 'Не удалось подготовить файл для сохранения.',
      });
    }
  }, []);

  useEffect(() => {
    if (!job) return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [job, onClose]);

  useEffect(() => {
    abortRef.current?.abort();
    abortRef.current = null;
    setShareFeedback(null);
    setShowPreview(false);
    setCopyStatus('idle');
    setLongPressHint(false);

    if (!job) {
      setPrep({ kind: 'idle' });
      return;
    }

    // Auto-prepare Web Share File ONLY in Standalone PWA when safely within the 25 MB ceiling.
    // Never fetch large files (> 25 MB) into JS memory, and never waste bandwidth in Safari
    // where native streaming download is available immediately.
    if (strategy === 'pwa_share_sheet') {
      void prepareShareFile(job);
    } else {
      setPrep({ kind: 'idle' });
    }

    return () => {
      abortRef.current?.abort();
      abortRef.current = null;
    };
  }, [job, strategy, prepareShareFile]);

  if (!job) return null;

  const filename = job.filename || job.title;
  const forceDownloadUrl = getJobDownloadUrl(job.job_id, 'force_download');
  const inlinePreviewUrl = getJobDownloadUrl(job.job_id, 'inline');
  const clipboardTarget = buildSafeSafariClipboardTarget({
    origin: window.location.origin,
    forceDownloadUrl,
    authRequired,
  });

  const showPwaSafariHandoff =
    strategy === 'pwa_safari_handoff' ||
    (strategy === 'pwa_share_sheet' && prep.kind === 'fallback_needed');

  // Invoked synchronously inside the user's click gesture (no async fetch before navigator.share)
  const handleNativeShare = async () => {
    if (prep.kind !== 'ready') return;
    setShareFeedback(null);
    try {
      await navigator.share({
        files: [prep.file],
        title: filename,
      });
      setShareFeedback(
        'Меню «Поделиться» закрыто. Если вы выбрали «Сохранить в Файлы» или «Сохранить видео/изображение», проверьте приложение «Файлы» или «Фото».'
      );
    } catch (err) {
      if (err instanceof DOMException && err.name === 'AbortError') {
        return;
      }
      setShareFeedback(
        'Системное меню «Поделиться» отклонило этот файл. Используйте сохранение через Safari или удержание ссылки ниже.'
      );
    }
  };

  const handleCopySafariLink = async () => {
    const ok = await copyTextSafely(clipboardTarget.url);
    setCopyStatus(ok ? 'copied' : 'failed');
    if (ok) {
      window.setTimeout(() => setCopyStatus('idle'), 6000);
    }
  };

  // In Standalone iOS PWA, a normal single tap on an in-scope download link silently fails
  // (no Download Manager in WebClip) or risks trapping fullscreen playback.
  // Long-press (Haptic Touch) on iOS reads `href` natively without firing `onClick`,
  // while blocking single tap turns accidental taps into clear guidance instead of silent failure.
  const handleStandaloneLongPressTap = (
    e: React.MouseEvent<HTMLAnchorElement>
  ) => {
    if (isStandalone) {
      e.preventDefault();
      setLongPressHint(true);
    }
  };

  return (
    <div
      className="sheet-backdrop"
      role="dialog"
      aria-modal="true"
      aria-labelledby="ios-save-sheet-title"
      onClick={onClose}
    >
      <div
        className="sheet-panel ios-save-sheet"
        onClick={(e) => e.stopPropagation()}
      >
        <div className="card-section-header" style={{ marginBottom: 0 }}>
          <div style={{ minWidth: 0 }}>
            <h2 id="ios-save-sheet-title" className="card-title">
              Сохранение файла на iPhone
            </h2>
            <div className="job-submeta" style={{ marginTop: '4px' }}>
              <span className="ios-save-filename">{filename}</span>
              {job.file_size_bytes ? (
                <>
                  <span>·</span>
                  <span>{formatBytes(job.file_size_bytes)}</span>
                </>
              ) : null}
              <span>·</span>
              <span>{isStandalone ? 'Режим PWA' : 'Safari'}</span>
            </div>
          </div>
          <button
            type="button"
            className="btn btn-ghost"
            onClick={onClose}
            aria-label="Закрыть окно сохранения"
          >
            <X size={18} strokeWidth={1.5} />
          </button>
        </div>

        {/* === MODE 1: MOBILE SAFARI (ALL FILE SIZES 5–500+ MB VIA NATIVE STREAMING) === */}
        {strategy === 'safari_stream' && (
          <div className="ios-save-primary-box">
            <a
              href={forceDownloadUrl}
              download={filename}
              className="btn btn-primary"
              style={{ width: '100%' }}
            >
              <Download size={16} strokeWidth={1.5} />
              <span>Скачать в «Файлы» (Safari)</span>
            </a>
            <p className="card-subtitle">
              Потоковая загрузка напрямую через менеджер загрузок Safari (значок{' '}
              <strong>↓</strong> в адресной строке) в{' '}
              <strong>«Файлы → Загрузки»</strong> — без буферизации в память
              браузера.
            </p>

            {canOfferOptionalSafariShare && (
              <div className="ios-safari-share-row">
                {prep.kind === 'idle' && (
                  <button
                    type="button"
                    className="btn btn-secondary"
                    style={{ width: '100%' }}
                    onClick={() => void prepareShareFile(job)}
                  >
                    <Share size={16} strokeWidth={1.5} />
                    <span>Подготовить для «Фото» / «Поделиться»</span>
                  </button>
                )}

                {prep.kind === 'loading' && (
                  <div className="ios-save-status">
                    <Loader2 size={18} strokeWidth={1.5} className="spin-icon" />
                    <span>Подготовка файла для меню «Поделиться»...</span>
                  </div>
                )}

                {prep.kind === 'ready' && (
                  <button
                    type="button"
                    className="btn btn-secondary"
                    style={{ width: '100%' }}
                    onClick={handleNativeShare}
                  >
                    <Share size={16} strokeWidth={1.5} />
                    <span>Открыть «Поделиться» (Фото / Файлы)</span>
                  </button>
                )}
              </div>
            )}
          </div>
        )}

        {/* === MODE 2: STANDALONE PWA — SMALL FILES (<= 25 MB) VIA NATIVE SHARE SHEET === */}
        {strategy === 'pwa_share_sheet' && !showPwaSafariHandoff && (
          <>
            {prep.kind === 'loading' && (
              <div className="ios-save-status">
                <Loader2 size={18} strokeWidth={1.5} className="spin-icon" />
                <span>Подготовка файла для системного меню «Поделиться»...</span>
              </div>
            )}

            {prep.kind === 'ready' && (
              <div className="ios-save-primary-box">
                <button
                  type="button"
                  className="btn btn-primary"
                  style={{ width: '100%' }}
                  onClick={handleNativeShare}
                >
                  <Share size={16} strokeWidth={1.5} />
                  <span>Поделиться / Сохранить в «Файлы»</span>
                </button>
                <p className="card-subtitle">
                  Откроется системное меню iOS прямо поверх NEXUS Media. Выберите{' '}
                  <strong>«Сохранить в Файлы»</strong> или{' '}
                  <strong>«Сохранить видео / изображение»</strong>.
                </p>
              </div>
            )}
          </>
        )}

        {/* === MODE 3: STANDALONE PWA — LARGE FILES (> 25 MB) OR UNSUPPORTED SHARE === */}
        {showPwaSafariHandoff && (
          <div className="ios-handoff-card">
            <div className="ios-handoff-header">
              <Compass size={18} strokeWidth={1.5} aria-hidden="true" />
              <span>Потоковое сохранение через Safari</span>
            </div>
            <p className="card-subtitle">
              В режиме ярлыка «На экран „Домой“» iOS не предоставляет менеджер
              загрузок для потокового сохранения крупных файлов. Выберите один из
              надёжных способов ниже — NEXUS Media останется открытым:
            </p>

            <button
              type="button"
              className="btn btn-primary"
              style={{ width: '100%' }}
              onClick={handleCopySafariLink}
            >
              {copyStatus === 'copied' ? (
                <>
                  <Check size={16} strokeWidth={1.5} />
                  <span>
                    {clipboardTarget.mode === 'direct_file'
                      ? 'Ссылка скопирована — вставьте в Safari'
                      : 'Адрес NEXUS Media скопирован'}
                  </span>
                </>
              ) : (
                <>
                  <Copy size={16} strokeWidth={1.5} />
                  <span>
                    {clipboardTarget.mode === 'direct_file'
                      ? 'Скопировать ссылку для Safari'
                      : 'Скопировать адрес NEXUS Media для Safari'}
                  </span>
                </>
              )}
            </button>

            {copyStatus === 'copied' && (
              <div className="alert-box alert-info" role="status">
                <span>
                  {clipboardTarget.mode === 'direct_file'
                    ? 'Откройте Safari, вставьте ссылку в адресную строку и подтвердите загрузку — файл сохранится потоком в «Файлы → Загрузки».'
                    : 'Скопирован только адрес приложения (без токена доступа). Откройте его в Safari, войдите при необходимости и нажмите «Скачать в Файлы (Safari)».'}
                </span>
              </div>
            )}

            {copyStatus === 'failed' && (
              <div className="alert-box alert-warning" role="status">
                <span>
                  iOS ограничила доступ к буферу обмена. Используйте способ с
                  удержанием ссылки ниже или откройте NEXUS Media напрямую в
                  Safari.
                </span>
              </div>
            )}

            <a
              href={forceDownloadUrl}
              download={filename}
              className="ios-longpress-target"
              onClick={handleStandaloneLongPressTap}
            >
              <Hand size={16} strokeWidth={1.5} aria-hidden="true" />
              <span className="ios-longpress-text">
                <strong>Удерживайте ~1 сек → «Загрузить файл по ссылке»</strong>
                <span>
                  Системное контекстное меню iOS сохранит файл потоком без
                  перехода
                </span>
              </span>
            </a>

            {longPressHint && (
              <div className="alert-box alert-info" role="status">
                <span>
                  Обычное нажатие в режиме ярлыка PWA не запускает менеджер
                  загрузок iOS. Прижмите и удерживайте область выше около 1
                  секунды, затем выберите{' '}
                  <strong>«Загрузить файл по ссылке»</strong> — или вставьте
                  скопированную ссылку в Safari.
                </span>
              </div>
            )}
          </div>
        )}

        {/* Shared Error & Retry State */}
        {prep.kind === 'error' && (
          <div className="alert-box alert-error ios-error-row" role="alert">
            <div style={{ display: 'flex', alignItems: 'flex-start', gap: '10px' }}>
              <AlertTriangle size={18} strokeWidth={1.5} style={{ flexShrink: 0 }} />
              <span>{prep.message}</span>
            </div>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => void prepareShareFile(job)}
            >
              <RotateCcw size={15} strokeWidth={1.5} />
              <span>Повторить</span>
            </button>
          </div>
        )}

        {shareFeedback && (
          <div className="alert-box alert-info" role="status">
            <span>{shareFeedback}</span>
          </div>
        )}

        {/* Secondary Actions: In-App Streaming Preview + Optional Safari Copy */}
        <div className="ios-save-secondary-actions">
          <button
            type="button"
            className="btn btn-secondary"
            onClick={() => setShowPreview((v) => !v)}
          >
            <Eye size={16} strokeWidth={1.5} />
            <span>
              {showPreview ? 'Скрыть предпросмотр' : 'Предпросмотр здесь'}
            </span>
          </button>

          {!showPwaSafariHandoff && (
            <button
              type="button"
              className="btn btn-secondary"
              onClick={handleCopySafariLink}
            >
              {copyStatus === 'copied' ? (
                <>
                  <Check size={16} strokeWidth={1.5} />
                  <span>Скопировано</span>
                </>
              ) : (
                <>
                  <Copy size={16} strokeWidth={1.5} />
                  <span>
                    {clipboardTarget.mode === 'direct_file'
                      ? 'Ссылка для Safari'
                      : 'Адрес для Safari'}
                  </span>
                </>
              )}
            </button>
          )}
        </div>

        {!showPwaSafariHandoff && copyStatus === 'copied' && (
          <div className="alert-box alert-info" role="status">
            <span>
              {clipboardTarget.mode === 'direct_file'
                ? 'Прямая ссылка скопирована. Вставьте её в Safari для потоковой загрузки в «Файлы → Загрузки».'
                : 'Скопирован адрес NEXUS Media (без токена доступа). Откройте его в Safari.'}
            </span>
          </div>
        )}

        {/* In-App Range-Streamed Preview (stays inside modal with Close button — never traps PWA fullscreen!) */}
        {showPreview && (
          <div className="ios-inline-preview">
            {job.export_category === 'image' ? (
              <img
                src={inlinePreviewUrl}
                alt={filename}
                className="ios-inline-preview-img"
              />
            ) : job.export_category === 'audio_export' ? (
              <audio
                controls
                preload="metadata"
                src={inlinePreviewUrl}
                style={{ width: '100%' }}
              />
            ) : (
              <video
                controls
                playsInline
                preload="metadata"
                src={inlinePreviewUrl}
                className="ios-inline-preview-video"
              />
            )}
            <p className="card-subtitle" style={{ marginTop: '8px' }}>
              {job.export_category === 'image'
                ? 'Удерживайте изображение, чтобы выбрать «Сохранить в Фото».'
                : 'Потоковый предпросмотр (HTTP Range) внутри NEXUS Media — кнопка «Закрыть» всегда доступна.'}
            </p>
          </div>
        )}

        {/* Guarded Long-Press Fallback for PWA Small-File Mode */}
        {isStandalone && !showPwaSafariHandoff && (
          <div className="ios-save-fallback-box">
            <a
              href={forceDownloadUrl}
              download={filename}
              className="ios-longpress-target ios-longpress-compact"
              onClick={handleStandaloneLongPressTap}
            >
              <Hand size={15} strokeWidth={1.5} aria-hidden="true" />
              <span>
                Альтернатива: удерживайте ~1 сек → «Загрузить файл по ссылке»
              </span>
            </a>
            {longPressHint && (
              <p className="card-subtitle" style={{ marginTop: '8px' }}>
                В режиме PWA нужно именно удерживать (~1 сек), а не нажимать
                коротко — тогда iOS покажет «Загрузить файл по ссылке».
              </p>
            )}
          </div>
        )}

        <div style={{ display: 'flex', justifyContent: 'flex-end' }}>
          <button type="button" className="btn btn-secondary" onClick={onClose}>
            Закрыть
          </button>
        </div>
      </div>
    </div>
  );
}
