package io.github.acosmiccake.ainews;

import android.app.Activity;
import android.content.Intent;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.PowerManager;
import android.provider.Settings;
import android.text.format.DateUtils;
import android.util.TypedValue;
import android.view.MenuItem;
import android.view.View;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.LinearLayout;
import android.widget.RadioButton;
import android.widget.RadioGroup;
import android.widget.ScrollView;
import android.widget.Switch;
import android.widget.TextView;

/** Notification settings, built in code and sized for small phones. */
public class SettingsActivity extends Activity {
    private LinearLayout box;
    private TextView status, battery, perm;
    private Button batteryBtn, permBtn;

    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        if (getActionBar() != null) getActionBar().setDisplayHomeAsUpEnabled(true);

        ScrollView scroll = new ScrollView(this);
        box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        int pad = dp(16);
        box.setPadding(pad, dp(8), pad, pad);
        scroll.addView(box);
        setContentView(scroll);

        Switch on = new Switch(this);
        on.setText("Tell me about important stories");
        on.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        on.setChecked(Alerts.on(this));
        on.setPadding(0, dp(8), 0, dp(8));
        box.addView(on);

        perm = note("");
        permBtn = button("Allow notifications", v -> askPermission());

        head("How much");
        RadioGroup level = radios(Alerts.LEVEL_NAMES, Alerts.level(this));
        level.setOnCheckedChangeListener((g, id) -> {
            Alerts.prefs(this).edit().putInt("level", id - 1).apply();
        });

        CheckBox models = new CheckBox(this);
        models.setText("Also new AI models that get a bit less attention");
        models.setChecked(Alerts.models(this));
        models.setOnCheckedChangeListener((b, c) -> Alerts.prefs(this).edit().putBoolean("models", c).apply());
        box.addView(models);
        note("Stories are picked by the same attention score the site ranks by: Hacker News, how many outlets "
                + "report it, Reddit, X and the maker's own page. A story that grows later is sent when it gets there.");

        head("What you follow");
        CheckBox fol = new CheckBox(this);
        fol.setText("Tell me about models, people and fields I follow");
        fol.setChecked(Follows.on(this));
        fol.setOnCheckedChangeListener((b, c) -> Alerts.prefs(this).edit().putBoolean("follows", c).apply());
        box.addView(fol);
        String names = Follows.names(this);
        note(names.isEmpty() ? "You follow nothing yet. Tap the star on a model, person or field."
                : "Following " + names + ". At most three of these per check, and one per person every 12 hours.");

        head("Check the site");
        RadioGroup every = radios(Alerts.EVERY_NAMES, Alerts.every(this));
        every.setOnCheckedChangeListener((g, id) -> {
            Alerts.prefs(this).edit().putInt("every", id - 1).apply();
            Alerts.schedule(this);
        });
        note("The site gets new stories about every two hours.");

        head("Keep it running");
        battery = note("");
        batteryBtn = button("Let it check in the background", v -> askBattery());

        head("Last check");
        status = note("");
        LinearLayout row = new LinearLayout(this);
        row.setOrientation(LinearLayout.HORIZONTAL);
        box.addView(row);
        Button now = small("Check now");
        Button test = small("Test");
        row.addView(now, new LinearLayout.LayoutParams(0, -2, 1));
        row.addView(test, new LinearLayout.LayoutParams(0, -2, 1));
        now.setOnClickListener(v -> {
            now.setEnabled(false);
            status.setText("Checking…");
            new Thread(() -> {
                Alerts.check(getApplicationContext(), true);
                runOnUiThread(() -> { now.setEnabled(true); refresh(); });
            }).start();
        });
        test.setOnClickListener(v -> {
            if (!Alerts.allowed(this)) askPermission();
            else Alerts.test(this);
        });

        on.setOnCheckedChangeListener((b, c) -> {
            Alerts.prefs(this).edit().putBoolean("on", c).apply();
            Alerts.schedule(this);
            for (int k = 2; k < box.getChildCount(); k++) box.getChildAt(k).setAlpha(c ? 1f : 0.45f);
        });
        if (!on.isChecked()) for (int k = 2; k < box.getChildCount(); k++) box.getChildAt(k).setAlpha(0.45f);
    }

    @Override
    protected void onResume() {
        super.onResume();
        refresh();
    }

    @Override
    public boolean onOptionsItemSelected(MenuItem m) {
        if (m.getItemId() == android.R.id.home) { finish(); return true; }
        return super.onOptionsItemSelected(m);
    }

    private void refresh() {
        boolean ok = Alerts.allowed(this);
        perm.setVisibility(ok ? View.GONE : View.VISIBLE);
        permBtn.setVisibility(ok ? View.GONE : View.VISIBLE);
        perm.setText("Notifications are turned off for this app.");

        boolean free = getSystemService(PowerManager.class).isIgnoringBatteryOptimizations(getPackageName());
        battery.setText(free
                ? "Done: Android won't pause the background check."
                : "Android may pause the check to save battery, and then nothing arrives. Allow it to run:");
        batteryBtn.setVisibility(free ? View.GONE : View.VISIBLE);

        long at = Alerts.prefs(this).getLong("lastAt", 0);
        String last = Alerts.prefs(this).getString("last", "");
        status.setText(at == 0 ? "Not checked yet."
                : DateUtils.getRelativeTimeSpanString(at, System.currentTimeMillis(), DateUtils.MINUTE_IN_MILLIS) + ": " + last);
    }

    private void askPermission() {
        if (Build.VERSION.SDK_INT >= 33
                && checkSelfPermission("android.permission.POST_NOTIFICATIONS") != android.content.pm.PackageManager.PERMISSION_GRANTED
                && shouldShowRequestPermissionRationale("android.permission.POST_NOTIFICATIONS")) {
            requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 1);
            return;
        }
        // asked before and refused, or switched off later: only the system settings can turn it back on
        startActivity(new Intent(Settings.ACTION_APP_NOTIFICATION_SETTINGS)
                .putExtra(Settings.EXTRA_APP_PACKAGE, getPackageName()));
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] perms, int[] res) {
        refresh();
    }

    private void askBattery() {
        try {
            startActivity(new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                    Uri.parse("package:" + getPackageName())));
        } catch (Exception e) {
            startActivity(new Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS));
        }
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private void head(String t) {
        TextView h = new TextView(this);
        h.setText(t);
        h.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        h.setAllCaps(true);
        h.setLetterSpacing(0.06f);
        h.setTextColor(getColor(R.color.accent));
        h.setPadding(0, dp(18), 0, dp(4));
        box.addView(h);
    }

    private TextView note(String t) {
        TextView n = new TextView(this);
        n.setText(t);
        n.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
        n.setAlpha(0.75f);
        n.setPadding(0, dp(2), 0, dp(4));
        box.addView(n);
        return n;
    }

    private Button button(String t, View.OnClickListener l) {
        Button b = small(t);
        b.setOnClickListener(l);
        box.addView(b);
        return b;
    }

    private Button small(String t) {
        Button b = new Button(this);
        b.setText(t);
        b.setAllCaps(false);
        return b;
    }

    private RadioGroup radios(String[] names, int sel) {
        RadioGroup g = new RadioGroup(this);
        for (int k = 0; k < names.length; k++) {
            RadioButton r = new RadioButton(this);
            r.setId(k + 1);
            r.setText(names[k]);
            r.setPadding(dp(4), dp(6), 0, dp(6));
            g.addView(r);
        }
        g.check(Math.max(0, Math.min(names.length - 1, sel)) + 1);
        box.addView(g);
        return g;
    }
}
