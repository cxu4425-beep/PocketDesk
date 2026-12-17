package com.cxu.screenshare;

import android.accessibilityservice.AccessibilityService;
import android.accessibilityservice.GestureDescription;
import android.content.Intent;
import android.graphics.Path;
import android.os.Build;
import android.os.Bundle;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;

import org.json.JSONArray;

/**
 * 無障礙服務：讓電腦可以點擊、滑動、按返回/主畫面、輸入文字。
 * 使用者必須自己到「設定 → 無障礙」開啟 (Android 規定，App 無法代為開啟)。
 * 只有在使用者主動分享手機畫面 (ShareService 執行中) 時才會執行指令。
 */
public class ControlService extends AccessibilityService {
    static volatile ControlService instance;

    private static final int MAX_POINTS = 200;
    private static final int MAX_TEXT = 500;

    @Override
    protected void onServiceConnected() {
        instance = this;
    }

    @Override
    public boolean onUnbind(Intent intent) {
        instance = null;
        return super.onUnbind(intent);
    }

    @Override
    public void onDestroy() {
        instance = null;
        super.onDestroy();
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
    }

    @Override
    public void onInterrupt() {
    }

    static boolean enabled() {
        return instance != null;
    }

    /** 沒在分享就不接受任何控制 */
    private static ControlService active() {
        return ShareService.running ? instance : null;
    }

    private static boolean finite(double v) {
        return !Double.isNaN(v) && !Double.isInfinite(v);
    }

    private static float clamp(double v, int max) {
        return (float) Math.min(Math.max(v, 0), Math.max(max - 1, 0));
    }

    /** pts: [[x, y, 毫秒], ...]，x/y 是 0~1 的比例。短按 = 點擊、按住不動 = 長按、有移動 = 滑動/拖曳。 */
    static void gesture(JSONArray pts, int w, int h) {
        ControlService s = active();
        if (s == null || pts == null || pts.length() == 0 || w <= 0 || h <= 0) return;
        Path path = new Path();
        float dist = 0, px = 0, py = 0;
        long dur = 0;
        int n = 0;
        for (int i = 0; i < pts.length() && n < MAX_POINTS; i++) {
            JSONArray p = pts.optJSONArray(i);
            if (p == null) continue;
            double nx = p.optDouble(0), ny = p.optDouble(1);
            if (!finite(nx) || !finite(ny)) continue;
            float x = clamp(nx * w, w), y = clamp(ny * h, h);
            if (n == 0) path.moveTo(x, y);
            else {
                path.lineTo(x, y);
                dist += (float) Math.hypot(x - px, y - py);
            }
            px = x;
            py = y;
            long t = p.optLong(2, dur);
            if (t >= 0 && t <= 600_000) dur = t;
            n++;
        }
        if (n == 0) return;
        long d;
        if (dist < 20) d = dur < 450 ? 40 : Math.min(Math.max(dur, 600), 3000);
        else d = Math.min(Math.max(dur, 60), 5000);
        dispatch(s, path, d);
    }

    /** 滑鼠滾輪 → 在該位置上下滑動 */
    static void scroll(double nx, double ny, int dy, int w, int h) {
        ControlService s = active();
        if (s == null || dy == 0 || w <= 0 || h <= 0 || !finite(nx) || !finite(ny)) return;
        float x = clamp(nx * w, w), y = clamp(ny * h, h);
        float dist = h * 0.25f * Math.signum(dy);
        float y2 = (float) Math.min(Math.max(y - dist, h * 0.05), h * 0.95);
        Path p = new Path();
        p.moveTo(x, y);
        p.lineTo(x, y2);
        dispatch(s, p, 200);
    }

    private static void dispatch(ControlService s, Path p, long ms) {
        long d = Math.min(Math.max(ms, 1), GestureDescription.getMaxGestureDuration());
        try {
            GestureDescription g = new GestureDescription.Builder()
                    .addStroke(new GestureDescription.StrokeDescription(p, 0, d)).build();
            s.dispatchGesture(g, null, null);
        } catch (RuntimeException ignored) {  // 路徑不合法等：略過這次手勢
        }
    }

    static void global(String name) {
        ControlService s = active();
        if (s == null || name == null) return;
        switch (name) {
            case "back": s.performGlobalAction(GLOBAL_ACTION_BACK); break;
            case "home": s.performGlobalAction(GLOBAL_ACTION_HOME); break;
            case "recents": s.performGlobalAction(GLOBAL_ACTION_RECENTS); break;
            case "notifications": s.performGlobalAction(GLOBAL_ACTION_NOTIFICATIONS); break;
            default: break;
        }
    }

    private static AccessibilityNodeInfo focusedInput() {
        ControlService s = active();
        if (s == null) return null;
        AccessibilityNodeInfo root = s.getRootInActiveWindow();
        if (root == null) return null;
        AccessibilityNodeInfo f = root.findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
        return f != null && f.isEditable() ? f : null;
    }

    private static String currentText(AccessibilityNodeInfo f) {
        CharSequence cur = f.getText();
        if (cur == null || f.isShowingHintText()) return "";
        return cur.toString();
    }

    private static void setText(AccessibilityNodeInfo f, String text) {
        Bundle b = new Bundle();
        b.putCharSequence(AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE, text);
        f.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, b);
        Bundle sel = new Bundle();  // 游標移到最後
        sel.putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_START_INT, text.length());
        sel.putInt(AccessibilityNodeInfo.ACTION_ARGUMENT_SELECTION_END_INT, text.length());
        f.performAction(AccessibilityNodeInfo.ACTION_SET_SELECTION, sel);
    }

    /** 在目前選取的輸入框最後面加上文字 (最多 500 字) */
    static void typeText(String text) {
        if (text == null || text.isEmpty()) return;
        if (text.codePointCount(0, text.length()) > MAX_TEXT) {
            text = text.substring(0, text.offsetByCodePoints(0, MAX_TEXT));
        }
        AccessibilityNodeInfo f = focusedInput();
        if (f != null) setText(f, currentText(f) + text);
    }

    static void key(String k) {
        AccessibilityNodeInfo f = focusedInput();
        if (f == null) return;
        if ("Backspace".equals(k)) {
            String cur = currentText(f);
            if (!cur.isEmpty()) setText(f, cur.substring(0, cur.offsetByCodePoints(cur.length(), -1)));
        } else if ("Enter".equals(k)) {
            if (Build.VERSION.SDK_INT >= 30) {
                f.performAction(AccessibilityNodeInfo.AccessibilityAction.ACTION_IME_ENTER.getId());
            } else {
                setText(f, currentText(f) + "\n");
            }
        }
    }
}
