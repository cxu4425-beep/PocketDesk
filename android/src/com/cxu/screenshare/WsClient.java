package com.cxu.screenshare;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.ByteArrayOutputStream;
import java.io.DataInputStream;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.util.Base64;
import java.util.Locale;
import java.util.concurrent.locks.ReentrantLock;

import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLSocket;
import javax.net.ssl.SSLSocketFactory;

/** 極簡 WebSocket 客戶端 (ws:// 與 wss://)，不需要任何外部函式庫。只用標準 Java。 */
class WsClient {
    private static final String GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
    private static final int MAX_LINE = 8192, MAX_HEADERS = 100;

    /** 握手被電腦拒絕 (401 金鑰錯誤 / 403 被中斷 / 429 失敗太多次)：不要再自動重試 */
    static class Rejected extends IOException {
        final int code;

        Rejected(int code, String msg) {
            super(msg);
            this.code = code;
        }
    }

    private volatile Socket sock, raw;
    private DataInputStream in;
    private OutputStream out;
    private final SecureRandom rnd = new SecureRandom();
    private boolean skipBinary;
    private int sendBuffer;  // SO_SNDBUF (0 = 系統預設)
    // 送出鎖：影像送出卡住時，收到 ping 不能跟著卡住 (改成稍後補送 pong)
    private final ReentrantLock writeLock = new ReentrantLock();
    private volatile byte[] pendingPong;
    private volatile long writeStart;  // 目前這次寫入開始的時間 (0 = 沒在寫)
    private volatile boolean closed;

    /** 連線前設定系統送出緩衝大小：不讓系統緩衝藏住網路延遲 (推流用) */
    void setSendBuffer(int bytes) {
        sendBuffer = bytes;
    }

    void connect(String url, int timeoutMs) throws IOException {
        connect(url, timeoutMs, null);
    }

    /** fp 有值 (區網)：以憑證指紋釘選；fp 為空 (外網通道)：系統 CA + 主機名稱驗證 */
    void connect(String url, int timeoutMs, String fp) throws IOException {
        URI u = URI.create(url);
        boolean tls = "wss".equals(u.getScheme());
        if (!tls && !"ws".equals(u.getScheme())) throw new IOException("不支援的網址");
        String host = u.getHost();
        if (host == null) throw new IOException("網址缺少主機");
        int port = u.getPort() != -1 ? u.getPort() : (tls ? 443 : 80);
        boolean pinned = fp != null && !fp.isEmpty();
        if (pinned && !PairCrypto.isFp(fp)) throw new IOException("憑證指紋格式錯誤");

        Socket raw = new Socket();
        this.raw = raw;
        try {
            if (sendBuffer > 0) raw.setSendBufferSize(sendBuffer);  // 必須在 connect 前設定
            raw.connect(new InetSocketAddress(host, port), timeoutMs);
            raw.setTcpNoDelay(true);
            raw.setSoTimeout(timeoutMs);
            if (tls) {
                SSLSocketFactory f = pinned ? Pinning.pinnedFactory(fp) : (SSLSocketFactory) SSLSocketFactory.getDefault();
                SSLSocket s = (SSLSocket) f.createSocket(raw, host, port, true);
                s.startHandshake();  // 釘選時指紋不符會在這裡丟例外
                if (!pinned && !HttpsURLConnection.getDefaultHostnameVerifier().verify(host, s.getSession())) {
                    s.close();
                    throw new IOException("憑證與網址不符");
                }
                sock = s;
            } else {
                sock = raw;
            }
            in = new DataInputStream(new BufferedInputStream(sock.getInputStream()));
            out = new BufferedOutputStream(sock.getOutputStream(), 64 * 1024);

            byte[] k = new byte[16];
            rnd.nextBytes(k);
            String wsKey = Base64.getEncoder().encodeToString(k);
            String path = (u.getRawPath() == null || u.getRawPath().isEmpty() ? "/" : u.getRawPath())
                    + (u.getRawQuery() != null ? "?" + u.getRawQuery() : "");
            String req = "GET " + path + " HTTP/1.1\r\n"
                    + "Host: " + host + (u.getPort() != -1 ? ":" + port : "") + "\r\n"
                    + "Upgrade: websocket\r\nConnection: Upgrade\r\n"
                    + "Sec-WebSocket-Key: " + wsKey + "\r\n"
                    + "Sec-WebSocket-Version: 13\r\nUser-Agent: PocketDeskApp/2.3.0\r\n\r\n";
            out.write(req.getBytes(StandardCharsets.UTF_8));
            out.flush();

            String status = readLine();
            if (status == null) throw new IOException("連線中斷");
            int code = statusCode(status);
            String accept = null;
            for (int i = 0; ; i++) {
                if (i > MAX_HEADERS) throw new IOException("回應標頭太多");
                String line = readLine();
                if (line == null) throw new IOException("連線中斷");
                if (line.isEmpty()) break;
                int colon = line.indexOf(':');
                if (colon > 0 && line.substring(0, colon).trim().equalsIgnoreCase("Sec-WebSocket-Accept")) {
                    accept = line.substring(colon + 1).trim();
                }
            }
            if (code == 401 || code == 403 || code == 429) throw new Rejected(code, "電腦拒絕連線 (" + code + ")");
            if (code != 101) throw new IOException("連線被拒絕: " + status);
            if (!expectedAccept(wsKey).equals(accept)) throw new IOException("WebSocket 握手驗證失敗");
            sock.setSoTimeout(45000);  // 電腦每 20 秒會送 ping，太久沒資料就當作斷線
        } catch (IOException | RuntimeException e) {
            close();
            try { raw.close(); } catch (IOException ignored) { }
            throw e instanceof IOException ? (IOException) e : new IOException(e.getMessage(), e);
        }
    }

