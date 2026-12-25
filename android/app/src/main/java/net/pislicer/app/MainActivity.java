package net.pislicer.app;

import android.app.Activity;
import android.app.AlertDialog;
import android.content.Intent;
import android.content.SharedPreferences;
import android.database.Cursor;
import android.net.Uri;
import android.os.Bundle;
import android.provider.OpenableColumns;
import android.text.InputType;
import android.text.TextUtils;
import android.view.ViewGroup;
import android.webkit.CookieManager;
import android.webkit.JavascriptInterface;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.UUID;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Pi Slicer for Android.
 *
 * A thin WebView around the Pi Slicer page that runs on your Raspberry Pi. All the
 * slicing UI lives in that page, so this app rarely needs updating. The app adds
 * the three things a browser tab can't do well on a home network:
 *
 *  1. Setup screen: the Pi's address, plus the printer and Spoolman addresses,
 *     which it sends to the Pi's settings so the Pi can talk to them.
 *  2. Share target: share an STL/3MF/OBJ/STEP (or a .txt STL from a chat app) to
 *     "Pi Slicer" and it uploads to the Pi and opens with the file loaded.
 *  3. Save to USB: "Download G-code" opens Android's Save picker, where a plugged-in
 *     USB-C drive shows up, and the file is written straight there.
 *
 * Plain http:// is allowed because home servers rarely have HTTPS.
 */
public class MainActivity extends Activity {
    private static final int REQ_SAVE = 1;     // Android's "Save to" picker
    private static final int REQ_PICK = 2;     // file picker for the page's "Choose a model"

    private WebView web;
    private SharedPreferences prefs;
    private ValueCallback<Uri[]> fileCallback; // waiting for the page's file picker
    private String pendingDownloadUrl;         // G-code waiting for a save location

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        prefs = getSharedPreferences("pislicer", MODE_PRIVATE);

        web = new WebView(this);
        setContentView(web);
        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setAllowFileAccess(false);
        s.setAllowContentAccess(false);
        CookieManager.getInstance().setAcceptCookie(true);   // keeps the page's login

