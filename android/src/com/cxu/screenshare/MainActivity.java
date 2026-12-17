package com.cxu.screenshare;

import android.Manifest;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.media.projection.MediaProjectionConfig;
import android.media.projection.MediaProjectionManager;
import android.net.Uri;
import android.net.http.SslCertificate;
import android.net.http.SslError;
import android.os.Build;
import android.os.Bundle;
import android.os.SystemClock;
import android.view.View;
import android.view.ViewGroup;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.view.WindowManager;
import android.webkit.JavascriptInterface;
import android.webkit.PermissionRequest;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.SslErrorHandler;
import android.webkit.ValueCallback;
import android.webkit.WebChromeClient;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebResourceResponse;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.window.OnBackInvokedCallback;
import android.window.OnBackInvokedDispatcher;

import org.json.JSONArray;
import org.json.JSONObject;

import java.net.URI;
import java.security.cert.X509Certificate;
import java.util.Collections;
import java.util.HashSet;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * 外殼：一個全螢幕 WebView。
 * 先載入 assets/launcher.html (電腦清單 + 尋找電腦)，找到後開電腦上的遠端畫面頁。
 * 安全重點：只允許 launcher 與「目前釘選的電腦」兩種頁面；敏感的 JS bridge 只給 launcher 用；
 * 區網自簽憑證以位置資訊裡的指紋釘選。
 */
public class MainActivity extends Activity {
    private static final String ASSET_PREFIX = "file:///android_asset/";
    private static final String LAUNCHER = ASSET_PREFIX + "launcher.html";
    // App 內建的遠端畫面頁 (WebRTC 交換走 MQTT)；和 launcher 一樣是 App 自己的檔案，可信任
    private static final String REMOTE = ASSET_PREFIX + "remote.html";
    private static final String UA_SUFFIX = " PocketDeskApp/2.3.0";
    // 分享通知的「開啟控制權限」：由這裡開設定 (深層連結失敗可退回一般無障礙頁)
    static final String ACTION_OPEN_A11Y = "com.cxu.screenshare.OPEN_A11Y";
    private static final int REQ_CAMERA = 1;
    private static final int REQ_PROJECTION = 2;
    private static final int REQ_FILE = 3;
    private static final int REQ_NOTIFY = 4;
    private static final int REQ_AUDIO = 5;

    private WebView web;
    private FrameLayout root;          // WebView 的容器：鍵盤高度以 padding 讓出來
    private long lastRebuild;
    private int rebuilds;
    private PermissionRequest pendingPermission;
    private ValueCallback<Uri[]> pendingFiles;
    private String pendingShareUrl, pendingShareFp;
    private OnBackInvokedCallback backCallback;
    private final ExecutorService probes = Executors.newFixedThreadPool(4);

