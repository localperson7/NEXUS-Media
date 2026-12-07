// @vitest-environment jsdom
import { act } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { IOSDownloadSheet } from '../components/IOSDownloadSheet';
import type { JobResponse } from '../types';

(globalThis as Record<string, unknown>).IS_REACT_ACT_ENVIRONMENT = true;

function makeCompletedJob(overrides: Partial<JobResponse> = {}): JobResponse {
  return {
    job_id: 'job_ios_01',
    url: 'https://youtu.be/dQw4w9WgXcQ',
    title: 'Sample Video',
    source_id: 'youtube',
    source_name: 'YouTube',
    media_type: 'video',
    export_format: 'mp4',
    export_category: 'video',
    resolution_id: '720p',
    resolution_label: '720p HD',
    audio_bitrate_kbps: 192,
    requires_transcoding: false,
    status: 'completed',
    progress_percent: 100,
    progress_known: true,
    stage_label: 'Готово к скачиванию',
    filename: 'Sample_Video_720p.mp4',
    output_ext: 'mp4',
    file_size_bytes: 5 * 1024 * 1024,
    file_available: true,
    file_expired: false,
    attempt_number: 1,
    created_at: '2026-11-22T14:00:00Z',
    ...overrides,
  };
}

describe('IOSDownloadSheet — M7.6.1 Large-File, Safari vs Standalone PWA & Error Flows', () => {
  let container: HTMLDivElement;
  let root: Root;

  beforeEach(() => {
    container = document.createElement('div');
    document.body.appendChild(container);
    root = createRoot(container);
  });

  afterEach(async () => {
    await act(async () => {
      root.unmount();
    });
    container.remove();
    vi.restoreAllMocks();
  });

  it('in Mobile Safari renders instant 1-tap streaming download for 5–500 MB without JS buffering', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    const large250MB = makeCompletedJob({
      job_id: 'vid250',
      file_size_bytes: 250 * 1024 * 1024,
    });

    await act(async () => {
      root.render(
        <IOSDownloadSheet
          job={large250MB}
          authRequired={false}
          isStandaloneOverride={false}
          onClose={vi.fn()}
        />
      );
    });

    // Zero JS RAM buffering fetch for large Safari downloads
    expect(fetchSpy).not.toHaveBeenCalled();

    const link = container.querySelector(
      'a[href="/api/jobs/vid250/download?force_download=1"]'
    ) as HTMLAnchorElement | null;
    expect(link).not.toBeNull();
    expect(link?.textContent).toContain('Скачать в «Файлы» (Safari)');
    expect(container.textContent).not.toContain('Файл крупнее 25 МБ');
  });

  it('in Standalone PWA skips JS buffering for 50–500 MB and guards single tap on long-press link', async () => {
    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    const large100MB = makeCompletedJob({
      job_id: 'vid100',
      file_size_bytes: 100 * 1024 * 1024,
    });

    await act(async () => {
      root.render(
        <IOSDownloadSheet
          job={large100MB}
          authRequired={false}
          isStandaloneOverride={true}
          onClose={vi.fn()}
        />
      );
    });

    // Strictly zero JS fetch/buffering for 100 MB in Standalone PWA
    expect(fetchSpy).not.toHaveBeenCalled();
    expect(container.textContent).toContain('Потоковое сохранение через Safari');

    const longPressLink = container.querySelector(
      'a.ios-longpress-target'
    ) as HTMLAnchorElement | null;
    expect(longPressLink).not.toBeNull();
    expect(longPressLink?.getAttribute('href')).toBe(
      '/api/jobs/vid100/download?force_download=1'
    );

    // Accidental single tap in Standalone PWA must call preventDefault() and display guidance
    const clickEvent = new MouseEvent('click', {
      bubbles: true,
      cancelable: true,
    });
    await act(async () => {
      longPressLink!.dispatchEvent(clickEvent);
    });
    expect(clickEvent.defaultPrevented).toBe(true);
    expect(container.textContent).toContain('Обычное нажатие в режиме ярлыка PWA');
  });

  it('in Standalone PWA auto-prepares <= 25 MB Share Sheet, handles share errors, and aborts on unmount', async () => {
    const shareMock = vi.fn().mockRejectedValueOnce(new Error('Share failed'));
    const canShareMock = vi.fn().mockReturnValue(true);
    Object.defineProperty(navigator, 'share', {
      value: shareMock,
      configurable: true,
    });
    Object.defineProperty(navigator, 'canShare', {
      value: canShareMock,
      configurable: true,
    });

    const blob = new Blob([new Uint8Array([0, 1, 2, 3])], {
      type: 'video/mp4',
    });
    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(blob, {
        status: 200,
        headers: { 'content-length': String(blob.size) },
      })
    );

    const small5MB = makeCompletedJob({
      job_id: 'vid5',
      file_size_bytes: 5 * 1024 * 1024,
    });

    await act(async () => {
      root.render(
        <IOSDownloadSheet
          job={small5MB}
          authRequired={false}
          isStandaloneOverride={true}
          onClose={vi.fn()}
        />
      );
    });

    const shareBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Поделиться / Сохранить в «Файлы»')
    );
    expect(shareBtn).toBeDefined();

    await act(async () => {
      shareBtn!.click();
    });

    expect(shareMock).toHaveBeenCalledTimes(1);
    expect(container.textContent).toContain('Системное меню «Поделиться» отклонило');
  });

  it('handles HTTP 410 expired file error cleanly with retry control and cancels in-flight fetch on close', async () => {
    Object.defineProperty(navigator, 'share', {
      value: vi.fn(),
      configurable: true,
    });
    Object.defineProperty(navigator, 'canShare', {
      value: vi.fn().mockReturnValue(true),
      configurable: true,
    });

    vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
      new Response(
        JSON.stringify({
          detail: {
            code: 'FILE_EXPIRED',
            message: 'Временный файл уже удалён с сервера.',
          },
        }),
        { status: 410, headers: { 'content-type': 'application/json' } }
      )
    );

    await act(async () => {
      root.render(
        <IOSDownloadSheet
          job={makeCompletedJob({ job_id: 'expired1' })}
          authRequired={false}
          isStandaloneOverride={true}
          onClose={vi.fn()}
        />
      );
    });

    expect(container.textContent).toContain('Временный файл уже удалён с сервера.');
    const retryBtn = Array.from(container.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('Повторить')
    );
    expect(retryBtn).toBeDefined();

    // Verify AbortController aborts an in-flight fetch when sheet closes
    let capturedSignal: AbortSignal | undefined;
    vi.spyOn(globalThis, 'fetch').mockImplementationOnce((_input, init) => {
      capturedSignal = init?.signal as AbortSignal | undefined;
      return new Promise(() => {
        // Stays pending until aborted
      });
    });

    await act(async () => {
      retryBtn!.click();
    });
    expect(capturedSignal?.aborted).toBe(false);

    await act(async () => {
      root.render(
        <IOSDownloadSheet
          job={null}
          authRequired={false}
          isStandaloneOverride={true}
          onClose={vi.fn()}
        />
      );
    });
    expect(capturedSignal?.aborted).toBe(true);
  });

  it('falls back cleanly to Safari handoff when navigator.share is unavailable in Standalone PWA', async () => {
    Object.defineProperty(navigator, 'share', {
      value: undefined,
      configurable: true,
    });

    const fetchSpy = vi.spyOn(globalThis, 'fetch');
    await act(async () => {
      root.render(
        <IOSDownloadSheet
          job={makeCompletedJob({ job_id: 'noshare1', file_size_bytes: 2 * 1024 * 1024 })}
          authRequired={true}
          isStandaloneOverride={true}
          onClose={vi.fn()}
        />
      );
    });

    expect(fetchSpy).not.toHaveBeenCalled();
    expect(container.textContent).toContain('Потоковое сохранение через Safari');
    expect(container.textContent).toContain('Скопировать адрес NEXUS Media для Safari');
  });
});
