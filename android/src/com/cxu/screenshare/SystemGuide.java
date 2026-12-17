package com.cxu.screenshare;

import android.content.ActivityNotFoundException;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.provider.Settings;

import java.util.Locale;

/**
 * 系統設定引導：偵測無障礙服務是否在系統設定裡開著、一鍵打開對應的設定頁，
 * 以及小米 / HyperOS 專用的「自啟動」「省電策略」頁 (各家 ROM 不一定有，全部失敗就退回 App 資訊頁)。
 */
final class SystemGuide {
    private SystemGuide() {
    }

    static ComponentName controlComponent(Context ctx) {
        return new ComponentName(ctx, ControlService.class);
    }

    /** 系統設定的「已啟用無障礙服務」清單裡有沒有本 App 的 ControlService (App 被強制停止時系統會把它移除) */
    static boolean accessibilityOn(Context ctx) {
        try {
            String list = Settings.Secure.getString(ctx.getContentResolver(),
                    Settings.Secure.ENABLED_ACCESSIBILITY_SERVICES);
            if (list == null || list.isEmpty()) return false;
            ComponentName me = controlComponent(ctx);
            for (String item : list.split(":")) {
                ComponentName c = ComponentName.unflattenFromString(item.trim());
                if (me.equals(c)) return true;
            }
        } catch (RuntimeException ignored) {
        }
        return false;
    }

    /** 小米 / Redmi / POCO (MIUI、HyperOS) */
    static boolean isXiaomi() {
        String m = (Build.MANUFACTURER + " " + Build.BRAND).toLowerCase(Locale.ROOT);
        return m.contains("xiaomi") || m.contains("redmi") || m.contains("poco");
    }

    /** 依序嘗試，第一個能開的就用；全部失敗回 false */
    private static boolean tryStart(Context ctx, Intent... intents) {
        for (Intent i : intents) {
            if (i == null) continue;
            try {
                if (!(ctx instanceof android.app.Activity)) i.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                ctx.startActivity(i);
                return true;
            } catch (ActivityNotFoundException | SecurityException ignored) {
            } catch (RuntimeException ignored) {  // 部分 ROM 會丟其他例外
            }
        }
        return false;
    }

    private static Intent appDetails(Context ctx) {
        return new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS,
                Uri.fromParts("package", ctx.getPackageName(), null));
    }

    /** 直接打開本 App 的無障礙設定項目；不支援就打開無障礙設定頁並捲到本 App */
    static boolean openAccessibility(Context ctx) {
        String flat = controlComponent(ctx).flattenToString();
        Intent details = null;
        if (Build.VERSION.SDK_INT >= 33) {
            details = new Intent("android.settings.ACCESSIBILITY_DETAILS_SETTINGS")
                    .putExtra(Intent.EXTRA_COMPONENT_NAME, flat);
        }
        Bundle args = new Bundle();
        args.putString(":settings:fragment_args_key", flat);
        Intent list = new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS)
                .putExtra(":settings:fragment_args_key", flat)
                .putExtra(":settings:show_fragment_args", args);
        return tryStart(ctx, details, list, new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS));
    }

    /** 小米「自啟動管理」 */
    static boolean openAutostart(Context ctx) {
        Intent miui = new Intent().setComponent(new ComponentName("com.miui.securitycenter",
                "com.miui.permcenter.autostart.AutoStartManagementActivity"));
        return tryStart(ctx, miui, appDetails(ctx));
    }

    /** 小米「省電策略」(設成「無限制」) */
    static boolean openBattery(Context ctx) {
        String label;
        try {
            label = String.valueOf(ctx.getApplicationInfo().loadLabel(ctx.getPackageManager()));
        } catch (RuntimeException e) {
            label = "PocketDesk";
        }
        Intent miui = new Intent().setComponent(new ComponentName("com.miui.powerkeeper",
                "com.miui.powerkeeper.ui.HiddenAppsConfigActivity"))
                .putExtra("package_name", ctx.getPackageName())
                .putExtra("package_label", label);
        return tryStart(ctx, miui, appDetails(ctx));
    }

    /** App 資訊頁 (Android 13+ 側載的 App 要在這裡的「⋮」允許受限制的設定) */
    static boolean openAppInfo(Context ctx) {
        return tryStart(ctx, appDetails(ctx));
    }
}
