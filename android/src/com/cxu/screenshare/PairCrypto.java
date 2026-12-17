package com.cxu.screenshare;

import java.nio.charset.StandardCharsets;
import java.security.GeneralSecurityException;
import java.security.SecureRandom;
import java.util.Arrays;
import java.util.Base64;
import java.util.LinkedHashMap;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

import javax.crypto.Cipher;
import javax.crypto.SecretKeyFactory;
import javax.crypto.spec.GCMParameterSpec;
import javax.crypto.spec.PBEKeySpec;
import javax.crypto.spec.SecretKeySpec;

/**
 * 配對碼 → 頻道名稱 / 金鑰，以及解開電腦發布的位置資訊 (SPEC §5 pairing)。
 * 只用標準 Java (不依賴 android.*)，桌機 JDK 也能編譯測試，結果必須和 pocketdesk/pairing.py 一致。
 */
final class PairCrypto {
    static final String ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
    static final int CODE_LEN = 16;
    static final int ITERATIONS = 200_000;
    static final byte[] SALT = "PocketDesk/pair/v2".getBytes(StandardCharsets.US_ASCII);
    static final byte[] AAD = "PocketDesk/v2".getBytes(StandardCharsets.US_ASCII);
    /** MQTT 交換訊息 (offer/answer) 專用 AAD，與位置資訊分開，不能互相冒用 */
    static final byte[] SIG_AAD = "PocketDesk/v2/sig".getBytes(StandardCharsets.US_ASCII);
    static final int MAX_LOC = 64 * 1024;     // 位置資訊密文上限 (解 base64 後)
    static final int MAX_SIG = 256 * 1024;    // 交換訊息上限 (base64 字串 / 明文)
    private static final SecureRandom RNG = new SecureRandom();

    static final long MAX_AGE_SEC = 30L * 24 * 3600;   // 位置資訊最多 30 天前
    static final long MAX_FUTURE_SEC = 24L * 3600;     // 時鐘誤差最多容許 1 天

    private PairCrypto() {
    }

    /** PBKDF2 推導結果：頻道名稱 + AES-256 金鑰 */
    static final class Keys {
        final String topic;
        private final byte[] key;

        Keys(String topic, byte[] key) {
            this.topic = topic;
            this.key = key;
        }

        byte[] key() {
            return key.clone();
        }
    }

    // 推導很慢 (20 萬次)，結果依配對碼快取；最多留 8 組
    private static final Map<String, Keys> CACHE = new LinkedHashMap<String, Keys>(16, 0.75f, true) {
        @Override
        protected boolean removeEldestEntry(Map.Entry<String, Keys> e) {
            return size() > 8;
        }
    };

    /** 只留 ASCII 英數字再轉大寫 (與 pairing.normalize 相同順序) */
    static String normalize(String code) {
        if (code == null) return "";
        StringBuilder sb = new StringBuilder();
        for (char ch : code.toCharArray()) {
            if ((ch >= 'A' && ch <= 'Z') || (ch >= 'a' && ch <= 'z') || (ch >= '0' && ch <= '9')) sb.append(ch);
        }
        return sb.toString().toUpperCase(Locale.ROOT);
    }

    static boolean isValid(String code) {
        String c = normalize(code);
        if (c.length() != CODE_LEN) return false;
        for (int i = 0; i < c.length(); i++) {
            if (ALPHABET.indexOf(c.charAt(i)) < 0) return false;
        }
        return true;
    }

    /** dk = PBKDF2-HMAC-SHA256(code, salt, 200k, 48)；topic = "pd-" + hex(dk[0:16])，key = dk[16:48] */
    static Keys derive(String code) throws GeneralSecurityException {
        String c = normalize(code);
        synchronized (CACHE) {
            Keys k = CACHE.get(c);
            if (k != null) return k;
        }
        PBEKeySpec spec = new PBEKeySpec(c.toCharArray(), SALT, ITERATIONS, 48 * 8);
        byte[] dk;
        try {
            dk = SecretKeyFactory.getInstance("PBKDF2WithHmacSHA256").generateSecret(spec).getEncoded();
        } finally {
            spec.clearPassword();
        }
        Keys k = new Keys("pd-" + hex(Arrays.copyOfRange(dk, 0, 16)), Arrays.copyOfRange(dk, 16, 48));
        Arrays.fill(dk, (byte) 0);
        synchronized (CACHE) {
            CACHE.put(c, k);
        }
        return k;
    }

    /** 位置資訊：s = base64(nonce12 || ciphertext+tag)；AES-256-GCM，AAD "PocketDesk/v2"。失敗丟例外。 */
    static String decrypt(byte[] key, String s) throws GeneralSecurityException {
        return decrypt(key, s, AAD, MAX_LOC);
    }

    /** 指定 AAD 解密 (交換訊息用 SIG_AAD)；上限 MAX_SIG。失敗丟例外。 */
    static String decrypt(byte[] key, String s, byte[] aad) throws GeneralSecurityException {
        return decrypt(key, s, aad, MAX_SIG);
    }