    // 目前主框架網址 (onPageStarted 記錄)；JS bridge 執行緒會讀，所以用 volatile
    private volatile String currentUrl = "";
    // 目前釘選的電腦 origin 與指紋 (指紋空字串 = 外網通道，走系統 CA)
    private volatile String pinnedOrigin = null;
    private volatile String pinnedFp = "";
    // 最近一次成功解密的位置資訊：允許的 origin 與指紋
    private volatile Set<String> payloadLan = Collections.emptySet();
    private volatile String payloadTunnel = null;
    private volatile String payloadFp = "";
    private volatile String payloadKey = null;
    private volatile String payloadIce = "[]";   // 已驗證的 ICE 伺服器清單 (JSON)

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().getDecorView().setBackgroundColor(Color.BLACK);
        if (Build.VERSION.SDK_INT >= 28) {
            getWindow().getAttributes().layoutInDisplayCutoutMode =
                    WindowManager.LayoutParams.LAYOUT_IN_DISPLAY_CUTOUT_MODE_SHORT_EDGES;
        }
        applyKeepScreenOn();
        root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);
        setContentView(root);
        applyImeInsets();
        createWebView();
        registerBack();
        hideSystemBars();
        // 從最近使用清單重開 / 系統重建時，原本的配對連結已經處理過，不要再跳出確認畫面
        Intent in = getIntent();
        boolean replay = savedInstanceState != null
                || (in != null && (in.getFlags() & Intent.FLAG_ACTIVITY_LAUNCHED_FROM_HISTORY) != 0);
        if (replay || !handlePairIntent(in)) web.loadUrl(LAUNCHER);
        if (!replay && in != null && ACTION_OPEN_A11Y.equals(in.getAction())) SystemGuide.openAccessibility(this);
        consumeIntent();
    }

    /** 處理過的 VIEW intent 換成一般啟動，之後重建不會再讀到 */
    private void consumeIntent() {
        setIntent(new Intent(Intent.ACTION_MAIN).setClass(this, MainActivity.class));
    }

    /** Android 11+ 視窗不再 fit system windows，adjustResize 失效：自己把鍵盤 (IME) 高度讓出來 */
    private void applyImeInsets() {
        if (Build.VERSION.SDK_INT < 30) return;   // 舊版靠 windowSoftInputMode=adjustResize
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            int ime = insets.getInsets(WindowInsets.Type.ime()).bottom;
            if (v.getPaddingBottom() != ime) v.setPadding(0, 0, 0, ime);
            return insets;
        });
    }

    private void createWebView() {
        web = new WebView(this);
        web.setBackgroundColor(Color.BLACK);
        root.addView(web, new FrameLayout.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.MATCH_PARENT));

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(false);
        s.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        s.setCacheMode(WebSettings.LOAD_NO_CACHE);
        s.setAllowFileAccess(false);          // 不影響 file:///android_asset/
        s.setAllowContentAccess(false);
        s.setAllowFileAccessFromFileURLs(false);
        s.setAllowUniversalAccessFromFileURLs(false);
        s.setGeolocationEnabled(false);
        s.setSupportMultipleWindows(false);
        s.setJavaScriptCanOpenWindowsAutomatically(false);
        s.setUserAgentString(s.getUserAgentString() + UA_SUFFIX);

        web.addJavascriptInterface(new Bridge(), "Android");
        web.setWebViewClient(new Client());
        web.setWebChromeClient(new Chrome());
    }

    // ------------------------------------------------------------ 頁面判斷 / 釘選

    /** 目前是不是 launcher 頁 */
    private boolean isLauncher() {
        return isAssetPage(currentUrl, LAUNCHER);
    }

    /** 目前是不是 App 內建的遠端畫面頁 */
    private boolean isRemote() {
        return isAssetPage(currentUrl, REMOTE);
    }

    /** launcher 或 remote.html (App 自己的頁面) */
    private boolean isAppPage() {
        String u = currentUrl;   // 只讀一次，避免兩次判斷之間換頁
        return isAssetPage(u, LAUNCHER) || isAssetPage(u, REMOTE);
    }

    /** url 是 page 本身，或後面只接 ?query / #fragment */
    static boolean isAssetPage(String u, String page) {
        if (u == null || !u.startsWith(page)) return false;
        return u.length() == page.length() || u.charAt(page.length()) == '?' || u.charAt(page.length()) == '#';
    }

    /** 目前是 launcher、remote.html 或已釘選的電腦頁 */
    private boolean isTrustedPage() {
        if (isAppPage()) return true;
        String o = originOf(currentUrl);
        return o != null && o.equals(pinnedOrigin);
    }

    /** https://host[:port]，預設埠省略；非 http(s) 回 null */
    static String originOf(String url) {
        if (url == null) return null;
        try {
            URI u = new URI(url);
            String scheme = u.getScheme() == null ? "" : u.getScheme().toLowerCase(Locale.ROOT);
            if (!scheme.equals("https") && !scheme.equals("http")) return null;
            String host = u.getHost();
            if (host == null) return null;
            int port = u.getPort();
            if ((scheme.equals("https") && port == 443) || (scheme.equals("http") && port == 80)) port = -1;
            return scheme + "://" + host.toLowerCase(Locale.ROOT) + (port != -1 ? ":" + port : "");
        } catch (Exception e) {
            return null;
        }
    }

    /** origin 是否屬於最近一次位置資訊；回傳該 origin 應使用的指紋 ("" = 通道)，不屬於回 null */
    private String fpFor(String origin) {
        if (origin == null) return null;
        if (payloadLan.contains(origin)) return payloadFp;
        if (origin.equals(payloadTunnel)) return "";
        return null;
    }

    private void openLauncher(String reason) {
        runOnUiThread(() -> web.loadUrl(LAUNCHER + "?r=" + Uri.encode(reason)));
    }

    private boolean allowedUrl(String url) {
        if (url == null) return false;
        if (url.startsWith(ASSET_PREFIX)) return true;
        String o = originOf(url);
        return o != null && o.equals(pinnedOrigin);
    }

    /** 不允許在 App 內開的網址：http(s) 交給外部瀏覽器，其他 scheme 一律忽略 */
    private void openExternal(Uri uri) {
        String scheme = uri.getScheme() == null ? "" : uri.getScheme().toLowerCase(Locale.ROOT);
        if (!scheme.equals("https") && !scheme.equals("http")) return;
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, uri).addCategory(Intent.CATEGORY_BROWSABLE));
        } catch (ActivityNotFoundException ignored) {
        }
    }

    /** 取得 SSL 錯誤裡的伺服器憑證 DER */
    private static byte[] certDer(SslError error) {
        try {
            SslCertificate c = error.getCertificate();
            if (c == null) return null;
            if (Build.VERSION.SDK_INT >= 29) {
                X509Certificate x = c.getX509Certificate();
                return x != null ? x.getEncoded() : null;
            }
            Bundle b = SslCertificate.saveState(c);
            return b != null ? b.getByteArray("x509-certificate") : null;
        } catch (Exception e) {
            return null;
        }
    }

    private class Client extends WebViewClient {
        @Override
        public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest req) {
            Uri uri = req.getUrl();
            if (allowedUrl(uri.toString())) return false;
            if (req.isForMainFrame()) openExternal(uri);
            return true;
        }

        @Override
        public void onPageStarted(WebView view, String url, android.graphics.Bitmap favicon) {
            currentUrl = url == null ? "" : url;
            // 保險：繞過 shouldOverrideUrlLoading 的導覽 (例如 POST、轉址) 也擋下
            if (!allowedUrl(currentUrl) && !"about:blank".equals(currentUrl)) {
                view.stopLoading();
                openLauncher("err");
            }
        }

        @Override
        public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
            String origin = originOf(error.getUrl());
            String pin = pinnedFp;
            if (origin != null && origin.equals(pinnedOrigin) && !pin.isEmpty()
                    && Pinning.matches(certDer(error), pin)) {
                handler.proceed();  // 自簽憑證，但指紋和配對資訊一致
                return;
            }
            handler.cancel();
            if (origin != null && origin.equals(pinnedOrigin)) openLauncher("cert");
        }

        @Override
        public void onReceivedError(WebView view, WebResourceRequest req, WebResourceError err) {
            if (req.isForMainFrame() && !req.getUrl().toString().startsWith("file:")) openLauncher("err");
        }

        @Override
        public void onReceivedHttpError(WebView view, WebResourceRequest req, WebResourceResponse resp) {
            if (!req.isForMainFrame() || req.getUrl().toString().startsWith("file:")) return;
            int code = resp.getStatusCode();
            openLauncher(code == 401 ? "key" : code == 403 ? "kicked" : "err");
        }

        @Override
        public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail detail) {
            // WebView 程序當掉：原地換一個新的 WebView 回到清單 (不重建 Activity，不會重讀配對連結)
            if (view == web) root.post(MainActivity.this::rebuildWebView);
            return true;
        }
    }

    private class Chrome extends WebChromeClient {
        @Override
        public void onPermissionRequest(final PermissionRequest request) {
            runOnUiThread(() -> {
                String[] res = request.getResources();
                // 只有 launcher 掃 QR Code 可以用相機；其他權限 / 頁面一律拒絕
                if (!isLauncher() || res.length != 1 || !PermissionRequest.RESOURCE_VIDEO_CAPTURE.equals(res[0])) {
                    request.deny();
                    return;
                }
                if (checkSelfPermission(Manifest.permission.CAMERA) == PackageManager.PERMISSION_GRANTED) {
                    request.grant(res);
                } else {
                    if (pendingPermission != null) pendingPermission.deny();
                    pendingPermission = request;
                    requestPermissions(new String[]{Manifest.permission.CAMERA}, REQ_CAMERA);
                }
            });
        }

        @Override
        @SuppressWarnings("deprecation")
        public boolean onShowFileChooser(WebView view, ValueCallback<Uri[]> callback, FileChooserParams params) {
            // 「傳檔案到電腦」：只給釘選的電腦頁與 remote.html (經 WebRTC 資料通道上傳)
            String o = originOf(currentUrl);
            if (!isRemote() && (o == null || !o.equals(pinnedOrigin))) return false;
            if (pendingFiles != null) pendingFiles.onReceiveValue(null);
            pendingFiles = callback;
            try {
                startActivityForResult(params.createIntent(), REQ_FILE);
            } catch (ActivityNotFoundException e) {
                pendingFiles = null;
                return false;
            }
            return true;
        }
    }

    private void rebuildWebView() {
        long now = SystemClock.elapsedRealtime();
        if (now - lastRebuild > 60_000) rebuilds = 0;
        lastRebuild = now;
        if (++rebuilds > 3) {          // 一分鐘內一直當掉：不要無限重建
            finish();
            return;
        }
        WebView old = web;
        root.removeView(old);
        old.destroy();
        pinnedOrigin = null;
        pinnedFp = "";
        currentUrl = "";
        createWebView();
        web.loadUrl(LAUNCHER + "?r=lost");
    }

    // ------------------------------------------------------------ pocketdesk://pair 連結

    /** pocketdesk://pair?c=<配對碼>&n=<名稱> → launcher?pair=..&name=..；處理了回傳 true */
    private boolean handlePairIntent(Intent intent) {
        if (intent == null || !Intent.ACTION_VIEW.equals(intent.getAction())) return false;
        Uri u = intent.getData();
        if (u == null || !"pocketdesk".equals(u.getScheme()) || !"pair".equals(u.getHost())) return false;
        String c, n;
        try {
            c = u.getQueryParameter("c");
            n = u.getQueryParameter("n");
        } catch (Exception e) {
            return false;
        }
        if (!PairCrypto.isValid(c)) {
            web.loadUrl(LAUNCHER + "?r=badlink");
            return true;
        }
        web.loadUrl(LAUNCHER + "?pair=" + Uri.encode(PairCrypto.normalize(c))
                + "&name=" + Uri.encode(PairCrypto.cleanName(n)));
        return true;
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        if (intent != null && ACTION_OPEN_A11Y.equals(intent.getAction())) SystemGuide.openAccessibility(this);
        else handlePairIntent(intent);
        consumeIntent();
    }

    // ------------------------------------------------------------ 返回鍵

    private void registerBack() {
        if (Build.VERSION.SDK_INT >= 33) {
            backCallback = this::handleBack;
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    OnBackInvokedDispatcher.PRIORITY_DEFAULT, backCallback);
        }
    }

    private void handleBack() {
        if (!isLauncher()) {
            openLauncher("menu");  // 從遠端畫面按返回 → 回選單
            return;
        }
        // launcher 自己處理 (例如從子畫面回清單)；回傳 false 才離開
        web.evaluateJavascript("(function(){try{return !!(window.pdBack&&window.pdBack());}catch(e){return false;}})()",
                result -> {
                    if (!"true".equals(result)) finish();
                });
    }

    @Override
    @SuppressWarnings("deprecation")
    public void onBackPressed() {
        handleBack();  // Android 12 以下；13+ 走 OnBackInvokedCallback
    }

    // ------------------------------------------------------------ 權限 / 結果

    /**
     * 聲音分享開著、手機支援、但還沒有錄音權限：問一次。sharing = 正在開始分享的流程 (結果回來後才開螢幕錄製)。
     * 回傳 true 表示已經跳出詢問。
     */
    private boolean askAudio(boolean sharing) {
        if (!AudioCapture.supported() || !prefs().getBoolean("shareAudio", true)) return false;
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) == PackageManager.PERMISSION_GRANTED) return false;
        SharedPreferences p = prefs();
        if (sharing && p.getBoolean("askedAudio", false)) return false;  // 分享時只主動問一次，之後到設定頁重新打開才再問
        p.edit().putBoolean("askedAudio", true).apply();
        requestPermissions(new String[]{Manifest.permission.RECORD_AUDIO}, REQ_AUDIO);
        return true;
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] results) {
        if (code == REQ_CAMERA && pendingPermission != null) {
            if (results.length > 0 && results[0] == PackageManager.PERMISSION_GRANTED && isLauncher()) {
                pendingPermission.grant(pendingPermission.getResources());
            } else {
                pendingPermission.deny();
            }
            pendingPermission = null;
        } else if (code == REQ_NOTIFY) {
            if (!askAudio(true)) launchProjection();  // 通知權限不管給不給都繼續
        } else if (code == REQ_AUDIO) {
            if (pendingShareUrl != null) launchProjection();  // 錄音權限不給也照樣分享畫面 (只是沒聲音)
        }
    }

    @Override
    @SuppressWarnings("deprecation")
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_FILE) {
            ValueCallback<Uri[]> cb = pendingFiles;
            pendingFiles = null;
            if (cb != null) cb.onReceiveValue(WebChromeClient.FileChooserParams.parseResult(resultCode, data));
            return;
        }
        if (requestCode != REQ_PROJECTION) return;
        if (resultCode == RESULT_OK && data != null && pendingShareUrl != null) {
            Intent svc = new Intent(this, ShareService.class)
                    .putExtra("url", pendingShareUrl).putExtra("fp", pendingShareFp)
                    .putExtra("code", resultCode).putExtra("data", data);
            startForegroundService(svc);
        } else {
            ShareService.status = "已取消 (需要允許螢幕錄製才能分享)";
        }
        pendingShareUrl = null;
        pendingShareFp = null;
    }

    @SuppressWarnings("deprecation")
    private void launchProjection() {
        if (pendingShareUrl == null) return;
        MediaProjectionManager m = (MediaProjectionManager) getSystemService(MEDIA_PROJECTION_SERVICE);
        try {
            // Android 14+ 只提供「整個畫面」：選單一 App 時切到主畫面就沒畫面，遙控座標也會對不上
            Intent capture = Build.VERSION.SDK_INT >= 34
                    ? m.createScreenCaptureIntent(MediaProjectionConfig.createConfigForDefaultDisplay())
                    : m.createScreenCaptureIntent();
            startActivityForResult(capture, REQ_PROJECTION);
        } catch (ActivityNotFoundException e) {
            ShareService.status = "這支手機不支援螢幕錄製";
            pendingShareUrl = null;
        }
    }

    // ------------------------------------------------------------ 視窗

    @Override
    public void onWindowFocusChanged(boolean hasFocus) {
        super.onWindowFocusChanged(hasFocus);
        if (hasFocus) hideSystemBars();
    }

    @SuppressWarnings("deprecation")
    private void hideSystemBars() {
        if (Build.VERSION.SDK_INT >= 30) {
            getWindow().setDecorFitsSystemWindows(false);
            WindowInsetsController c = getWindow().getInsetsController();
            if (c != null) {
                c.hide(WindowInsets.Type.statusBars() | WindowInsets.Type.navigationBars());
                c.setSystemBarsBehavior(WindowInsetsController.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE);
            }
        } else {
            getWindow().getDecorView().setSystemUiVisibility(
                    View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_FULLSCREEN
                            | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                            | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);
        }
    }

    private SharedPreferences prefs() {
        return getSharedPreferences("pd", MODE_PRIVATE);
    }

    private void applyKeepScreenOn() {
        if (prefs().getBoolean("keepOn", true)) {
            getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        } else {
            getWindow().clearFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        }
    }

    @Override
    protected void onDestroy() {
        if (Build.VERSION.SDK_INT >= 33 && backCallback != null) {
            getOnBackInvokedDispatcher().unregisterOnBackInvokedCallback(backCallback);
        }
        probes.shutdownNow();
        if (pendingFiles != null) pendingFiles.onReceiveValue(null);
        web.destroy();
        super.onDestroy();
    }

    // ------------------------------------------------------------ 位置資訊驗證 (審查 #9)

    /** 驗證並正規化位置資訊 v2；不合格回 null */
    static JSONObject validatePayload(JSONObject in, long nowSec) {
        try {
            Object v = in.opt("v");
            if (!(v instanceof Integer || v instanceof Long) || ((Number) v).longValue() != 2) return null;
            long ts = in.optLong("ts", 0);
            if (!PairCrypto.tsOk(ts, nowSec)) return null;
            String key = in.optString("key", null);
            if (!PairCrypto.isKey(key)) return null;
            String fp = in.optString("fp", "");
            if (!PairCrypto.isFp(fp)) return null;
            JSONArray lanIn = in.optJSONArray("lan");
            JSONArray lan = new JSONArray();
            if (lanIn != null) {
                if (lanIn.length() > 8) return null;   // 與 pairing.validate_payload 一致
                for (int i = 0; i < lanIn.length(); i++) {
                    String o = PairCrypto.lanOrigin(lanIn.optString(i, null));
                    if (o != null) lan.put(o);   // 個別不合規 (例如 VPN 的 198.18.x) 只略過，通道照樣可用
                }
            }
            Object t = in.opt("tunnel");
            String tunnel = null;
            if (t != null && t != JSONObject.NULL) {
                if (!(t instanceof String)) return null;
                tunnel = PairCrypto.tunnelOrigin((String) t);
                if (tunnel == null) return null;
            }
            JSONObject out = new JSONObject();
            out.put("v", 2);
            out.put("name", PairCrypto.cleanName(in.optString("name", "")));
            out.put("lan", lan);
            out.put("tunnel", tunnel == null ? JSONObject.NULL : tunnel);
            out.put("key", key);
            out.put("fp", fp.toLowerCase(Locale.ROOT));
            out.put("ts", ts);
            JSONArray ice = validateIce(in.opt("ice"));
            if (ice != null && ice.length() > 0) out.put("ice", ice);
            return out;
        } catch (Exception e) {
            return null;
        }
    }

    /**
     * 位置資訊的 "ice" (選填)：最多 4 組 {"urls":[1..8 個 stun:/turn:/turns: 網址, 各 ≤512 字],
     * "username"?: ≤512 字, "credential"?: ≤512 字}。
     * 沒有回空陣列；格式不合整組丟掉回 null (只是少了 TURN，區網 / 通道照樣能連)。
     */
    static JSONArray validateIce(Object raw) {
        if (raw == null || raw == JSONObject.NULL) return new JSONArray();
        if (!(raw instanceof JSONArray)) return null;
        JSONArray in = (JSONArray) raw;
        if (in.length() > PairCrypto.MAX_ICE) return null;
        JSONArray out = new JSONArray();
        try {
            for (int i = 0; i < in.length(); i++) {
                Object e = in.opt(i);
                if (!(e instanceof JSONObject)) return null;
                JSONObject s = (JSONObject) e;
                Object u = s.opt("urls");
                JSONArray urls = new JSONArray();
                if (u instanceof String) {   // RTCIceServer 也允許單一字串
                    if (!PairCrypto.isIceUrl((String) u)) return null;
                    urls.put(u);
                } else if (u instanceof JSONArray) {
                    JSONArray ua = (JSONArray) u;
                    if (ua.length() < 1 || ua.length() > PairCrypto.MAX_ICE_URLS) return null;
                    for (int j = 0; j < ua.length(); j++) {
                        Object x = ua.opt(j);
                        if (!(x instanceof String) || !PairCrypto.isIceUrl((String) x)) return null;
                        urls.put(x);
                    }
                } else {
                    return null;
                }
                JSONObject o = new JSONObject();
                o.put("urls", urls);
                for (String f : new String[]{"username", "credential"}) {
                    Object v = s.opt(f);
                    if (v == null || v == JSONObject.NULL) continue;
                    if (!(v instanceof String) || !PairCrypto.isIceStr((String) v)) return null;
                    o.put(f, v);
                }
                out.put(o);
            }
        } catch (Exception e) {
            return null;
        }
        return out;
    }

    // ------------------------------------------------------------ JS bridge (window.Android.xxx)

    private class Bridge {
        // ---------- 一般功能 (launcher 與釘選的電腦頁)

        @JavascriptInterface
        public void relaunch() {
            if (isTrustedPage()) openLauncher("lost");
        }

        /** 從遠端畫面頁切到「分享手機畫面」 */
        @JavascriptInterface
        public void openShare() {
            if (isTrustedPage()) openLauncher("share");
        }

        @JavascriptInterface
        public void stopShare() {
            if (!isTrustedPage()) return;
            runOnUiThread(() -> startService(new Intent(MainActivity.this, ShareService.class)
                    .setAction(ShareService.ACTION_STOP)));
        }

        @JavascriptInterface
        public String shareStatus() {
            if (!isTrustedPage()) return "{}";
            try {
                return new JSONObject()
                        .put("running", ShareService.running)
                        .put("status", ShareService.status)
                        .put("viewers", ShareService.viewers)
                        .put("via", ShareService.via)
                        .put("control", ControlService.enabled())
                        .put("controlSetting", SystemGuide.accessibilityOn(MainActivity.this))
                        .toString();
            } catch (Exception e) {
                return "{}";
            }
        }

        @JavascriptInterface
        public void openAccessibilitySettings() {
            if (!isTrustedPage()) return;
            runOnUiThread(() -> SystemGuide.openAccessibility(MainActivity.this));  // 直接開到本 App 的項目
        }

        /** 系統設定裡本 App 的無障礙服務是否開著 (被 MIUI 強制停止後會被系統關掉) */
        @JavascriptInterface
        public boolean accessibilityEnabled() {
            return isTrustedPage() && SystemGuide.accessibilityOn(MainActivity.this);
        }

        /** 給引導卡用：{"xiaomi":true,"sdk":34,"control":false,"controlSetting":false} */
        @JavascriptInterface
        public String deviceInfo() {
            if (!isTrustedPage()) return "{}";
            try {
                return new JSONObject()
                        .put("xiaomi", SystemGuide.isXiaomi())
                        .put("sdk", Build.VERSION.SDK_INT)
                        .put("control", ControlService.enabled())
                        .put("controlSetting", SystemGuide.accessibilityOn(MainActivity.this))
                        .toString();
            } catch (Exception e) {
                return "{}";
            }
        }

        /** 小米「自啟動管理」(其他手機退回 App 資訊頁) */
        @JavascriptInterface
        public void openAutostart() {
            if (isLauncher()) runOnUiThread(() -> SystemGuide.openAutostart(MainActivity.this));
        }

        /** 小米「省電策略」(其他手機退回 App 資訊頁) */
        @JavascriptInterface
        public void openBatterySettings() {
            if (isLauncher()) runOnUiThread(() -> SystemGuide.openBattery(MainActivity.this));
        }

        @JavascriptInterface
        public void openAppInfo() {
            if (isLauncher()) runOnUiThread(() -> SystemGuide.openAppInfo(MainActivity.this));
        }

        @JavascriptInterface
        public void exit() {
            if (isTrustedPage()) runOnUiThread(MainActivity.this::finishAndRemoveTask);
        }

        /** App 設定：{"mode":"pad|direct","sens":1,"keepOn":true}，給電腦頁套用預設觸控模式/靈敏度 */
        @JavascriptInterface
        public String prefs() {
            if (!isTrustedPage()) return "{}";
            SharedPreferences p = MainActivity.this.prefs();
            try {
                return new JSONObject()
                        .put("mode", p.getString("mode", "pad"))
                        .put("sens", Math.round(p.getFloat("sens", 1f) * 100) / 100.0)
                        .put("keepOn", p.getBoolean("keepOn", true))
                        .put("shareAudio", p.getBoolean("shareAudio", true))
                        .put("audioOk", AudioCapture.supported())
                        .toString();
            } catch (Exception e) {
                return "{}";
            }
        }

        // ---------- 敏感功能：只有 launcher 可用

        /** 存 App 設定 (launcher 設定頁) */
        @JavascriptInterface
        public boolean setPrefs(String json) {
            if (!isLauncher() || json == null || json.length() > 1000) return false;
            try {
                JSONObject o = new JSONObject(json);
                String mode = o.optString("mode", "pad");
                if (!mode.equals("pad") && !mode.equals("direct")) mode = "pad";
                double sens = o.optDouble("sens", 1);
                if (Double.isNaN(sens) || sens < 0.3 || sens > 5) sens = 1;
                boolean audio = o.optBoolean("shareAudio", true);
                MainActivity.this.prefs().edit().putString("mode", mode).putFloat("sens", (float) sens)
                        .putBoolean("keepOn", o.optBoolean("keepOn", true)).putBoolean("shareAudio", audio).apply();
                runOnUiThread(MainActivity.this::applyKeepScreenOn);
                if (audio) runOnUiThread(() -> askAudio(false));  // 剛打開聲音分享：現在就問錄音權限
                return true;
            } catch (Exception e) {
                return false;
            }
        }

        /** 由配對碼推算私密頻道 → {"topic": "pd-..."}；AES 金鑰不給網頁。無效回空字串 (remote.html 訂閱 MQTT 也要用) */
        @JavascriptInterface
        public String derive(String code) {
            if (!isAppPage() || !PairCrypto.isValid(code)) return "";
            try {
                return new JSONObject().put("topic", PairCrypto.derive(code).topic).toString();
            } catch (Exception e) {
                return "";
            }
        }

        /** 解開並驗證電腦發布的位置資訊；成功回正規化後的 JSON，失敗回空字串 */
        @JavascriptInterface
        public String decrypt(String code, String msg) {
            if (!isLauncher() || !PairCrypto.isValid(code) || msg == null || msg.length() > 64 * 1024) return "";
            try {
                String plain = PairCrypto.decrypt(PairCrypto.derive(code).key(), msg);
                JSONObject p = validatePayload(new JSONObject(plain), System.currentTimeMillis() / 1000);
                if (p == null) return "";
                Set<String> lan = new HashSet<>();
                JSONArray a = p.getJSONArray("lan");
                for (int i = 0; i < a.length(); i++) lan.add(a.getString(i));
                payloadFp = p.getString("fp");
                payloadTunnel = p.isNull("tunnel") ? null : p.getString("tunnel");
                payloadLan = Collections.unmodifiableSet(lan);
                payloadKey = p.getString("key");
                JSONArray ice = p.optJSONArray("ice");
                payloadIce = ice == null ? "[]" : ice.toString();
                return p.toString();
            } catch (Exception e) {
                return "";
            }
        }

        // ---------- MQTT 交換 / 內建遠端畫面：launcher 與 remote.html 可用 (金鑰不離開 Java)

        /** 加密一則交換訊息 (AAD "PocketDesk/v2/sig")；回 base64，失敗回空字串 */
        @JavascriptInterface
        public String sigEncrypt(String code, String json) {
            if (!isAppPage() || !PairCrypto.isValid(code) || json == null || json.length() > PairCrypto.MAX_SIG) return "";
            try {
                new JSONObject(json);   // 只加密 JSON 物件
                return PairCrypto.encrypt(PairCrypto.derive(code).key(), json, PairCrypto.SIG_AAD);
            } catch (Exception e) {
                return "";
            }
        }

        /** 解開一則交換訊息；成功回 JSON 物件字串，失敗 (金鑰不對 / 竄改 / 太大) 回空字串 */
        @JavascriptInterface
        public String sigDecrypt(String code, String msg) {
            if (!isAppPage() || !PairCrypto.isValid(code) || msg == null || msg.length() > PairCrypto.MAX_SIG) return "";
            try {
                String plain = PairCrypto.decrypt(PairCrypto.derive(code).key(), msg, PairCrypto.SIG_AAD);
                return new JSONObject(plain).toString();
            } catch (Exception e) {
                return "";
            }
        }

        /** 最近一次位置資訊裡已驗證的 ICE 伺服器 (TURN 臨時帳密)；沒有回 "[]" */
        @JavascriptInterface
        public String payloadIce() {
            if (!isAppPage()) return "[]";
            return payloadIce;
        }

        /** WebRTC 連不上時的備援：改開最近一次位置資訊的外網通道 (系統 CA，不釘選指紋)；沒有通道回 false */
        @JavascriptInterface
        public boolean useTunnel() {
            if (!isAppPage()) return false;
            final String t = payloadTunnel;
            final String k = payloadKey;
            if (t == null || !PairCrypto.isKey(k)) return false;
            boolean changed = !t.equals(pinnedOrigin) || !pinnedFp.isEmpty();
            pinnedFp = "";
            pinnedOrigin = t;
            runOnUiThread(() -> {
                if (changed) web.clearSslPreferences();
                web.loadUrl(t + "/#k=" + k);
            });
            return true;
        }

        /** 背景測試 GET {url}/ping；結果呼叫 window.onProbe(id, ok)。url 必須在最近一次位置資訊裡 */
        @JavascriptInterface
        public void probeAsync(String id, String url, String fp, int ms) {
            if (!isLauncher() || id == null || id.length() > 64) return;
            final String origin = originOf(url);
            final String want = fpFor(origin);
            final String given = fp == null ? "" : fp.toLowerCase(Locale.ROOT);
            final int timeout = Math.min(Math.max(ms, 500), 15000);
            final boolean allowed = want != null && want.equals(given) && origin.equals(url);
            Runnable job = () -> {
                boolean ok = allowed && Pinning.probe(origin, want, timeout);
                runOnUiThread(() -> {
                    if (isLauncher() && web != null) {
                        web.evaluateJavascript("window.onProbe&&window.onProbe(" + JSONObject.quote(id) + "," + ok + ")", null);
                    }
                });
            };
            try {
                probes.execute(job);
            } catch (Exception ignored) {
            }
        }

        /** 連線前設定釘選：區網 fp 必須等於位置資訊的指紋；外網通道 fp 為空 */
        @JavascriptInterface
        public boolean setPin(String origin, String fp) {
            if (!isLauncher()) return false;
            String o = originOf(origin);
            String want = fpFor(o);
            String given = fp == null ? "" : fp.toLowerCase(Locale.ROOT);
            if (want == null || !want.equals(given)) return false;
            boolean changed = !o.equals(pinnedOrigin) || !want.equals(pinnedFp);
            pinnedFp = want;
            pinnedOrigin = o;
            if (changed) runOnUiThread(() -> web.clearSslPreferences());  // 不沿用先前 proceed 過的憑證決定
            return true;
        }

        /** 開始把手機畫面分享給電腦 (會跳出系統的「允許螢幕錄製」)；wsUrl 必須指向位置資訊裡的電腦 */
        @JavascriptInterface
        public boolean startShare(String wsUrl, String fp) {
            if (!isLauncher() || !ShareService.validUrl(wsUrl) || !wsUrl.startsWith("wss://")) return false;
            String o = originOf("https://" + wsUrl.substring("wss://".length()));
            String want = fpFor(o);
            String given = fp == null ? "" : fp.toLowerCase(Locale.ROOT);
            if (want == null || !want.equals(given)) return false;
            if (ShareService.running) return false;   // 已在分享 (可能是給另一台)：不能假裝開始了
            runOnUiThread(() -> {
                if (ShareService.running) return;
                pendingShareUrl = wsUrl;
                pendingShareFp = want;
                ShareService.status = "等待你允許螢幕錄製…";
                SharedPreferences p = MainActivity.this.prefs();
                if (Build.VERSION.SDK_INT >= 33 && !p.getBoolean("askedNotify", false)
                        && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
                    p.edit().putBoolean("askedNotify", true).apply();
                    requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQ_NOTIFY);
                } else if (!askAudio(true)) {
                    launchProjection();
                }
            });
            return true;
        }
    }
}
