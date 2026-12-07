import { describe, expect, it } from 'vitest';
import {
  buildApiUrl,
  formatBytes,
  formatDuration,
  formatEta,
  formatSpeed,
  getApiBaseUrl,
  getJobDownloadUrl,
  mergeJobUpdate,
  setApiBaseUrlOverride,
} from '../api';
import {
  IOS_SHARE_MAX_BYTES,
  buildSafeSafariClipboardTarget,
  canUseIOSFileShare,
  inferMediaMimeType,
  isIOSDevice,
  selectIOSDownloadStrategy,
} from '../utils/platform';
import type { JobResponse } from '../types';

function makeJob(overrides: Partial<JobResponse>): JobResponse {
  return {
    job_id: 'j1',
    url: 'https://example.com/v.mp4',
    title: 'Sample',
    source_id: 'direct',
    source_name: 'Прямой видеофайл',
    media_type: 'video',
    export_format: 'mp4',
    export_category: 'video',
    audio_bitrate_kbps: 192,
    requires_transcoding: false,
    status: 'downloading',
    progress_percent: 25,
    progress_known: true,
    stage_label: 'Загрузка...',
    file_available: false,
    file_expired: false,
    attempt_number: 1,
    created_at: '2026-11-21T18:00:00Z',
    ...overrides,
  };
}