    private static String decrypt(byte[] key, String s, byte[] aad, int maxRaw) throws GeneralSecurityException {
        if (s == null || aad == null) throw new GeneralSecurityException("empty");
        byte[] all;
        try {
            all = Base64.getDecoder().decode(s.trim());
        } catch (IllegalArgumentException e) {
            throw new GeneralSecurityException("bad base64");
        }
        if (all.length < 12 + 16 || all.length > maxRaw) throw new GeneralSecurityException("bad length");
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.DECRYPT_MODE, new SecretKeySpec(key, "AES"),
                new GCMParameterSpec(128, Arrays.copyOfRange(all, 0, 12)));
        c.updateAAD(aad);
        byte[] plain = c.doFinal(all, 12, all.length - 12);
        return new String(plain, StandardCharsets.UTF_8);
    }

    /** base64(nonce12 || AES-256-GCM(json UTF-8, aad))；nonce 每次隨機 (與 pairing.sig_encrypt 相容) */
    static String encrypt(byte[] key, String json, byte[] aad) throws GeneralSecurityException {
        if (json == null || aad == null) throw new GeneralSecurityException("empty");
        byte[] nonce = new byte[12];
        RNG.nextBytes(nonce);
        Cipher c = Cipher.getInstance("AES/GCM/NoPadding");
        c.init(Cipher.ENCRYPT_MODE, new SecretKeySpec(key, "AES"), new GCMParameterSpec(128, nonce));
        c.updateAAD(aad);
        byte[] ct = c.doFinal(json.getBytes(StandardCharsets.UTF_8));
        byte[] out = new byte[12 + ct.length];
        System.arraycopy(nonce, 0, out, 0, 12);
        System.arraycopy(ct, 0, out, 12, ct.length);
        return Base64.getEncoder().encodeToString(out);
    }

    // ------------------------------------------------------------ 位置資訊欄位檢查 (審查 #9)

    private static final Pattern LAN = Pattern.compile("^https://(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3})\\.(\\d{1,3}):(\\d{1,5})/?$");
    private static final Pattern TUNNEL = Pattern.compile(
            "^https://([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)\\.trycloudflare\\.com(?::443)?/?$", Pattern.CASE_INSENSITIVE);
    private static final Pattern FP = Pattern.compile("^[0-9a-fA-F]{64}$");
    private static final Pattern KEY = Pattern.compile("^[A-Za-z0-9_-]{16,128}$");

    /** 區網網址必須是 https://<私有 IPv4>:<port>，不含路徑；回傳正規化後的 origin，不合格回 null */
    static String lanOrigin(String url) {
        if (url == null) return null;
        Matcher m = LAN.matcher(url.trim());
        if (!m.matches()) return null;
        int[] o = new int[4];
        for (int i = 0; i < 4; i++) {
            String part = m.group(i + 1);
            if (part.length() > 1 && part.charAt(0) == '0') return null;  // 不收 010 這種寫法
            o[i] = Integer.parseInt(part);
            if (o[i] > 255) return null;
        }
        int port = Integer.parseInt(m.group(5));
        if (port < 1 || port > 65535 || m.group(5).charAt(0) == '0') return null;
        if (!isPrivate(o)) return null;
        return "https://" + o[0] + "." + o[1] + "." + o[2] + "." + o[3] + ":" + port;
    }

    /** 10/8、172.16/12、192.168/16 */
    static boolean isPrivate(int[] o) {
        return o[0] == 10
                || (o[0] == 172 && o[1] >= 16 && o[1] <= 31)
                || (o[0] == 192 && o[1] == 168);
    }

    /** 外網通道必須是 https://<子網域>.trycloudflare.com；回傳正規化後的 origin，不合格回 null */
    static String tunnelOrigin(String url) {
        if (url == null) return null;
        Matcher m = TUNNEL.matcher(url.trim());
        if (!m.matches()) return null;
        return "https://" + m.group(1).toLowerCase(Locale.ROOT) + ".trycloudflare.com";
    }

    static boolean isFp(String fp) {
        return fp != null && FP.matcher(fp).matches();
    }

    static boolean isKey(String key) {
        return key != null && KEY.matcher(key).matches();
    }

    // ------------------------------------------------------------ ICE 伺服器 (位置資訊 "ice")

    static final int MAX_ICE = 4;          // 最多 4 組
    static final int MAX_ICE_URLS = 8;     // 每組最多 8 個網址
    static final int MAX_ICE_STR = 512;    // 網址 / username / credential 長度上限

    /** stun: / turn: / turns: 開頭，最多 512 字 */
    static boolean isIceUrl(String u) {
        if (u == null || u.isEmpty() || u.length() > MAX_ICE_STR) return false;
        return u.startsWith("stun:") || u.startsWith("turn:") || u.startsWith("turns:");
    }

    /** username / credential：字串，最多 512 字 */
    static boolean isIceStr(String s) {
        return s != null && s.length() <= MAX_ICE_STR;
    }

    /** ts (秒) 不超過 30 天前、不晚於現在 1 天以上 */
    static boolean tsOk(long ts, long nowSec) {
        return ts > 0 && nowSec - ts <= MAX_AGE_SEC && ts - nowSec <= MAX_FUTURE_SEC;
    }

    /** 電腦名稱：去掉控制字元，最多 64 字 */
    static String cleanName(String name) {
        if (name == null) return "";
        StringBuilder sb = new StringBuilder();
        name.codePoints().filter(cp -> !Character.isISOControl(cp) && cp != 0x2028 && cp != 0x2029)
                .limit(64).forEach(sb::appendCodePoint);
        return sb.toString().trim();
    }

    static String hex(byte[] b) {
        StringBuilder sb = new StringBuilder(b.length * 2);
        for (byte x : b) {
            sb.append(Character.forDigit((x >> 4) & 0xf, 16)).append(Character.forDigit(x & 0xf, 16));
        }
        return sb.toString();
    }

    static byte[] unhex(String s) {
        int n = s.length() / 2;
        byte[] out = new byte[n];
        for (int i = 0; i < n; i++) {
            out[i] = (byte) Integer.parseInt(s.substring(2 * i, 2 * i + 2), 16);
        }
        return out;
    }
}