        web.setWebViewClient(pageClient());
        web.setWebChromeClient(new WebChromeClient() {
            // The page's <input type=file> needs this, or "Choose a model" does nothing.
            @Override
            public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback,
                                             FileChooserParams params) {
                if (fileCallback != null) fileCallback.onReceiveValue(null);
                fileCallback = callback;
                Intent i = new Intent(Intent.ACTION_GET_CONTENT);
                i.addCategory(Intent.CATEGORY_OPENABLE);
                i.setType("*/*");
                try {
                    startActivityForResult(Intent.createChooser(i, "Choose a file"), REQ_PICK);
                } catch (Exception e) {
                    fileCallback = null;
                    return false;
                }
                return true;
            }
        });

        // "Download G-code": ask where to save instead of dropping it in Downloads.
        web.setDownloadListener((url, userAgent, disposition, mime, length) -> {
            pendingDownloadUrl = url;
            Intent i = new Intent(Intent.ACTION_CREATE_DOCUMENT);
            i.addCategory(Intent.CATEGORY_OPENABLE);
            i.setType("application/octet-stream");
            i.putExtra(Intent.EXTRA_TITLE, fileNameFrom(disposition, url));
            startActivityForResult(i, REQ_SAVE);
        });

        web.addJavascriptInterface(new Bridge(), "PiSlicerNative");

        if (baseUrl().isEmpty()) openSetup();           // first launch
        else if (!handleShare(getIntent())) web.loadUrl(baseUrl());
    }

    /** The app is singleTask, so a second Share arrives here instead of onCreate. */
    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        if (!baseUrl().isEmpty()) handleShare(intent);
    }

    private String baseUrl() { return prefs.getString("url", ""); }

    private WebViewClient pageClient() {
        return new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                Uri u = req.getUrl();
                if (sameHost(u)) return false;
                // Other sites open in the normal browser, not inside this app.
                try { startActivity(new Intent(Intent.ACTION_VIEW, u)); } catch (Exception ignored) { }
                return true;
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
                if (req.isForMainFrame()) showOffline(String.valueOf(err.getDescription()));
            }
        };
    }

    private boolean sameHost(Uri u) {
        Uri home = Uri.parse(baseUrl());
        return u.getHost() != null && u.getHost().equals(home.getHost());
    }

    // ------------------------------------------------------------------
    // Setup screen
    // ------------------------------------------------------------------

    private void openSetup() {
        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        int pad = (int) (20 * getResources().getDisplayMetrics().density);
        box.setPadding(pad, pad / 2, pad, 0);

        final EditText pi = field(box, "Pi Slicer address",
                "e.g. 192.168.1.40:8090, or your Tailscale name", prefs.getString("url", ""));
        final EditText printer = field(box, "Printer address (optional)",
                "e.g. 192.168.1.20 (Moonraker, port 7125)", prefs.getString("printer", ""));
        final EditText spoolman = field(box, "Spoolman address (optional)",
                "e.g. 192.168.1.10 or localhost (port 7912)", prefs.getString("spoolman", ""));

        new AlertDialog.Builder(this)
                .setTitle("Pi Slicer setup")
                .setView(box)
                .setPositiveButton("Go", (d, w) -> saveSetup(pi.getText().toString(),
                        printer.getText().toString(), spoolman.getText().toString()))
                .setNegativeButton("Cancel", (d, w) -> { if (baseUrl().isEmpty()) finish(); })
                .setCancelable(!baseUrl().isEmpty())
                .show();
    }

    private EditText field(LinearLayout box, String label, String hint, String value) {
        TextView t = new TextView(this);
        t.setText(label);
        t.setPadding(0, 24, 0, 4);
        box.addView(t);
        EditText e = new EditText(this);
        e.setInputType(InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_URI);
        e.setSingleLine(true);
        e.setHint(hint);
        e.setText(value);
        box.addView(e, new LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT,
                ViewGroup.LayoutParams.WRAP_CONTENT));
        return e;
    }

    /**
     * Normalises an address someone typed: adds http:// and a default port.
     * "192.168.1.20" with port 7125 becomes "http://192.168.1.20:7125".
     */
    static String normalise(String typed, int defaultPort, boolean trailingSlash) {
        String u = typed.trim();
        if (u.isEmpty()) return "";
        if (!u.contains("://")) u = "http://" + u;
        Uri p = Uri.parse(u);
        if (p.getPort() == -1 && defaultPort > 0 && "http".equals(p.getScheme())) {
            u = p.getScheme() + "://" + p.getHost() + ":" + defaultPort
                    + (p.getPath() == null ? "" : p.getPath());
        }
        while (u.endsWith("/")) u = u.substring(0, u.length() - 1);
        return trailingSlash ? u + "/" : u;
    }

    private void saveSetup(String piTyped, String printerTyped, String spoolmanTyped) {
        final String pi = normalise(piTyped, 8090, true);
        if (pi.isEmpty()) { openSetup(); return; }
        final String printer = normalise(printerTyped, 7125, false);
        final String spoolman = normalise(spoolmanTyped, 7912, false);
        toast("Checking " + pi + " …");

        new Thread(() -> {
            // 1. Does the Pi answer?
            int health = request("GET", pi + "api/health", null);
            if (health != 200) {
                runOnUiThread(() -> {
                    toast("No answer from " + pi + ". Check the address, and that the phone is on the same network or Tailscale.");
                    openSetup();
                });
                return;
            }
            prefs.edit().putString("url", pi).putString("printer", printerTyped.trim())
                    .putString("spoolman", spoolmanTyped.trim()).apply();
            // 2. Hand the optional addresses to the Pi, which is what talks to them.
            String note = null;
            if (!printer.isEmpty() || !spoolman.isEmpty()) {
                JSONObject body = new JSONObject();
                try {
                    if (!printer.isEmpty()) body.put("moonraker_url", printer);
                    if (!spoolman.isEmpty()) body.put("spoolman_url", spoolman);
                } catch (Exception ignored) { }
                int code = request("POST", pi + "api/settings", body.toString());
                if (code == 401) note = "Log in on the page, then set the printer and Spoolman on its Settings tab.";
                else if (code != 200) note = "Couldn't save the printer and Spoolman addresses (" + code + ").";
            }
            final String msg = note;
            runOnUiThread(() -> {
                if (msg != null) toast(msg);
                web.setWebViewClient(pageClient());
                web.loadUrl(pi);
            });
        }).start();
    }

    /** Tiny HTTP helper for setup (JSON body or none). Returns the status code, -1 on failure. */
    private int request(String method, String url, String json) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(url).openConnection();
            c.setRequestMethod(method);
            c.setConnectTimeout(5000);
            c.setReadTimeout(10000);
            String cookie = CookieManager.getInstance().getCookie(url);
            if (cookie != null) c.setRequestProperty("Cookie", cookie);
            if (json != null) {
                c.setDoOutput(true);
                c.setRequestProperty("Content-Type", "application/json");
                try (OutputStream o = c.getOutputStream()) { o.write(json.getBytes(StandardCharsets.UTF_8)); }
            }
            return c.getResponseCode();
        } catch (Exception e) {
            return -1;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private void showOffline(String why) {
        String html = "<html><body style='font-family:sans-serif;padding:24px;background:#111;color:#eee'>"
                + "<h2>Can't reach Pi Slicer</h2><p>" + TextUtils.htmlEncode(baseUrl()) + "</p>"
                + "<p style='color:#9a9aa0'>" + TextUtils.htmlEncode(why) + "</p>"
                + "<p style='color:#9a9aa0'>Is the Pi on? Away from home, is Tailscale connected on this phone?</p>"
                + "<p><a style='color:#ff8c28;font-size:20px' href='pislicer://retry'>Retry</a> &nbsp; "
                + "<a style='color:#ff8c28;font-size:20px' href='pislicer://setup'>Change addresses</a></p></body></html>";
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
                String u = req.getUrl().toString();
                if (u.equals("pislicer://setup")) openSetup();
                if (u.equals("pislicer://retry")) { web.setWebViewClient(pageClient()); web.loadUrl(baseUrl()); }
                return true;
            }
        });
        web.loadDataWithBaseURL("pislicer://offline", html, "text/html", "utf-8", null);
    }

    // ------------------------------------------------------------------
    // Share target: upload the shared file to the Pi, then open it there
    // ------------------------------------------------------------------

    private boolean handleShare(Intent intent) {
        if (intent == null) return false;
        Uri file = null;
        if (Intent.ACTION_SEND.equals(intent.getAction())) file = intent.getParcelableExtra(Intent.EXTRA_STREAM);
        else if (Intent.ACTION_VIEW.equals(intent.getAction())) file = intent.getData();
        if (file == null) return false;
        final Uri src = file;
        final String name = displayName(src);
        toast("Sending " + name + " to the Pi …");
        new Thread(() -> {
            String uploadId = null, error = null;
            try {
                uploadId = upload(src, name);
            } catch (Exception e) {
                error = e.getMessage();
            }
            final String id = uploadId, err = error;
            runOnUiThread(() -> {
                if (id != null) web.loadUrl(baseUrl() + "?upload=" + Uri.encode(id));
                else { toast("Upload failed: " + err); web.loadUrl(baseUrl()); }
            });
        }).start();
        intent.setAction(null);   // don't upload the same file again on rotation
        return true;
    }

    private String displayName(Uri uri) {
        try (Cursor c = getContentResolver().query(uri, new String[]{OpenableColumns.DISPLAY_NAME}, null, null, null)) {
            if (c != null && c.moveToFirst()) {
                String n = c.getString(0);
                if (n != null && !n.isEmpty()) return n;
            }
        } catch (Exception ignored) { }
        String last = uri.getLastPathSegment();
        return last == null ? "model.stl" : last;
    }

    /** Multipart POST to /api/upload. Returns the upload id the page opens with. */
    private String upload(Uri src, String name) throws Exception {
        String boundary = "----pislicer" + UUID.randomUUID();
        String url = baseUrl() + "api/upload";
        HttpURLConnection c = (HttpURLConnection) new URL(url).openConnection();
        c.setRequestMethod("POST");
        c.setDoOutput(true);
        c.setConnectTimeout(8000);
        c.setReadTimeout(120000);
        c.setChunkedStreamingMode(64 * 1024);
        c.setRequestProperty("Content-Type", "multipart/form-data; boundary=" + boundary);
        String cookie = CookieManager.getInstance().getCookie(url);
        if (cookie != null) c.setRequestProperty("Cookie", cookie);
        String safe = name.replace("\"", "_").replace("\r", "").replace("\n", "");
        try (OutputStream out = c.getOutputStream(); InputStream in = getContentResolver().openInputStream(src)) {
            if (in == null) throw new Exception("couldn't open the file");
            out.write(("--" + boundary + "\r\nContent-Disposition: form-data; name=\"file\"; filename=\""
                    + safe + "\"\r\nContent-Type: application/octet-stream\r\n\r\n").getBytes(StandardCharsets.UTF_8));
            byte[] buf = new byte[64 * 1024];
            int n;
            while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
            out.write(("\r\n--" + boundary + "--\r\n").getBytes(StandardCharsets.UTF_8));
        }
        int code = c.getResponseCode();
        String body = readAll(code < 400 ? c.getInputStream() : c.getErrorStream());
        c.disconnect();
        if (code == 401) throw new Exception("log in on the page first, then share again");
        if (code != 200) {
            String detail = body;
            try { detail = new JSONObject(body).optString("detail", body); } catch (Exception ignored) { }
            throw new Exception(detail);
        }
        return new JSONObject(body).getString("upload_id");
    }

    private static String readAll(InputStream in) throws Exception {
        if (in == null) return "";
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        byte[] buf = new byte[8192];
        int n;
        while ((n = in.read(buf)) > 0) b.write(buf, 0, n);
        in.close();
        return b.toString("UTF-8");
    }

    // ------------------------------------------------------------------
    // Save to USB (or anywhere Android's picker offers)
    // ------------------------------------------------------------------

    /** File name from Content-Disposition, falling back to the URL; always ends in .gcode. */
    static String fileNameFrom(String disposition, String url) {
        String name = null;
        if (disposition != null) {
            Matcher m = Pattern.compile("filename\\*?=(?:UTF-8'')?\"?([^\";]+)\"?").matcher(disposition);
            if (m.find()) name = Uri.decode(m.group(1));
        }
        if (name == null || name.isEmpty()) name = "pislicer.gcode";
        if (!name.toLowerCase().endsWith(".gcode")) name += ".gcode";
        return name;
    }

    private void saveDownload(final String url, final Uri target) {
        toast("Saving …");
        new Thread(() -> {
            String result;
            HttpURLConnection c = null;
            try {
                c = (HttpURLConnection) new URL(url).openConnection();
                c.setConnectTimeout(8000);
                c.setReadTimeout(120000);
                String cookie = CookieManager.getInstance().getCookie(url);
                if (cookie != null) c.setRequestProperty("Cookie", cookie);
                if (c.getResponseCode() != 200) throw new Exception("the Pi answered " + c.getResponseCode());
                try (InputStream in = c.getInputStream(); OutputStream out = getContentResolver().openOutputStream(target)) {
                    if (out == null) throw new Exception("couldn't write there");
                    byte[] buf = new byte[64 * 1024];
                    int n;
                    while ((n = in.read(buf)) > 0) out.write(buf, 0, n);
                }
                result = "Saved";
            } catch (Exception e) {
                result = "Save failed: " + e.getMessage();
            } finally {
                if (c != null) c.disconnect();
            }
            final String msg = result;
            runOnUiThread(() -> toast(msg));
        }).start();
    }

    @Override
    protected void onActivityResult(int request, int result, Intent data) {
        super.onActivityResult(request, result, data);
        if (request == REQ_PICK) {
            if (fileCallback != null) {
                fileCallback.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(result, data));
                fileCallback = null;
            }
        } else if (request == REQ_SAVE) {
            if (result == RESULT_OK && data != null && data.getData() != null && pendingDownloadUrl != null) {
                saveDownload(pendingDownloadUrl, data.getData());
            }
            pendingDownloadUrl = null;
        }
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) web.goBack(); else super.onBackPressed();
    }

    private void toast(String msg) { Toast.makeText(this, msg, Toast.LENGTH_LONG).show(); }

    // ------------------------------------------------------------------
    // Page bridge: lets the page show an "App setup" button
    // ------------------------------------------------------------------

    private final class Bridge {
        @JavascriptInterface
        public String version() { return BuildConfig.VERSION_NAME; }

        @JavascriptInterface
        public void openSetup() { runOnUiThread(MainActivity.this::openSetup); }
    }
}
