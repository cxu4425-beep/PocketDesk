package com.cxu.screenshare;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.Manifest;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.media.projection.MediaProjection;
import android.media.projection.MediaProjectionManager;
import android.net.wifi.WifiManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.Process;
import android.os.SystemClock;
import android.util.Base64;
import android.util.DisplayMetrics;
import android.view.Display;
import android.view.Surface;

import org.json.JSONObject;

import java.io.IOException;
import java.net.URI;
import java.nio.ByteBuffer;
import java.util.Locale;
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.TimeUnit;

/**
 * 把手機畫面分享給電腦：
 * MediaProjection → VirtualDisplay → 硬體 H.264 編碼 → WebSocket 傳到電腦程式 → 電腦瀏覽器解碼顯示。
 * 同一條 WebSocket 也接收電腦送來的控制指令 (交給 ControlService 執行)。
 */
public class ShareService extends Service {
    static final String ACTION_STOP = "com.cxu.screenshare.STOP";
    static volatile boolean running = false;
    static volatile String status = "未分享";
    static volatile String via = "";
    static volatile int viewers = 0;

    private static final int MAX_SIDE = 1600;  // 傳送畫面的長邊上限 (像素)
    // 擁塞控制 (和電腦端推流相同做法)：小佇列 + 丟舊格 + AIMD 調位元率
    private static final int START_BITRATE = 6_000_000, MAX_BITRATE = 12_000_000, MIN_BITRATE = 1_500_000;
    private static final int QUEUE_MAX = 3;            // 送出佇列最多 3 格 (原本 30 格 ≈ 1 秒延遲)
    private static final long MAX_AGE_MS = 150;        // 在佇列裡超過 150ms 的舊畫面直接丟
    private static final long WINDOW_MS = 1000;        // 每秒判斷一次 (降速最多每秒一次)
    private static final long BUSY_CUT_MS = 800;       // 一秒內送出卡住超過 0.8 秒 (或丟過格) → 網路跟不上，降速
    private static final long BUSY_OK_MS = 500;        // 一秒內送出不到 0.5 秒 → 有餘裕
    private static final int CLEAN_WINDOWS = 3;        // 連續 3 秒有餘裕才升速
    private static final int CLEAN_NEAR_CUT = 8;       // 已接近上次降速前的位元率：8 秒才再試 (避免來回震盪)
    private static final long AGE_CUT_MS = 100;        // 一秒內有畫面在佇列等超過 100ms 才送出 → 降速
    private static final long AGE_OK_MS = 50;          // 一秒內最久等待 <50ms 才算有餘裕
    private static final long KEY_GAP_MS = 250;        // 等關鍵格時自己要求的最短間隔
    private static final long WRITE_STUCK_MS = 8000;   // 一次寫入卡超過 8 秒：當作斷線，關掉重連
    private static final int SEND_BUFFER = 32 * 1024;  // SO_SNDBUF (Linux 會加倍 → 實際約 64KB；3Mbps 下約 170ms 的緩衝)
    private static final String QTI_LOW_LATENCY = "vendor.qti-ext-enc-low-latency.enable";

    /** 送出佇列的一格：帶進佇列的時間，太舊就丟 */
    private static final class Pkt {
        final byte[] data;
        final long t;
        final boolean key;

        Pkt(byte[] data, long t, boolean key) {
            this.data = data;
            this.t = t;
            this.key = key;
        }
    }

    private MediaProjection projection;
    private VirtualDisplay display;
    private MediaCodec codec;
    private Surface surface;
    // 編碼執行緒換編碼器 (旋轉) 與 onDestroy 釋放不能交錯，否則新建的編碼器會沒人釋放
    private final Object codecLock = new Object();
    private Handler main;
    private String url;
    private String fp;               // 區網：電腦憑證指紋 (釘選)；外網通道：空字串
    private volatile String endStatus;  // 停止原因 (例如金鑰錯誤)，onDestroy 時保留給畫面顯示

