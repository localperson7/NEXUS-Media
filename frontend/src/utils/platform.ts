/**
 * Platform helpers for adapting download UX to iOS Safari / Standalone PWA
 * and native Android Capacitor without altering standard desktop behavior.
 */
import { Capacitor, registerPlugin } from '@capacitor/core';

interface NexusDownloaderPlugin {
  downloadFile(options: { url: string; filename?: string }): Promise<{
    downloadId: number;
    filename: string;
    directory: string;
  }>;
}

const NexusDownloader = registerPlugin<NexusDownloaderPlugin>('NexusDownloader');

export function isCapacitorNative(): boolean {
  try {
    return Capacitor.isNativePlatform();
  } catch {
    return false;
  }
}

export function isAndroidCapacitor(): boolean {
  try {
    return Capacitor.isNativePlatform() && Capacitor.getPlatform() === 'android';
  } catch {
    return false;
  }
}

export interface DeviceDownloadResult {
  method: 'android_download_manager' | 'browser_anchor';
  filename: string;
  directory?: string;
}

export async function downloadFileToDevice(
  url: string,
  filename?: string | null
): Promise<DeviceDownloadResult> {
  const safeName = (filename || '').trim() || `nexus-media-${Date.now()}`;
  if (isAndroidCapacitor()) {
    const res = await NexusDownloader.downloadFile({
      url,
      filename: safeName,
    });
    return {
      method: 'android_download_manager',
      filename: res.filename || safeName,
      directory: res.directory || 'Download',
    };
  }

  const link = document.createElement('a');
  link.href = url;
  link.download = safeName;
  link.rel = 'noopener noreferrer';
  document.body.appendChild(link);
  link.click();
  document.body.removeChild(link);
  return {
    method: 'browser_anchor',
    filename: safeName,
  };
}

/** Maximum file size (25 MB) allowed for in-memory File preparation for iOS Web Share API. */
export const IOS_SHARE_MAX_BYTES = 25 * 1024 * 1024;

export function isIOSDevice(
  userAgent?: string,
  platform?: string,
  maxTouchPoints?: number
): boolean {
  const ua =
    userAgent ?? (typeof navigator !== 'undefined' ? navigator.userAgent : '');
  const plat =
    platform ?? (typeof navigator !== 'undefined' ? navigator.platform : '');
  const touchPoints =
    maxTouchPoints ??
    (typeof navigator !== 'undefined' ? navigator.maxTouchPoints || 0 : 0);

  if (/iPad|iPhone|iPod/i.test(ua)) {
    return true;
  }
  // iPadOS 13+ reports MacIntel with multi-touch points
  if (plat === 'MacIntel' && touchPoints > 1) {
    return true;
  }
  return false;
}

export function isStandalonePWA(): boolean {
  if (typeof window === 'undefined') return false;
  const nav = navigator as Navigator & { standalone?: boolean };
  if (nav.standalone === true) return true;
  if (
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(display-mode: standalone)').matches
  ) {
    return true;
  }
  return false;
}

export function canUseIOSFileShare(fileSizeBytes?: number | null): boolean {
  if (
    typeof fileSizeBytes === 'number' &&
    fileSizeBytes > IOS_SHARE_MAX_BYTES
  ) {
    return false;
  }
  if (typeof navigator === 'undefined') return false;
  return typeof navigator.share === 'function';
}

export type IOSDownloadStrategy =
  | 'safari_stream'
  | 'pwa_share_sheet'
  | 'pwa_safari_handoff';

export interface IOSDownloadStrategyInput {
  fileSizeBytes?: number | null;
  isStandalone: boolean;
  supportsWebShare: boolean;
}

/**
 * Selects the most reliable, honest iOS save strategy without buffering large
 * files (> 25 MB) into JavaScript memory or presenting non-functional buttons.
 */
export function selectIOSDownloadStrategy({
  fileSizeBytes,
  isStandalone,
  supportsWebShare,
}: IOSDownloadStrategyInput): IOSDownloadStrategy {
  // Mobile Safari has a native streaming Download Manager for all file sizes (5–500+ MB)
  if (!isStandalone) {
    return 'safari_stream';
  }
  // Standalone iOS PWA lacks Safari's Download Manager:
  // use native Web Share Sheet when safely within the in-memory ceiling (<= 25 MB),
  // otherwise guide cleanly to Safari streaming handoff + guarded long-press.
  const withinMemoryCap =
    fileSizeBytes === undefined ||
    fileSizeBytes === null ||
    fileSizeBytes <= IOS_SHARE_MAX_BYTES;
  if (supportsWebShare && withinMemoryCap) {
    return 'pwa_share_sheet';
  }
  return 'pwa_safari_handoff';
}

export interface SafeSafariClipboardTarget {
  url: string;
  mode: 'direct_file' | 'app_home';
}

/**
 * Builds the URL copied for opening in Safari without ever embedding access tokens.
 */
export function buildSafeSafariClipboardTarget(params: {
  origin: string;
  forceDownloadUrl: string;
  authRequired: boolean;
}): SafeSafariClipboardTarget {
  const cleanOrigin = params.origin.replace(/\/+$/, '');
  if (params.authRequired) {
    return {
      url: `${cleanOrigin}/`,
      mode: 'app_home',
    };
  }
  return {
    url: `${cleanOrigin}${params.forceDownloadUrl}`,
    mode: 'direct_file',
  };
}

export function inferMediaMimeType(
  ext?: string | null,
  fallback?: string | null
): string {
  const clean = (ext || '').toLowerCase().replace(/^\./, '');
  if (clean === 'mp4') return 'video/mp4';
  if (clean === 'mp3') return 'audio/mpeg';
  if (clean === 'jpg' || clean === 'jpeg') return 'image/jpeg';
  if (clean === 'png') return 'image/png';
  if (clean === 'webp') return 'image/webp';
  if (clean === 'gif') return 'image/gif';
  if (fallback && fallback !== 'application/octet-stream') return fallback;
  return 'application/octet-stream';
}
