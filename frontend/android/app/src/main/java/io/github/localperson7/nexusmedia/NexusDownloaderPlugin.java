package io.github.localperson7.nexusmedia;

import android.app.DownloadManager;
import android.content.Context;
import android.net.Uri;
import android.os.Environment;
import com.getcapacitor.JSObject;
import com.getcapacitor.Plugin;
import com.getcapacitor.PluginCall;
import com.getcapacitor.PluginMethod;
import com.getcapacitor.annotation.CapacitorPlugin;

@CapacitorPlugin(name = "NexusDownloader")
public class NexusDownloaderPlugin extends Plugin {

    @PluginMethod
    public void downloadFile(PluginCall call) {
        String rawUrl = call.getString("url");
        String rawFilename = call.getString("filename");

        if (rawUrl == null || rawUrl.trim().isEmpty()) {
            call.reject("Download URL is required", "INVALID_URL");
            return;
        }

        Uri uri;
        try {
            uri = Uri.parse(rawUrl.trim());
        } catch (Exception e) {
            call.reject("Malformed download URL", "INVALID_URL");
            return;
        }

        String scheme = uri.getScheme() != null ? uri.getScheme().toLowerCase() : "";
        if (!"https".equals(scheme) && !"http".equals(scheme)) {
            call.reject("Unsupported download URL scheme", "UNSUPPORTED_PROTOCOL");
            return;
        }

        String safeFilename = sanitizeFilename(rawFilename);

        try {
            DownloadManager dm = (DownloadManager) getContext().getSystemService(Context.DOWNLOAD_SERVICE);
            if (dm == null) {
                call.reject("Android DownloadManager unavailable", "DOWNLOAD_MANAGER_UNAVAILABLE");
                return;
            }

            DownloadManager.Request request = new DownloadManager.Request(uri);
            request.setTitle(safeFilename);
            request.setDescription("NEXUS Media");
            request.setNotificationVisibility(DownloadManager.Request.VISIBILITY_VISIBLE_NOTIFY_COMPLETED);
            request.setAllowedOverMetered(true);
            request.setAllowedOverRoaming(true);
            request.setDestinationInExternalPublicDir(Environment.DIRECTORY_DOWNLOADS, safeFilename);

            long downloadId = dm.enqueue(request);

            JSObject ret = new JSObject();
            ret.put("downloadId", downloadId);
            ret.put("filename", safeFilename);
            ret.put("directory", "Download");
            call.resolve(ret);
        } catch (Exception e) {
            call.reject("Failed to enqueue download: " + e.getMessage(), "DOWNLOAD_ENQUEUE_FAILED");
        }
    }

    private static String sanitizeFilename(String name) {
        if (name == null || name.trim().isEmpty()) {
            return "nexus-media-" + System.currentTimeMillis() + ".mp4";
        }
        String cleaned = name.trim()
            .replaceAll("[\\\\/:*?\"<>|;\\x00-\\x1F]", "_")
            .replaceAll("^\\.+", "");
        if (cleaned.isEmpty()) {
            return "nexus-media-" + System.currentTimeMillis() + ".mp4";
        }
        if (cleaned.length() > 140) {
            int dotIdx = cleaned.lastIndexOf('.');
            if (dotIdx > 0 && cleaned.length() - dotIdx <= 10) {
                String ext = cleaned.substring(dotIdx);
                cleaned = cleaned.substring(0, 140 - ext.length()) + ext;
            } else {
                cleaned = cleaned.substring(0, 140);
            }
        }
        return cleaned;
    }
}
