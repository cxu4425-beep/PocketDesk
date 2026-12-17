package com.cxu.screenshare;

import android.annotation.TargetApi;
import android.media.AudioAttributes;
import android.media.AudioFormat;
import android.media.AudioPlaybackCaptureConfiguration;
import android.media.AudioRecord;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.media.projection.MediaProjection;
import android.os.Build;
import android.os.Process;

import java.nio.ByteBuffer;

/**
 * v2.4：分享手機播放的聲音 (Android 10+ 的 AudioPlaybackCapture，沿用螢幕分享的 MediaProjection)。
 * AudioRecord 48kHz 立體聲 → MediaCodec Opus (沒有就 AAC-LC) → Sink。
 * 只有媒體 / 遊戲 / 未知用途的聲音錄得到；App 自己禁止被錄 (例如通話、部分串流平台) 的聲音系統不給。
 */
final class AudioCapture {
    interface Sink {
        /** 編碼器確定後呼叫一次：codec = "opus" | "aac"；config = AAC 的 AudioSpecificConfig (Opus 為 null) */
        void onFormat(String codec, byte[] config);

        void onPacket(byte[] data, long ptsUs);

        /** 擷取失敗 / 被拒：state = "denied" | "error" */
        void onError(String state, String message);
    }

    static final int RATE = 48000;
    private static final int CHANNELS = 2;
    private static final int CHUNK = RATE / 50 * CHANNELS * 2;  // 20ms 的 PCM16 位元組數

    private final MediaProjection projection;
    private final Sink sink;
    private Thread thread;
    private volatile boolean running;

    AudioCapture(MediaProjection projection, Sink sink) {
        this.projection = projection;
        this.sink = sink;
    }

    static boolean supported() {
        return Build.VERSION.SDK_INT >= 29;
    }

    synchronized void start() {
        if (running || !supported()) return;
        running = true;
        thread = new Thread(this::run, "audio");
        thread.start();
    }

    synchronized void stop() {
        running = false;
        Thread t = thread;
        thread = null;
        if (t != null) t.interrupt();
    }

    boolean isRunning() {
        return running;
    }

    @TargetApi(29)
    private void run() {
        try {
            Process.setThreadPriority(Process.THREAD_PRIORITY_URGENT_AUDIO);
        } catch (Throwable ignored) {
        }
        AudioRecord rec = null;
        MediaCodec enc = null;
        try {
            AudioPlaybackCaptureConfiguration cfg = new AudioPlaybackCaptureConfiguration.Builder(projection)
                    .addMatchingUsage(AudioAttributes.USAGE_MEDIA)
                    .addMatchingUsage(AudioAttributes.USAGE_GAME)
                    .addMatchingUsage(AudioAttributes.USAGE_UNKNOWN)
                    .build();
            AudioFormat fmt = new AudioFormat.Builder()
                    .setEncoding(AudioFormat.ENCODING_PCM_16BIT)
                    .setSampleRate(RATE)
                    .setChannelMask(AudioFormat.CHANNEL_IN_STEREO)
                    .build();
            int min = AudioRecord.getMinBufferSize(RATE, AudioFormat.CHANNEL_IN_STEREO, AudioFormat.ENCODING_PCM_16BIT);
            rec = new AudioRecord.Builder()
                    .setAudioFormat(fmt)
                    .setBufferSizeInBytes(Math.max(min, CHUNK * 4))
                    .setAudioPlaybackCaptureConfig(cfg)
                    .build();
            if (rec.getState() != AudioRecord.STATE_INITIALIZED) throw new IllegalStateException("AudioRecord 初始化失敗");
            String codec = "opus";
            try {
                enc = openEncoder(MediaFormat.MIMETYPE_AUDIO_OPUS, 96_000);
            } catch (Exception e) {
                codec = "aac";
                enc = openEncoder(MediaFormat.MIMETYPE_AUDIO_AAC, 128_000);
            }
            rec.startRecording();
            loop(rec, enc, codec);
        } catch (SecurityException e) {
            sink.onError("denied", "沒有錄音權限");
        } catch (Throwable e) {
            if (running) sink.onError("error", e.getMessage() != null ? e.getMessage() : e.getClass().getSimpleName());
        } finally {
            running = false;
            if (rec != null) {
                try { rec.stop(); } catch (Throwable ignored) { }
                try { rec.release(); } catch (Throwable ignored) { }
            }
            if (enc != null) {
                try { enc.stop(); } catch (Throwable ignored) { }
                try { enc.release(); } catch (Throwable ignored) { }
            }
        }
    }

    private static MediaCodec openEncoder(String mime, int bitrate) throws Exception {
        MediaFormat f = MediaFormat.createAudioFormat(mime, RATE, CHANNELS);
        f.setInteger(MediaFormat.KEY_BIT_RATE, bitrate);
        f.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, CHUNK * 2);
        if (MediaFormat.MIMETYPE_AUDIO_AAC.equals(mime)) {
            f.setInteger(MediaFormat.KEY_AAC_PROFILE, MediaCodecInfo.CodecProfileLevel.AACObjectLC);
        }
        MediaCodec c = MediaCodec.createEncoderByType(mime);
        try {
            c.configure(f, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
            c.start();
        } catch (Exception e) {
            c.release();
            throw e;
        }
        return c;
    }

    private void loop(AudioRecord rec, MediaCodec enc, String codec) {
        byte[] pcm = new byte[CHUNK];
        MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
        long samples = 0;
        boolean announced = false;
        while (running && !Thread.currentThread().isInterrupted()) {
            int n = 0;
            while (n < CHUNK && running) {
                int r = rec.read(pcm, n, CHUNK - n);
                if (r < 0) throw new IllegalStateException("AudioRecord.read " + r);
                n += r;
            }
            if (!running) break;
            int in = enc.dequeueInputBuffer(10_000);
            if (in >= 0) {
                ByteBuffer b = enc.getInputBuffer(in);
                if (b != null) {
                    b.clear();
                    int len = Math.min(n, b.remaining());
                    b.put(pcm, 0, len);
                    enc.queueInputBuffer(in, 0, len, samples * 1_000_000L / RATE, 0);
                }
                samples += n / (CHANNELS * 2);
            }
            int out;
            while ((out = enc.dequeueOutputBuffer(info, 0)) >= 0) {
                ByteBuffer ob = enc.getOutputBuffer(out);
                if (ob != null && info.size > 0) {
                    byte[] data = new byte[info.size];
                    ob.position(info.offset);
                    ob.get(data);
                    if ((info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0) {
                        if (!announced) {
                            announced = true;
                            sink.onFormat(codec, "aac".equals(codec) ? data : null);
                        }
                    } else {
                        if (!announced) {  // 有些 Opus 編碼器不送設定格
                            announced = true;
                            sink.onFormat(codec, null);
                        }
                        sink.onPacket(data, info.presentationTimeUs);
                    }
                }
                enc.releaseOutputBuffer(out, false);
            }
        }
    }
}