    static int statusCode(String statusLine) {
        String[] parts = statusLine.split(" ");
        if (parts.length < 2 || !parts[0].toUpperCase(Locale.ROOT).startsWith("HTTP/")) return -1;
        try {
            return Integer.parseInt(parts[1]);
        } catch (NumberFormatException e) {
            return -1;
        }
    }

    static String expectedAccept(String wsKey) {
        try {
            byte[] d = MessageDigest.getInstance("SHA-1").digest((wsKey + GUID).getBytes(StandardCharsets.US_ASCII));
            return Base64.getEncoder().encodeToString(d);
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    private String readLine() throws IOException {
        ByteArrayOutputStream b = new ByteArrayOutputStream();
        int c;
        while ((c = in.read()) != -1) {
            if (c == '\n') break;
            if (c != '\r') b.write(c);
            if (b.size() > MAX_LINE) throw new IOException("回應標頭太長");
        }
        if (c == -1 && b.size() == 0) return null;
        return new String(b.toByteArray(), StandardCharsets.UTF_8);
    }

    void sendBinary(byte[] data) throws IOException {
        send(2, data);
    }

    void sendText(String s) throws IOException {
        send(1, s.getBytes(StandardCharsets.UTF_8));
    }

    private void send(int opcode, byte[] data) throws IOException {
        writeLock.lock();
        try {
            writeStart = Math.max(1, System.currentTimeMillis());
            writeFrame(opcode, data);
            byte[] pong = pendingPong;  // 之前來不及回的 pong 補送
            if (pong != null) {
                pendingPong = null;
                writeFrame(10, pong);
            }
        } finally {
            writeStart = 0;
            writeLock.unlock();
        }
        // 放鎖前後剛好收到 ping (上面檢查時還沒有)：補送，不然 pong 會遺失、電腦以為斷線
        if (pendingPong != null && writeLock.tryLock()) {
            try {
                byte[] pong = pendingPong;
                if (pong != null) {
                    pendingPong = null;
                    writeStart = Math.max(1, System.currentTimeMillis());
                    writeFrame(10, pong);
                }
            } finally {
                writeStart = 0;
                writeLock.unlock();
            }
        }
    }

    /** 控制訊框 (pong/close)：送出鎖被卡住就不等，pong 留給送出端送完這格後補送 */
    private void sendControl(int opcode, byte[] data) throws IOException {
        if (!writeLock.tryLock()) {
            if (opcode != 10) return;
            pendingPong = data;
            if (!writeLock.tryLock()) return;  // 送出端放鎖後會看到 pendingPong 並補送
            if (pendingPong == null) {  // 送出端已經補送了
                writeLock.unlock();
                return;
            }
        }
        try {
            writeStart = Math.max(1, System.currentTimeMillis());
            pendingPong = null;
            writeFrame(opcode, data);
        } finally {
            writeStart = 0;
            writeLock.unlock();
        }
    }

    /** 目前這次寫入已經卡住多久 (毫秒)；沒在寫回 0。給外部看門狗判斷連線是否已經塞死 */
    long writeStuckMs() {
        long t = writeStart;
        return t == 0 ? 0 : System.currentTimeMillis() - t;
    }

    boolean isClosed() {
        return closed;
    }

    private void writeFrame(int opcode, byte[] data) throws IOException {
        OutputStream o = out;
        if (o == null) throw new IOException("尚未連線");
        int len = data.length;
        byte[] head = new byte[14];
        int h = 0;
        head[h++] = (byte) (0x80 | opcode);
        if (len < 126) {
            head[h++] = (byte) (0x80 | len);
        } else if (len < 65536) {
            head[h++] = (byte) (0x80 | 126);
            head[h++] = (byte) (len >> 8);
            head[h++] = (byte) len;
        } else {
            head[h++] = (byte) (0x80 | 127);
            for (int i = 7; i >= 0; i--) head[h++] = (byte) ((long) len >> (8 * i));
        }
        byte[] mask = new byte[4];
        rnd.nextBytes(mask);
        System.arraycopy(mask, 0, head, h, 4);
        h += 4;
        o.write(head, 0, h);
        byte[] masked = new byte[len];  // 客戶端送出的資料必須加遮罩 (協定規定)
        for (int i = 0; i < len; i++) masked[i] = (byte) (data[i] ^ mask[i & 3]);
        o.write(masked);
        o.flush();
    }

    /** 讀下一則文字訊息；連線關閉時回傳 null。二進位訊息略過，ping 自動回 pong。 */
    String readText() throws IOException {
        ByteArrayOutputStream partial = new ByteArrayOutputStream();
        while (true) {
            int b0 = in.read();
            if (b0 < 0) return null;
            int b1 = in.readUnsignedByte();
            boolean fin = (b0 & 0x80) != 0;
            int op = b0 & 0x0f;
            long len = b1 & 0x7f;
            if (len == 126) len = in.readUnsignedShort();
            else if (len == 127) len = in.readLong();
            if (len < 0 || len > 16 * 1024 * 1024) throw new IOException("訊息長度不正確");
            if (op >= 8 && len > 125) throw new IOException("控制訊框太大");
            byte[] mask = null;
            if ((b1 & 0x80) != 0) {
                mask = new byte[4];
                in.readFully(mask);
            }
            byte[] payload = new byte[(int) len];
            in.readFully(payload);
            if (mask != null) for (int i = 0; i < payload.length; i++) payload[i] ^= mask[i & 3];

            if (op == 2) skipBinary = !fin;
            else if (op == 0 && skipBinary) {  // 二進位訊息的延續：略過
                if (fin) skipBinary = false;
                continue;
            }
            switch (op) {
                case 0:  // 延續
                case 1:  // 文字
                    if (partial.size() + payload.length > 16 * 1024 * 1024) throw new IOException("訊息太大");
                    partial.write(payload);
                    if (fin) return new String(partial.toByteArray(), StandardCharsets.UTF_8);
                    break;
                case 8:  // 關閉
                    try { sendControl(8, new byte[0]); } catch (IOException ignored) { }
                    return null;
                case 9:  // ping
                    sendControl(10, payload);
                    break;
                default:
                    break;
            }
        }
    }

    /** 可從其他執行緒呼叫：先關底層 socket，讓卡在寫入/讀取的執行緒立刻丟例外 */
    void close() {
        closed = true;
        Socket r = raw, s = sock;
        try {
            if (r != null) r.close();
        } catch (IOException ignored) {
        }
        try {
            if (s != null && s != r) s.close();
        } catch (IOException ignored) {
        }
    }
}