describe('NEXUS Media Frontend Utilities & M6 State Contracts', () => {
  it('formats byte sizes accurately in Russian with tabular decimals', () => {
    expect(formatBytes(null)).toBe('—');
    expect(formatBytes(0)).toBe('—');
    expect(formatBytes(512)).toBe('512 Б');
    expect(formatBytes(2048)).toBe('2.0 КБ');
    expect(formatBytes(5 * 1024 * 1024)).toBe('5.0 МБ');
  });

  it('formats live download speed and ETA honestly', () => {
    expect(formatSpeed(null)).toBeNull();
    expect(formatSpeed(0)).toBeNull();
    expect(formatSpeed(512 * 1024)).toBe('512.0 КБ/с');
    expect(formatSpeed(3.5 * 1024 * 1024)).toBe('3.5 МБ/с');

    expect(formatEta(null)).toBeNull();
    expect(formatEta(0)).toBe('< 1 с');
    expect(formatEta(18)).toBe('~18 с');
    expect(formatEta(125)).toBe('~2 мин 5 с');
  });

  it('formats timecode durations accurately', () => {
    expect(formatDuration(undefined)).toBe('—');
    expect(formatDuration(19)).toBe('0:19');
    expect(formatDuration(635)).toBe('10:35');
    expect(formatDuration(3665)).toBe('1:01:05');
  });

  it('constructs safe download URLs for attachment, inline, and force_download modes', () => {
    expect(getJobDownloadUrl('abc123def456')).toBe(
      '/api/jobs/abc123def456/download'
    );
    expect(getJobDownloadUrl('abc123def456', 'attachment')).toBe(
      '/api/jobs/abc123def456/download'
    );
    expect(getJobDownloadUrl('abc123def456', 'inline')).toBe(
      '/api/jobs/abc123def456/download?disposition=inline'
    );
    expect(getJobDownloadUrl('abc123def456', 'force_download')).toBe(
      '/api/jobs/abc123def456/download?force_download=1'
    );
  });

  it('selects optimal iOS download strategy across 5–500 MB for Safari vs Standalone PWA', () => {
    const MB = 1024 * 1024;
    // Mobile Safari always uses native streaming Download Manager for all sizes
    for (const mb of [5, 25, 50, 100, 250, 500]) {
      expect(
        selectIOSDownloadStrategy({
          fileSizeBytes: mb * MB,
          isStandalone: false,
          supportsWebShare: true,
        })
      ).toBe('safari_stream');
    }

    // Standalone PWA uses native Share Sheet for <= 25 MB, honest Safari handoff for > 25 MB
    expect(
      selectIOSDownloadStrategy({
        fileSizeBytes: 5 * MB,
        isStandalone: true,
        supportsWebShare: true,
      })
    ).toBe('pwa_share_sheet');
    expect(
      selectIOSDownloadStrategy({
        fileSizeBytes: 25 * MB,
        isStandalone: true,
        supportsWebShare: true,
      })
    ).toBe('pwa_share_sheet');
    for (const mb of [31, 50, 100, 250, 500]) {
      expect(
        selectIOSDownloadStrategy({
          fileSizeBytes: mb * MB,
          isStandalone: true,
          supportsWebShare: true,
        })
      ).toBe('pwa_safari_handoff');
    }

    // Standalone PWA without Web Share API falls back cleanly to Safari handoff
    expect(
      selectIOSDownloadStrategy({
        fileSizeBytes: 5 * MB,
        isStandalone: true,
        supportsWebShare: false,
      })
    ).toBe('pwa_safari_handoff');
  });

  it('never embeds access tokens in copied Safari links when auth is enabled', () => {
    const openTarget = buildSafeSafariClipboardTarget({
      origin: 'https://nexus.tail.ts.net',
      forceDownloadUrl: '/api/jobs/abc123/download?force_download=1',
      authRequired: false,
    });
    expect(openTarget).toEqual({
      url: 'https://nexus.tail.ts.net/api/jobs/abc123/download?force_download=1',
      mode: 'direct_file',
    });

    const authTarget = buildSafeSafariClipboardTarget({
      origin: 'https://nexus.tail.ts.net/',
      forceDownloadUrl: '/api/jobs/abc123/download?force_download=1',
      authRequired: true,
    });
    expect(authTarget).toEqual({
      url: 'https://nexus.tail.ts.net/',
      mode: 'app_home',
    });
    expect(authTarget.url).not.toContain('token');
  });

  it('detects iOS / iPadOS devices accurately without false positives on desktop or Android', () => {
    expect(
      isIOSDevice(
        'Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15',
        'iPhone',
        5
      )
    ).toBe(true);
    expect(
      isIOSDevice(
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15',
        'MacIntel',
        5
      )
    ).toBe(true);
    expect(
      isIOSDevice(
        'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 Chrome/128.0',
        'Linux armv8l',
        5
      )
    ).toBe(false);
    expect(
      isIOSDevice(
        'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/130.0',
        'Linux x86_64',
        0
      )
    ).toBe(false);
    expect(
      isIOSDevice(
        'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36',
        'MacIntel',
        0
      )
    ).toBe(false);
  });

  it('enforces the 25 MB iOS in-memory share ceiling and maps media MIME types cleanly', () => {
    expect(IOS_SHARE_MAX_BYTES).toBe(25 * 1024 * 1024);
    expect(canUseIOSFileShare(IOS_SHARE_MAX_BYTES + 1)).toBe(false);
    expect(canUseIOSFileShare(111 * 1024 * 1024)).toBe(false);

    expect(inferMediaMimeType('mp4')).toBe('video/mp4');
    expect(inferMediaMimeType('mp3')).toBe('audio/mpeg');
    expect(inferMediaMimeType('jpg')).toBe('image/jpeg');
    expect(inferMediaMimeType('png')).toBe('image/png');
    expect(inferMediaMimeType('webp')).toBe('image/webp');
    expect(inferMediaMimeType('bin', null)).toBe('application/octet-stream');
  });

  it('merges SSE job updates without creating duplicate entries and preserves recency sort', () => {
    const older = makeJob({ job_id: 'old', created_at: '2026-11-21T18:00:00Z', progress_percent: 10 });
    const newer = makeJob({ job_id: 'new', created_at: '2026-11-21T18:05:00Z', progress_percent: 5 });
    let list = mergeJobUpdate([older], newer);
    expect(list.map((j) => j.job_id)).toEqual(['new', 'old']);

    // Update existing job via SSE -> no duplicate row
    list = mergeJobUpdate(list, { ...older, status: 'completed', progress_percent: 100, file_available: true });
    expect(list).toHaveLength(2);
    expect(list.find((j) => j.job_id === 'old')?.file_available).toBe(true);
  });

  it('builds API and download URLs cleanly with optional base URL override', () => {
    const store: Record<string, string> = {};
    const prevLS = (globalThis as { localStorage?: Storage }).localStorage;
    Object.defineProperty(globalThis, 'localStorage', {
      configurable: true,
      value: {
        getItem: (k: string) => store[k] ?? null,
        setItem: (k: string, v: string) => {
          store[k] = v;
        },
        removeItem: (k: string) => {
          delete store[k];
        },
      },
    });
    try {
      setApiBaseUrlOverride('https://nexus-media-api.onrender.com/');
      expect(getApiBaseUrl()).toBe('https://nexus-media-api.onrender.com');
      expect(buildApiUrl('/api/health')).toBe(
        'https://nexus-media-api.onrender.com/api/health'
      );
      expect(getJobDownloadUrl('job123')).toBe(
        'https://nexus-media-api.onrender.com/api/jobs/job123/download'
      );

      setApiBaseUrlOverride('');
      expect(buildApiUrl('/api/health')).toBe('/api/health');
    } finally {
      Object.defineProperty(globalThis, 'localStorage', {
        configurable: true,
        value: prevLS,
      });
    }
  });
});
