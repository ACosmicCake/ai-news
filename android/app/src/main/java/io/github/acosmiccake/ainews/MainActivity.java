package io.github.acosmiccake.ainews;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.ActivityNotFoundException;
import android.content.Intent;
import android.graphics.Bitmap;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.view.View;
import android.view.WindowInsets;
import android.webkit.JavascriptInterface;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;

/** The site itself, in a full-screen web view. Links to other sites open in the browser. */
public class MainActivity extends Activity {
    static final String EXTRA_STORY = "story", EXTRA_PAGE = "page";
    private static final String HOST = "acosmiccake.github.io";
    private static final String PATH = "/ai-news";

    private WebView web;

    @SuppressLint({"SetJavaScriptEnabled", "AddJavascriptInterface"})
    @Override
    protected void onCreate(Bundle saved) {
        super.onCreate(saved);
        if (BuildConfig.DEBUG) WebView.setWebContentsDebuggingEnabled(true);
        web = new WebView(this);
        web.setBackgroundColor(isDark() ? 0xFF0D0E10 : getColor(R.color.paper));
        // keep the page clear of the status and navigation bars (from Android 15 apps are drawn under them)
        // (a web view ignores its own padding, so the padding goes on a frame around it)
        android.widget.FrameLayout frame = new android.widget.FrameLayout(this);
        frame.addView(web);
        frame.setOnApplyWindowInsetsListener((v, ins) -> {
            if (Build.VERSION.SDK_INT >= 35) {
                android.graphics.Insets b = ins.getInsets(WindowInsets.Type.systemBars() | WindowInsets.Type.ime());
                v.setPadding(b.left, b.top, b.right, b.bottom);
            }
            return ins;
        });
        setContentView(frame);

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setMediaPlaybackRequiresUserGesture(true);
        s.setSupportZoom(false);
        s.setUserAgentString(s.getUserAgentString() + " AINewsApp/1.1");
        web.addJavascriptInterface(new Bridge(), "AINewsApp");
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView v, WebResourceRequest r) {
                Uri u = r.getUrl();
                if (ours(u)) return false;
                openOutside(u);
                return true;
            }

            @Override
            public void onPageStarted(WebView v, String url, Bitmap icon) {
                // the page may only talk to the app while it is our own site
                if (!ours(Uri.parse(url))) v.stopLoading();
            }
        });

        Alerts.makeChannel(this);
        Alerts.schedule(this);
        if (Build.VERSION.SDK_INT >= 33 && !Alerts.prefs(this).getBoolean("asked", false)) {
            Alerts.prefs(this).edit().putBoolean("asked", true).apply();
            requestPermissions(new String[]{"android.permission.POST_NOTIFICATIONS"}, 1);
        }
        if (!Alerts.prefs(this).getBoolean("primed", false))
            new Thread(() -> Alerts.check(getApplicationContext(), false), "first-check").start();

        if (saved != null) web.restoreState(saved);
        else web.loadUrl(urlFor(getIntent()));
    }

    @Override
    protected void onNewIntent(Intent in) {
        super.onNewIntent(in);
        String u = urlFor(in);
        if (!u.equals(Alerts.SITE) || in.hasExtra(EXTRA_STORY) || in.hasExtra(EXTRA_PAGE)) web.loadUrl(u);
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
    }

    @Override
    protected void onPause() {
        web.onPause();
        super.onPause();
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
    }

    @Override
    public void onBackPressed() {
        if (web.canGoBack()) web.goBack();
        else super.onBackPressed();
    }

    /** The page to open: a story from a notification, a shared post to pin, or the front page. */
    private String urlFor(Intent in) {
        if (in == null) return Alerts.SITE;
        String id = in.getStringExtra(EXTRA_STORY);
        if (id != null && !id.isEmpty()) return Alerts.SITE + "#story=" + Uri.encode(id);
        String page = in.getStringExtra(EXTRA_PAGE);
        if (page != null && page.startsWith("#/")) return Alerts.SITE + page;
        if (Intent.ACTION_SEND.equals(in.getAction())) {
            String text = in.getStringExtra(Intent.EXTRA_TEXT), title = in.getStringExtra(Intent.EXTRA_SUBJECT);
            if (text != null || title != null)
                return Alerts.SITE + "?st=" + Uri.encode(title == null ? "" : title)
                        + "&sx=" + Uri.encode(text == null ? "" : text);
        }
        return Alerts.SITE;
    }

    private static boolean ours(Uri u) {
        if (!BuildConfig.SITE.isEmpty()) return u.toString().startsWith(BuildConfig.SITE);
        String p = u.getPath() == null ? "" : u.getPath();
        return "https".equals(u.getScheme()) && HOST.equalsIgnoreCase(u.getHost())
                && (p.equals(PATH) || p.startsWith(PATH + "/"));
    }

    private void openOutside(Uri u) {
        try {
            startActivity(new Intent(Intent.ACTION_VIEW, u).addCategory(Intent.CATEGORY_BROWSABLE));
        } catch (ActivityNotFoundException ignored) {}
    }

    private boolean isDark() {
        return (getResources().getConfiguration().uiMode & android.content.res.Configuration.UI_MODE_NIGHT_MASK)
                == android.content.res.Configuration.UI_MODE_NIGHT_YES;
    }

    /** What the page can ask of the app: open the notification settings, remember what is followed, share a link. */
    final class Bridge {
        @JavascriptInterface
        public void openSettings() {
            runOnUiThread(() -> startActivity(new Intent(MainActivity.this, SettingsActivity.class)));
        }

        @JavascriptInterface
        public void setFollows(String json) {
            Follows.set(getApplicationContext(), json);
        }

        @JavascriptInterface
        public void share(String title, String url) {
            if (url == null || !url.startsWith("https://")) return;
            Intent s = new Intent(Intent.ACTION_SEND).setType("text/plain")
                    .putExtra(Intent.EXTRA_SUBJECT, title).putExtra(Intent.EXTRA_TEXT, url);
            runOnUiThread(() -> startActivity(Intent.createChooser(s, null)));
        }
    }
}