    private volatile boolean stopped;
    private volatile boolean keyRequested, reconfigure, waitKey = true;
    private volatile WsClient ws;
    private final ArrayBlockingQueue<Pkt> sendQueue = new ArrayBlockingQueue<>(QUEUE_MAX);
    private final Object queueLock = new Object();  // 「檢查 waitKey + 放進佇列」與「丟格」不能交錯
    private byte[] csd;  // SPS/PPS，每個關鍵影格前都附上，讓中途加入的電腦也能解碼
    private volatile long lastKeyRequest;
    private volatile int bitrate = START_BITRATE;  // 目標位元率 (送出執行緒調整)
    private int appliedBitrate;                     // 編碼器目前的位元率 (編碼執行緒)
    private volatile boolean dropped;               // 有丟過畫面 (視為壅塞)
    // 已強制要求關鍵格、還沒送出：同一次丟格事件只要求一次 (每丟一格就要一次會變成關鍵格風暴)
    private volatile boolean keyPending;
    private volatile boolean infoNow;               // 盡快送一次 info
    private long windowStart, busyMs, maxAgeMs;
    private int cleanWindows, cutAt;               // cutAt：上次降速前的位元率 (網路大概的上限)
    private WifiManager.WifiLock wifiLock;
    private Boolean notifiedCtl;  // 通知目前顯示的控制權限狀態
    private volatile int realW, realH, vw, vh, dpi, rotation;
    private volatile long reconfigRetryAt;  // 旋轉換編碼器失敗後，暫停重試到這個時間
    // v2.4 聲音：電腦端有觀看端開喇叭時 ({"t":"audio","on":true}) 才錄；封包 [0x02][pts 8B][Opus/AAC]
    private static final int AUDIO_QUEUE = 12;      // 等著送的聲音封包 (約 240ms)，滿了丟最舊的
    private final ArrayBlockingQueue<byte[]> audioQueue = new ArrayBlockingQueue<>(AUDIO_QUEUE);
    private final Object audioLock = new Object();
    private AudioCapture audioCap;
    private volatile boolean audioWanted;           // 電腦端要聲音
    private volatile String audioState = "off";     // ok | off | denied | unsupported | error (回報給電腦)
    private volatile String audioCodec, audioCfg;   // 編碼器確定後才有
    private Boolean notifiedAudio;

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null || ACTION_STOP.equals(intent.getAction())) {
            stopSelf();
            return START_NOT_STICKY;
        }
        if (running) return START_NOT_STICKY;
        startForegroundCompat();  // Android 14 起必須先成為前景服務才能取得 MediaProjection

        url = intent.getStringExtra("url");
        fp = intent.getStringExtra("fp");
        if (fp == null) fp = "";
        int code = intent.getIntExtra("code", 0);
        Intent data = projectionData(intent);
        if (!validUrl(url) || (!fp.isEmpty() && !PairCrypto.isFp(fp)) || data == null) {
            endStatus = "分享失敗：連線資訊不正確";
            stopSelf();
            return START_NOT_STICKY;
        }
        endStatus = null;
        MediaProjectionManager mpm = (MediaProjectionManager) getSystemService(MEDIA_PROJECTION_SERVICE);
        try {
            projection = mpm.getMediaProjection(code, data);
        } catch (RuntimeException e) {
            projection = null;
        }
        if (projection == null) {
            endStatus = "無法取得螢幕錄製權限";
            stopSelf();
            return START_NOT_STICKY;
        }
        main = new Handler(Looper.getMainLooper());
        projection.registerCallback(new MediaProjection.Callback() {
            @Override
            public void onStop() {  // 使用者從系統的錄影提示按停止
                stopSelf();
            }
        }, main);

        running = true;
        stopped = false;
        try {
            measure();
            createCodec();
            display = projection.createVirtualDisplay("PocketDesk", vw, vh, dpi,
                    DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR, surface, null, null);
        } catch (Exception e) {
            endStatus = "啟動失敗：" + e.getMessage();
            stopSelf();
            return START_NOT_STICKY;
        }
        acquireWifiLock();
        audioState = initialAudioState();
        status = "連線到電腦中…";
        new Thread(this::encodeLoop, "encode").start();
        new Thread(this::sendLoop, "send").start();
        new Thread(this::netLoop, "net").start();
        main.postDelayed(rotationWatch, 500);
        return START_NOT_STICKY;
    }

    @SuppressWarnings("deprecation")
    private static Intent projectionData(Intent intent) {
        if (Build.VERSION.SDK_INT >= 33) return intent.getParcelableExtra("data", Intent.class);
        return intent.getParcelableExtra("data");
    }

    /** 只接受 wss/ws://主機/api/phone/ws?role=phone&key=... */
    static boolean validUrl(String url) {
        if (url == null || url.length() > 2048) return false;
        try {
            URI u = URI.create(url);
            String q = u.getRawQuery();
            return ("wss".equals(u.getScheme()) || "ws".equals(u.getScheme())) && u.getHost() != null
                    && "/api/phone/ws".equals(u.getRawPath()) && u.getRawFragment() == null
                    && q != null && ("&" + q + "&").contains("&role=phone&") && ("&" + q).contains("&key=");
        } catch (IllegalArgumentException e) {
            return false;
        }
    }

    private void startForegroundCompat() {
        NotificationManager nm = getSystemService(NotificationManager.class);
        nm.createNotificationChannel(new NotificationChannel("share", "螢幕分享", NotificationManager.IMPORTANCE_LOW));
        boolean ctl = ControlService.enabled();
        notifiedCtl = ctl;
        Notification n = buildNotification(ctl);
        if (Build.VERSION.SDK_INT >= 29) {
            startForeground(1, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION);
        } else {
            startForeground(1, n);
        }
    }

    /** ctl = 無障礙控制服務有沒有連上；沒有就在通知加「開啟控制權限」 */
    private Notification buildNotification(boolean ctl) {
        Notification.Builder b = new Notification.Builder(this, "share");
        PendingIntent stopPi = PendingIntent.getService(this, 0,
                new Intent(this, ShareService.class).setAction(ACTION_STOP), PendingIntent.FLAG_IMMUTABLE);
        PendingIntent openPi = PendingIntent.getActivity(this, 0,
                new Intent(this, MainActivity.class), PendingIntent.FLAG_IMMUTABLE);
        b.setSmallIcon(android.R.drawable.ic_menu_share)
                .setContentTitle("PocketDesk：正在分享手機畫面給電腦")
                .setContentText(ctl ? (audioOn() ? "含聲音 · 點「停止」結束分享" : "點「停止」結束分享")
                        : "電腦目前只能看：點「開啟控制權限」讓電腦可以操作")
                .setOngoing(true)
                .setContentIntent(openPi);
        if (!ctl) {
            // 交給 MainActivity 開設定 (深層連結失敗時才能退回一般無障礙頁)
            PendingIntent ctlPi = PendingIntent.getActivity(this, 1,
                    new Intent(this, MainActivity.class).setAction(MainActivity.ACTION_OPEN_A11Y),
                    PendingIntent.FLAG_IMMUTABLE | PendingIntent.FLAG_UPDATE_CURRENT);
            addAction(b, android.R.drawable.ic_menu_manage, "開啟控制權限", ctlPi);
        }
        addAction(b, android.R.drawable.ic_menu_close_clear_cancel, "停止", stopPi);
        return b.build();
    }

    @SuppressWarnings("deprecation")
    private static void addAction(Notification.Builder b, int icon, String title, PendingIntent pi) {
        b.addAction(icon, title, pi);
    }

    /** 控制權限狀態改變時更新通知 (主執行緒) */
    private void refreshNotification() {
        boolean ctl = ControlService.enabled();
        boolean au = audioOn();
        if (stopped || (Boolean.valueOf(ctl).equals(notifiedCtl) && Boolean.valueOf(au).equals(notifiedAudio))) return;
        notifiedCtl = ctl;
        notifiedAudio = au;
        try {
            getSystemService(NotificationManager.class).notify(1, buildNotification(ctl));
        } catch (RuntimeException ignored) {
        }
    }

    /** 分享期間 Wi-Fi 不進省電模式 (Android 10+ 用低延遲模式) */
    @SuppressWarnings("deprecation")
    private void acquireWifiLock() {
        try {
            WifiManager wm = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
            if (wm == null) return;
            int mode = Build.VERSION.SDK_INT >= 29 ? WifiManager.WIFI_MODE_FULL_LOW_LATENCY
                    : WifiManager.WIFI_MODE_FULL_HIGH_PERF;
            wifiLock = wm.createWifiLock(mode, "PocketDesk:share");
            wifiLock.setReferenceCounted(false);
            wifiLock.acquire();
        } catch (RuntimeException e) {  // 缺權限 / ROM 限制：不影響分享
            wifiLock = null;
        }
    }

    private static void boostThread() {
        try {
            Process.setThreadPriority(Process.THREAD_PRIORITY_DISPLAY);
        } catch (RuntimeException ignored) {
        }
    }

    // ------------------------------------------------------------ 畫面大小 / 編碼器

    private int[] readDisplay() {
        DisplayManager dm = getSystemService(DisplayManager.class);
        Display d = dm.getDisplay(Display.DEFAULT_DISPLAY);
        DisplayMetrics m = new DisplayMetrics();
        d.getRealMetrics(m);
        return new int[]{m.widthPixels, m.heightPixels, m.densityDpi, d.getRotation()};
    }

    private void measure() {
        int[] d = readDisplay();
        realW = d[0];
        realH = d[1];
        dpi = d[2];
        rotation = d[3];
        double s = Math.min(1.0, (double) MAX_SIDE / Math.max(realW, realH));
        vw = Math.max(16, (int) Math.round(realW * s / 16) * 16);  // 編碼器偏好 16 的倍數
        vh = Math.max(16, (int) Math.round(realH * s / 16) * 16);
    }

    private MediaFormat baseFormat() {
        MediaFormat f = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, vw, vh);
        f.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        f.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
        f.setInteger(MediaFormat.KEY_FRAME_RATE, 30);
        f.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 10);  // 需要時另外要求關鍵格，平常不要一直送大格
        f.setLong(MediaFormat.KEY_REPEAT_PREVIOUS_FRAME_AFTER, 100_000);  // 畫面靜止時也持續送 (10fps)
        f.setInteger(MediaFormat.KEY_PRIORITY, 0);  // 即時優先
        return f;
    }

    /** 低延遲設定：每一項都先確認系統版本 / 編碼器支援；不支援的就不設 */
    private MediaFormat tunedFormat(MediaCodec c) {
        MediaFormat f = baseFormat();
        if (Build.VERSION.SDK_INT >= 29) {
            f.setFloat(MediaFormat.KEY_MAX_FPS_TO_ENCODER, 30f);  // 120Hz 螢幕也只送 30fps
        }
        if (Build.VERSION.SDK_INT >= 30) f.setInteger(MediaFormat.KEY_LATENCY, 1);
        String name = "";
        try {
            name = c.getName().toLowerCase(Locale.ROOT);
            MediaCodecInfo.CodecCapabilities caps = c.getCodecInfo().getCapabilitiesForType(MediaFormat.MIMETYPE_VIDEO_AVC);
            MediaCodecInfo.EncoderCapabilities enc = caps.getEncoderCapabilities();
            if (enc != null && enc.isBitrateModeSupported(MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_CBR)) {
                f.setInteger(MediaFormat.KEY_BITRATE_MODE, MediaCodecInfo.EncoderCapabilities.BITRATE_MODE_CBR);
            }
            // High profile 只在能明確關掉 B 幀時才用 (B 幀會增加延遲)
            if (Build.VERSION.SDK_INT >= 29) {
                int level = 0;
                for (MediaCodecInfo.CodecProfileLevel pl : caps.profileLevels) {
                    if (pl.profile == MediaCodecInfo.CodecProfileLevel.AVCProfileHigh) level = Math.max(level, pl.level);
                }
                if (level > 0) {
                    f.setInteger(MediaFormat.KEY_PROFILE, MediaCodecInfo.CodecProfileLevel.AVCProfileHigh);
                    f.setInteger(MediaFormat.KEY_LEVEL, level);
                    f.setInteger(MediaFormat.KEY_MAX_B_FRAMES, 0);
                }
            }
        } catch (RuntimeException ignored) {
        }
        if (name.contains("qti") || name.contains("qcom")) {
            f.setInteger(QTI_LOW_LATENCY, 1);  // 高通低延遲擴充 (不接受時 configure 失敗會退回基本設定)
        }
        return f;
    }

    /** 建好並啟動的新編碼器 (成功才交給呼叫端放進欄位) */
    private static final class Enc {
        final MediaCodec codec;
        final Surface surface;

        Enc(MediaCodec codec, Surface surface) {
            this.codec = codec;
            this.surface = surface;
        }
    }

    /** 先停編碼器再放它的輸入 surface；stop() 失敗 (錯誤狀態) 也一定 release */
    private static void releaseQuietly(MediaCodec c, Surface s) {
        if (c != null) {
            try { c.stop(); } catch (RuntimeException ignored) { }
            try { c.release(); } catch (RuntimeException ignored) { }
        }
        if (s != null) try { s.release(); } catch (RuntimeException ignored) { }
    }

    /** 建一個新編碼器：失敗時自己釋放乾淨再丟例外，不動 codec/surface 欄位 */
    private Enc buildCodec() throws IOException {
        MediaCodec c = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
        Surface s = null;
        try {
            c.configure(tunedFormat(c), null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            s = c.createInputSurface();
            c.start();
            return new Enc(c, s);
        } catch (RuntimeException e) {
            releaseQuietly(c, s);
        }
        // 有些編碼器不接受額外設定：換一個新的編碼器，用原本的基本設定
        c = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
        s = null;
        try {
            c.configure(baseFormat(), null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            s = c.createInputSurface();
            c.start();
            return new Enc(c, s);
        } catch (RuntimeException e) {
            releaseQuietly(c, s);
            throw e;
        }
    }

    private void createCodec() throws IOException {
        Enc e = buildCodec();
        codec = e.codec;
        surface = e.surface;
        appliedBitrate = bitrate;
        csd = null;
    }

    /** 螢幕旋轉：換一個新尺寸的編碼器 (Android 14 不允許重建 VirtualDisplay，只能 resize + 換 surface) */
    private void doReconfigure() throws IOException {
        synchronized (codecLock) {
            if (stopped) return;
            MediaCodec old = codec;
            Surface oldSurface = surface;
            int[] prev = {realW, realH, dpi, rotation, vw, vh};
            measure();
            Enc e = null;
            try {
                e = buildCodec();
                display.resize(vw, vh, dpi);
                display.setSurface(e.surface);
            } catch (IOException | RuntimeException ex) {
                // 換不過去：舊編碼器原封不動繼續用 (尺寸、surface 都接回去)，丟掉新的；3 秒後再試
                realW = prev[0]; realH = prev[1]; dpi = prev[2]; rotation = prev[3]; vw = prev[4]; vh = prev[5];
                try { display.resize(vw, vh, dpi); } catch (RuntimeException ignored) { }
                try { display.setSurface(oldSurface); } catch (RuntimeException ignored) { }
                if (e != null) releaseQuietly(e.codec, e.surface);
                reconfigRetryAt = SystemClock.uptimeMillis() + 3000;
                throw ex;
            }
            codec = e.codec;
            surface = e.surface;
            appliedBitrate = bitrate;
            csd = null;
            releaseQuietly(old, oldSurface);
        }
        waitKey = true;
        infoNow = true;  // 由送出執行緒送 info，編碼執行緒不要卡在送出鎖上
    }

    private final Runnable rotationWatch = new Runnable() {
        @Override
        public void run() {
            if (stopped) return;
            int[] d = readDisplay();
            if ((d[0] != realW || d[1] != realH || d[3] != rotation)
                    && SystemClock.uptimeMillis() >= reconfigRetryAt) reconfigure = true;
            // 看門狗：寫入卡死 (網路斷了但 TCP 還沒發現) → 在背景關掉連線，netLoop 會重連
            WsClient c = ws;
            if (c != null && !c.isClosed() && c.writeStuckMs() > WRITE_STUCK_MS) {
                new Thread(c::close, "ws-close").start();
            }
            refreshNotification();
            main.postDelayed(this, 500);
        }
    };

    // ------------------------------------------------------------ 編碼 → 傳送

    private void encodeLoop() {
        boostThread();
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        int errors = 0;
        while (!stopped) {
            try {
                if (reconfigure) {
                    reconfigure = false;
                    doReconfigure();
                }
                if (keyRequested) {
                    keyRequested = false;
                    Bundle b = new Bundle();
                    b.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);
                    codec.setParameters(b);
                }
                int br = bitrate;
                if (br != appliedBitrate) {  // AIMD 調速：即時改位元率，不用重建編碼器
                    appliedBitrate = br;
                    Bundle b = new Bundle();
                    b.putInt(MediaCodec.PARAMETER_KEY_VIDEO_BITRATE, br);
                    codec.setParameters(b);
                }
                int idx = codec.dequeueOutputBuffer(info, 20000);
                if (idx < 0) continue;
                ByteBuffer buf = codec.getOutputBuffer(idx);
                byte[] data = new byte[info.size];
                buf.position(info.offset);
                buf.limit(info.offset + info.size);
                buf.get(data);
                codec.releaseOutputBuffer(idx, false);
                errors = 0;
                if ((info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0) {
                    csd = data;
                    continue;
                }
                boolean key = (info.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0;
                if (key && csd != null) {
                    byte[] all = new byte[csd.length + data.length];
                    System.arraycopy(csd, 0, all, 0, csd.length);
                    System.arraycopy(data, 0, all, csd.length, data.length);
                    data = all;
                }
                enqueue(key, info.presentationTimeUs, data);
            } catch (Throwable e) {  // 連 OutOfMemoryError 也接住：行程當掉會連帶關閉無障礙服務
                if (stopped) return;
                status = "編碼錯誤：" + e.getMessage();
                if (++errors >= 3) {  // 一直出錯：重建編碼器
                    errors = 0;
                    reconfigure = true;
                }
                try { Thread.sleep(500); } catch (InterruptedException ignored) { }
            }
        }
    }

    /** 要求關鍵格；距上次要求不到 gapMs 就略過 (0 = 丟格後一定要立刻拿到)。回傳有沒有真的要求 */
    private boolean requestKey(long gapMs) {
        long now = SystemClock.uptimeMillis();
        if (now - lastKeyRequest < gapMs) return false;
        lastKeyRequest = now;
        keyRequested = true;
        return true;
    }

    /** 丟掉積壓的畫面，從下一個關鍵影格重新開始 (呼叫時要持有 queueLock) */
    private void dropAll() {
        boolean hadKey = false;
        for (Pkt q : sendQueue) hadKey |= q.key;
        sendQueue.clear();
        waitKey = true;
        dropped = true;
        if (!keyPending || hadKey) {  // 丟到的關鍵格就是剛要的那一格：要重新要求
            keyPending = true;
            requestKey(0);
        }
    }

    /** 佇列頭的畫面太舊：佇列裡有關鍵格就只丟它之前的 (關鍵格可獨立解碼，不用再要一格大的)，
     *  沒有才整個丟掉重要 (呼叫時要持有 queueLock，且只能由送出執行緒呼叫) */
    private void dropStale() {
        boolean hasKey = false;
        for (Pkt q : sendQueue) {
            if (q.key) {
                hasKey = true;
                break;
            }
        }
        if (!hasKey) {
            dropAll();
            return;
        }
        Pkt head;
        while ((head = sendQueue.peek()) != null && !head.key) sendQueue.poll();
        dropped = true;
    }

    /** 佇列滿了但中間有關鍵格：丟掉它之前 (較舊) 的畫面騰出空間，不必連關鍵格一起丟再要一格。
     *  回傳 -1 = 佇列裡沒有關鍵格；0 = 關鍵格就在最前面 (沒得丟)；1 = 已騰出空間。
     *  編碼執行緒呼叫 (送出執行緒同時在取)：只用 remove(物件) 移除關鍵格之前的，不會誤刪它之後的 */
    private int dropBeforeKey() {
        java.util.ArrayList<Pkt> older = new java.util.ArrayList<>();
        boolean hasKey = false;
        for (Pkt q : sendQueue) {
            if (q.key) {
                hasKey = true;
                break;
            }
            older.add(q);
        }
        if (!hasKey) return -1;
        if (older.isEmpty()) return 0;
        for (Pkt q : older) sendQueue.remove(q);
        dropped = true;
        return 1;
    }

    private void enqueue(boolean key, long pts, byte[] data) {
        if (ws == null || viewers == 0) {  // 沒人在看就不傳，省流量
            waitKey = true;
            keyPending = false;
            return;
        }
        byte[] pkt = new byte[9 + data.length];  // [旗標 1B][時間戳 8B][H.264 資料]
        pkt[0] = (byte) (key ? 1 : 0);
        for (int i = 0; i < 8; i++) pkt[1 + i] = (byte) (pts >> (56 - 8 * i));
        System.arraycopy(data, 0, pkt, 9, data.length);
        synchronized (queueLock) {
            if (waitKey && !key) {
                // 等關鍵格中：還沒要過就要 (最多每 250ms 一次，塞住時不要整條頻寬都拿去送關鍵格)；
                // 已經要了就每秒補要一次 (要求可能被吃掉)
                if (requestKey(keyPending ? 1000 : KEY_GAP_MS)) keyPending = true;
                return;
            }
            Pkt p = new Pkt(pkt, SystemClock.uptimeMillis(), key);
            if (!sendQueue.offer(p)) {  // 網路太慢塞住了
                if (key) {
                    // 關鍵格可獨立解碼：清掉比它舊的，從它開始 (丟掉剛要到的關鍵格只會再等一秒)
                    sendQueue.clear();
                    sendQueue.offer(p);
                    waitKey = false;
                    dropped = true;
                    return;
                }
                int r = dropBeforeKey();
                if (r > 0 && sendQueue.offer(p)) return;
                if (r == 0) {
                    // 關鍵格在最前面 (送它前一格就卡住了)：這格起先丟掉，關鍵格照送，送完再要下一格
                    // (整個丟掉立刻再要一格，新的大關鍵格只會又塞在同一個地方)
                    waitKey = true;
                    dropped = true;
                    return;
                }
                dropAll();
                return;
            }
            if (key) waitKey = false;
        }
    }

    /**
     * AIMD (依「送出佔了多少時間」與「畫面在佇列等多久」判斷，不看單格耗時：動態畫面影格大、送得久是正常的，不該因此降畫質)：
     * 每秒結算一次；丟過格、送出卡住 >80% 或有畫面等 >100ms → ×0.75 (下限 1.5Mbps)；
     * 送出 <50% 且最久等待 <50ms 連續 3 秒 → ×1.1 (上限 12Mbps)，接近上次降速前的位元率時要 8 秒才再試。
     */
    private void adapt(long took, long age, long now) {
        busyMs += took;
        if (age > maxAgeMs) maxAgeMs = age;
        if (now - windowStart < WINDOW_MS) return;
        boolean drop = dropped;
        dropped = false;
        int br = bitrate;
        if (drop || busyMs > BUSY_CUT_MS || maxAgeMs > AGE_CUT_MS) {
            cutAt = br;
            br = Math.max(MIN_BITRATE, (int) (br * 0.75));
            cleanWindows = 0;
        } else if (busyMs < BUSY_OK_MS && maxAgeMs < AGE_OK_MS) {
            boolean near = br * 1.1 >= cutAt;
            if (++cleanWindows >= (near ? CLEAN_NEAR_CUT : CLEAN_WINDOWS)) {
                cleanWindows = 0;
                br = Math.min(MAX_BITRATE, (int) (br * 1.1));
                if (br > cutAt) cutAt = 0;  // 超過上次的上限還很順：網路變好了，恢復正常升速
            }
        } else {
            cleanWindows = 0;  // 接近上限：維持
        }
        bitrate = br;
        windowStart = now;
        busyMs = 0;
        maxAgeMs = 0;
    }

    // ------------------------------------------------------------ 聲音 (v2.4)

    private String initialAudioState() {
        if (!AudioCapture.supported()) return "unsupported";
        if (!getSharedPreferences("pd", MODE_PRIVATE).getBoolean("shareAudio", true)) return "off";
        if (checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED) return "denied";
        return "ok";
    }

    private boolean audioOn() {
        AudioCapture a = audioCap;
        return a != null && a.isRunning();
    }

    private void setAudio(boolean on) {
        audioWanted = on;
        synchronized (audioLock) {
            if (on && "ok".equals(audioState) && projection != null && !stopped) {
                if (audioCap == null || !audioCap.isRunning()) {
                    audioQueue.clear();
                    audioCap = new AudioCapture(projection, audioSink);
                    audioCap.start();
                }
            } else if (audioCap != null) {
                audioCap.stop();
                audioCap = null;
                audioQueue.clear();
            }
        }
        infoNow = true;
        if (main != null) main.post(this::refreshNotification);
    }

    private final AudioCapture.Sink audioSink = new AudioCapture.Sink() {
        @Override
        public void onFormat(String codec, byte[] config) {
            audioCodec = codec;
            audioCfg = config != null ? Base64.encodeToString(config, Base64.NO_WRAP) : null;
            infoNow = true;
        }

        @Override
        public void onPacket(byte[] data, long ptsUs) {
            if (ws == null || !audioWanted) return;
            byte[] pkt = new byte[9 + data.length];
            pkt[0] = 2;
            for (int i = 0; i < 8; i++) pkt[1 + i] = (byte) (ptsUs >>> (56 - 8 * i));
            System.arraycopy(data, 0, pkt, 9, data.length);
            while (!audioQueue.offer(pkt)) audioQueue.poll();  // 滿了丟最舊的：聲音寧可跳一小段也不累積延遲
        }

        @Override
        public void onError(String state, String message) {
            audioState = state;
            infoNow = true;
            synchronized (audioLock) {
                audioCap = null;
            }
            if (main != null) main.post(ShareService.this::refreshNotification);
        }
    };

    private void sendLoop() {
        boostThread();
        long lastInfo = 0;
        while (!stopped) {
            WsClient c = null;
            try {
                Pkt p = sendQueue.poll(audioOn() ? 10 : 100, TimeUnit.MILLISECONDS);
                c = ws;
                if (c == null) continue;
                byte[] a;
                while ((a = audioQueue.poll()) != null) c.sendBinary(a);  // 聲音封包很小，先送 (不參與視訊的調速 / 丟格)
                long now = SystemClock.uptimeMillis();
                long took = 0, age = 0;
                if (p != null && !p.key && now - p.t > MAX_AGE_MS) {  // 太舊了：丟掉，跳到佇列裡的關鍵格或立刻要一格
                    synchronized (queueLock) {
                        dropStale();
                    }
                    p = null;
                }
                if (p != null) {
                    age = now - p.t;
                    if (p.key) keyPending = false;  // 關鍵格一定送 (丟了再要一格只會更慢)
                    c.sendBinary(p.data);
                    took = SystemClock.uptimeMillis() - now;
                    now += took;
                }
                adapt(took, age, now);
                if (infoNow || now - lastInfo > 3000) {  // 定期回報狀態 (例如控制權限有沒有開)
                    infoNow = false;
                    lastInfo = now;
                    sendInfo(c);
                }
            } catch (InterruptedException e) {
                return;
            } catch (IOException e) {
                if (c != null) c.close();  // 只關送失敗的那條連線 (ws 可能已換成新連線)
            } catch (Throwable e) {  // 不讓整個行程當掉
                if (stopped) return;
                try { Thread.sleep(100); } catch (InterruptedException ie) { return; }
            }
        }
    }

    private void sendInfo(WsClient c) {
        try {
            JSONObject o = new JSONObject();
            o.put("t", "info");
            o.put("name", Build.MANUFACTURER + " " + Build.MODEL);
            o.put("w", realW);
            o.put("h", realH);
            o.put("vw", vw);
            o.put("vh", vh);
            o.put("control", ControlService.enabled());
            o.put("audio", audioState);
            if (audioCodec != null) o.put("acodec", audioCodec);
            if (audioCfg != null) o.put("acfg", audioCfg);
            c.sendText(o.toString());
        } catch (Exception ignored) {
        }
    }

    // ------------------------------------------------------------ 連線 / 接收控制指令

    private void netLoop() {
        int fails = 0;
        while (!stopped) {
            WsClient c = new WsClient();
            c.setSendBuffer(SEND_BUFFER);  // 小緩衝：不讓系統緩衝藏住延遲 (連線前設定)
            boolean connected = false;
            try {
                status = "連線到電腦中…";
                c.connect(url, 8000, fp);
                connected = true;
                fails = 0;
                bitrate = START_BITRATE;  // 新連線 (可能換了網路)：從起始位元率重新調
                windowStart = SystemClock.uptimeMillis();
                busyMs = 0;
                maxAgeMs = 0;
                cleanWindows = 0;
                cutAt = 0;
                waitKey = true;
                keyPending = false;
                keyRequested = true;
                ws = c;
                status = "分享中 · 等待電腦開啟畫面";
                infoNow = true;
                String msg;
                while (!stopped && (msg = c.readText()) != null) handle(msg);
            } catch (WsClient.Rejected e) {
                // 金鑰錯誤 / 被電腦中斷 / 失敗太多次被封鎖：重試只會更糟，直接停止
                endStatus = e.code == 429 ? "嘗試太多次，電腦暫時封鎖連線，請稍後再試"
                        : e.code == 403 ? "已被電腦中斷連線" : "金鑰錯誤，請回到 App 重新連線";
                stopped = true;
            } catch (Throwable e) {
                if (!stopped) status = "連不到電腦：" + (e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName());
            }
            ws = null;
            viewers = 0;
            setAudio(false);  // 重連後電腦端會再告訴我們要不要聲音
            c.close();
            synchronized (queueLock) {
                sendQueue.clear();
            }
            if (endStatus != null) {
                main.post(this::stopSelf);
                return;
            }
            if (!stopped) {
                if (!connected) fails++;
                int wait = connected ? 3000 : Math.min(3000 << Math.min(fails - 1, 4), 30000);  // 3,6,12,24,30 秒退避
                if (!status.startsWith("連不到")) status = "與電腦斷線，" + (wait / 1000) + " 秒後重試…";
                try { Thread.sleep(wait); } catch (InterruptedException e) { return; }
            }
        }
    }

    private void handle(String msg) {
        try {
            JSONObject o = new JSONObject(msg);
            switch (o.optString("t")) {
                case "key":
                    keyRequested = true;
                    break;
                case "viewers":
                    viewers = o.optInt("n");
                    status = viewers > 0 ? "分享中 · 電腦正在觀看" : "分享中 · 等待電腦開啟畫面";
                    if (viewers > 0) keyRequested = true;
                    break;
                case "via":
                    via = o.optString("via");
                    break;
                case "audio":
                    setAudio(o.optBoolean("on"));
                    break;
                case "gesture":
                    ControlService.gesture(o.optJSONArray("pts"), realW, realH);
                    break;
                case "scroll":
                    ControlService.scroll(o.optDouble("x"), o.optDouble("y"), o.optInt("dy"), realW, realH);
                    break;
                case "global":
                    ControlService.global(o.optString("action"));
                    break;
                case "text":
                    ControlService.typeText(o.optString("text"));
                    break;
                case "keypress":
                    ControlService.key(o.optString("k"));
                    break;
            }
        } catch (Throwable ignored) {  // 單一指令出錯不能讓連線或行程掛掉
        }
    }

    @Override
    public void onDestroy() {
        stopped = true;
        running = false;
        viewers = 0;
        status = endStatus != null ? endStatus : "已停止分享";
        if (main != null) main.removeCallbacks(rotationWatch);
        WsClient c = ws;
        if (c != null) c.close();
        setAudio(false);
        synchronized (codecLock) {
            try { if (display != null) display.release(); } catch (Exception ignored) { }
            // stop() 失敗 (編碼器在錯誤狀態) 也一定要 release，不然硬體編碼器會漏掉
            if (codec != null) {
                try { codec.stop(); } catch (Exception ignored) { }
                try { codec.release(); } catch (Exception ignored) { }
            }
            try { if (surface != null) surface.release(); } catch (Exception ignored) { }
        }
        try { if (projection != null) projection.stop(); } catch (Exception ignored) { }
        try { if (wifiLock != null && wifiLock.isHeld()) wifiLock.release(); } catch (RuntimeException ignored) { }
        wifiLock = null;
        super.onDestroy();
    }
}
