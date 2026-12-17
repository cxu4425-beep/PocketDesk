package com.cxu.screenshare;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.Socket;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import java.security.cert.CertificateException;
import java.security.cert.X509Certificate;
import java.util.regex.Pattern;

import javax.net.ssl.HostnameVerifier;
import javax.net.ssl.HttpsURLConnection;
import javax.net.ssl.SSLContext;
import javax.net.ssl.SSLEngine;
import javax.net.ssl.SSLSocketFactory;
import javax.net.ssl.TrustManager;
import javax.net.ssl.X509ExtendedTrustManager;

/**
 * 區網自簽憑證的釘選 (pin)：只認「伺服器憑證 DER 的 SHA-256 = 位置資訊裡的 fp」，不靠 CA。
 * 只用標準 Java，桌機 JDK 也能測試。
 */
final class Pinning {
    private static final Pattern PING_OK = Pattern.compile("\"app\"\\s*:\\s*\"PocketDesk\"");

    private Pinning() {
    }

    static byte[] sha256(byte[] data) {
        try {
            return MessageDigest.getInstance("SHA-256").digest(data);
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    /** 憑證 DER 的 SHA-256 是否等於 fp (64 hex)；常數時間比較 */
    static boolean matches(byte[] certDer, String fp) {
        if (certDer == null || !PairCrypto.isFp(fp)) return false;
        return MessageDigest.isEqual(sha256(certDer), PairCrypto.unhex(fp.toLowerCase()));
    }

    /** 只信任指定指紋的 TrustManager (Extended 版，避免 JDK/Conscrypt 再套一層 CA/主機名稱檢查) */
    static final class PinTrustManager extends X509ExtendedTrustManager {
        private final String fp;

        PinTrustManager(String fp) {
            this.fp = fp;
        }

        private void check(X509Certificate[] chain) throws CertificateException {
            if (chain == null || chain.length == 0) throw new CertificateException("no certificate");
            if (!matches(chain[0].getEncoded(), fp)) throw new CertificateException("憑證指紋不符");
        }

        @Override
        public void checkServerTrusted(X509Certificate[] chain, String authType) throws CertificateException {
            check(chain);
        }

        @Override
        public void checkServerTrusted(X509Certificate[] chain, String authType, Socket s) throws CertificateException {
            check(chain);
        }

        @Override
        public void checkServerTrusted(X509Certificate[] chain, String authType, SSLEngine e) throws CertificateException {
            check(chain);
        }

        @Override
        public void checkClientTrusted(X509Certificate[] chain, String authType) throws CertificateException {
            throw new CertificateException("client auth not supported");
        }

        @Override
        public void checkClientTrusted(X509Certificate[] chain, String authType, Socket s) throws CertificateException {
            throw new CertificateException("client auth not supported");
        }

        @Override
        public void checkClientTrusted(X509Certificate[] chain, String authType, SSLEngine e) throws CertificateException {
            throw new CertificateException("client auth not supported");
        }

        @Override
        public X509Certificate[] getAcceptedIssuers() {
            return new X509Certificate[0];
        }
    }

    static SSLSocketFactory pinnedFactory(String fp) {
        if (!PairCrypto.isFp(fp)) throw new IllegalArgumentException("bad fingerprint");
        try {
            SSLContext ctx = SSLContext.getInstance("TLS");
            ctx.init(null, new TrustManager[]{new PinTrustManager(fp)}, new SecureRandom());
            return ctx.getSocketFactory();
        } catch (Exception e) {
            throw new IllegalStateException(e);
        }
    }

    /** 釘選時憑證已確認身分；主機名稱只要等於網址裡的那個 IP 即可 */
    static HostnameVerifier sameHost(String expectedHost) {
        return (hostname, session) -> hostname != null && hostname.equalsIgnoreCase(expectedHost);
    }

    /**
     * GET {base}/ping，回 200 且 JSON 的 app 為 "PocketDesk" 才算成功。
     * fp 有值 → 釘選該指紋；fp 為空 → 系統 CA + 主機名稱驗證 (外網通道)。不跟隨轉址。
     */
    static boolean probe(String base, String fp, int timeoutMs) {
        HttpURLConnection c = null;
        try {
            URL u = new URL(base + "/ping");
            if (!"https".equals(u.getProtocol())) return false;
            c = (HttpURLConnection) u.openConnection();
            if (!(c instanceof HttpsURLConnection)) return false;
            HttpsURLConnection h = (HttpsURLConnection) c;
            if (fp != null && !fp.isEmpty()) {
                h.setSSLSocketFactory(pinnedFactory(fp));
                h.setHostnameVerifier(sameHost(u.getHost()));
            }
            h.setInstanceFollowRedirects(false);
            h.setUseCaches(false);
            h.setConnectTimeout(timeoutMs);
            h.setReadTimeout(timeoutMs);
            h.setRequestProperty("Accept", "application/json");
            h.setRequestProperty("Connection", "close");
            if (h.getResponseCode() != 200) return false;
            try (InputStream in = h.getInputStream()) {
                ByteArrayOutputStream b = new ByteArrayOutputStream();
                byte[] buf = new byte[1024];
                int n;
                while ((n = in.read(buf)) > 0) {
                    b.write(buf, 0, n);
                    if (b.size() > 4096) return false;
                }
                return PING_OK.matcher(new String(b.toByteArray(), StandardCharsets.UTF_8)).find();
            }
        } catch (Exception e) {
            return false;
        } finally {
            if (c != null) c.disconnect();
        }
    }
}
