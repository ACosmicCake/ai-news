package io.github.acosmiccake.ainews;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobScheduler;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.os.Build;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.time.OffsetDateTime;
import java.util.ArrayList;
import java.util.Iterator;
import java.util.List;

/**
 * The background check: loads the site's today.json, and posts a notification for each event whose rank on Today has
 * reached the level picked in the settings, once per event. An event that starts small and grows is announced when it
 * crosses the level. If that file is missing, single stories from feed.json are used, by their attention score.
 * News about what the reader follows on the site comes on top of that, see Follows.
 */
final class Alerts {
    static final String SITE = BuildConfig.SITE.isEmpty() ? "https://acosmiccake.github.io/ai-news/docs/" : BuildConfig.SITE;
    static final String FEED = BuildConfig.FEED.isEmpty() ? SITE + "feed.json" : BuildConfig.FEED;
    static final String TODAY = SITE + "today.json";
    static final String CHANNEL = "stories", CHANNEL_FOLLOW = "follows";
    static final int JOB_ID = 1;

    // levels picked in the settings: attention score needed, and about how many stories a day reach it
    static final double[] LEVELS = {5.5, 4.0, 3.0};
    /** The same three levels for events: the rank on Today. The page itself starts at 4.2. */
    static final double[] EVENT_LEVELS = {9.0, 6.0, 4.2};
    static final String[] LEVEL_NAMES = {
            "Only the biggest news",
            "Big news",
            "Everything that makes it onto Today"};
    static final int[] EVERY_MIN = {30, 60, 180};
    static final String[] EVERY_NAMES = {"Every 30 minutes", "Every hour", "Every 3 hours"};

    /** Model releases get through at this much less attention when "always tell me about new models" is on. */
    static final double MODEL_BONUS = 1.5;
    /** Stories older than this are never announced, however high they climb. */
    static final long MAX_AGE_H = 36;
    /** At most this many separate notifications per check; the rest are counted in a summary. */
    static final int MAX_EACH = 4;

    private Alerts() {}

    static SharedPreferences prefs(Context c) {
        return c.getSharedPreferences("alerts", Context.MODE_PRIVATE);
    }

    static boolean on(Context c) { return prefs(c).getBoolean("on", true); }
    static int level(Context c) { return prefs(c).getInt("level", 1); }
    static int every(Context c) { return prefs(c).getInt("every", 1); }
    static boolean models(Context c) { return prefs(c).getBoolean("models", true); }

    static boolean allowed(Context c) {
        if (Build.VERSION.SDK_INT >= 33
                && c.checkSelfPermission("android.permission.POST_NOTIFICATIONS") != PackageManager.PERMISSION_GRANTED)
            return false;
        return c.getSystemService(NotificationManager.class).areNotificationsEnabled();
    }

    static void makeChannel(Context c) {
        NotificationChannel ch = new NotificationChannel(CHANNEL, c.getString(R.string.channel_name),
                NotificationManager.IMPORTANCE_DEFAULT);
        ch.setDescription(c.getString(R.string.channel_desc));
        c.getSystemService(NotificationManager.class).createNotificationChannel(ch);
        NotificationChannel fo = new NotificationChannel(CHANNEL_FOLLOW, c.getString(R.string.follow_name),
                NotificationManager.IMPORTANCE_DEFAULT);
        fo.setDescription(c.getString(R.string.follow_desc));
        c.getSystemService(NotificationManager.class).createNotificationChannel(fo);
    }

    /** Schedules (or cancels) the periodic check to match the settings. Safe to call on every app start. */
    static void schedule(Context c) {
        JobScheduler js = c.getSystemService(JobScheduler.class);
        if (!on(c)) { js.cancel(JOB_ID); return; }
        long ms = EVERY_MIN[Math.max(0, Math.min(EVERY_MIN.length - 1, every(c)))] * 60_000L;
        JobInfo cur = js.getPendingJob(JOB_ID);
        if (cur != null && cur.getIntervalMillis() == ms) return;
        js.schedule(new JobInfo.Builder(JOB_ID, new ComponentName(c, CheckService.class))
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPeriodic(ms, Math.min(ms / 2, 15 * 60_000L))
                .setPersisted(true)
                .build());
    }

    static String fetch(String url) throws Exception {
        HttpURLConnection h = (HttpURLConnection) new URL(url).openConnection();
        h.setConnectTimeout(20_000);
        h.setReadTimeout(30_000);
        h.setRequestProperty("User-Agent", "ai-news-android/1.2");
        h.setRequestProperty("Cache-Control", "no-cache");
        try {
            int code = h.getResponseCode();
            if (code != 200) throw new Exception("the site answered " + code);
            try (InputStream in = h.getInputStream()) {
                ByteArrayOutputStream out = new ByteArrayOutputStream();
                byte[] b = new byte[16384];
                for (int n; (n = in.read(b)) > 0; ) out.write(b, 0, n);
                return out.toString("UTF-8");
            }
        } finally {
            h.disconnect();
        }
    }

    /** The story's attention score. Older feeds have none: estimate it from the write-up's importance. */
    static double score(JSONObject i) {
        if (i.has("att")) return i.optDouble("att", 0);
        String imp = i.optString("imp", "");
        return "3".equals(imp) ? 5.0 : "2".equals(imp) ? 3.5 : 2.0;
    }

    static long time(JSONObject i) {
        for (String k : new String[]{"a", "d"}) {
            String s = i.optString(k, "");
            if (s.isEmpty()) continue;
            try { return OffsetDateTime.parse(s).toInstant().toEpochMilli(); } catch (Exception ignored) {}
        }
        return 0;
    }

    static final String[][] SECTIONS = {
            {"models", "Model release"}, {"research", "Research"}, {"opensource", "Open source"},
            {"uses", "Built with AI"}, {"industry", "Products & industry"}, {"robotics", "Robotics"},
            {"people", "People & policy"}};

    static String section(String c) {
        for (String[] s : SECTIONS) if (s[0].equals(c)) return s[1];
        return "";
    }

    /** Events on Today that reach the level and have not been announced, biggest first, in the shape post() takes. */
    static List<JSONObject> events(Context c, JSONObject told, long now) throws Exception {
        JSONObject day = new JSONObject(fetch(TODAY + "?t=" + now / 60_000));
        JSONArray all = day.getJSONArray("events");
        double need = EVENT_LEVELS[Math.max(0, Math.min(EVENT_LEVELS.length - 1, level(c)))];
        List<JSONObject> out = new ArrayList<>();
        for (int k = 0; k < all.length(); k++) {
            JSONObject e = all.optJSONObject(k);
            if (e == null || e.optString("id").isEmpty()) continue;
            boolean model = "release".equals(e.optString("kind")) && models(c);
            if (e.optDouble("rank", 0) < Math.max(EVENT_LEVELS[2], need - (model ? MODEL_BONUS : 0))) continue;
            JSONObject i = new JSONObject().put("id", "e/" + e.optString("id")).put("t", e.optString("t"))
                    .put("s", e.optString("why")).put("sec", kind(e.optString("kind"))).put("d", e.optString("at"))
                    .put("att", e.optDouble("rank", 0)).put("page", "#/e/" + android.net.Uri.encode(e.optString("id")))
                    .put("posts", e.optJSONArray("posts"));
            if (now - time(i) > MAX_AGE_H * 3_600_000L) continue;
            // an event can get a new id when groups join: its leading post tells that it was announced before
            boolean known = told.has(i.optString("id")) || told.has("l/" + e.optString("lead"));
            told.put(i.optString("id"), now).put("l/" + e.optString("lead"), now);
            if (!known) out.add(i);
        }
        out.sort((a, b) -> Double.compare(score(b), score(a)));
        return out;
    }

    static String kind(String k) {
        switch (k) {
            case "solved": return "Solved by AI";
            case "made": return "Made with AI";
            case "limits": return "Where it breaks";
            case "release": return "New model";
            case "says": return "What people say";
            default: return "News";
        }
    }

    /** Runs one check. Returns a short line for the settings screen. */
    static synchronized String check(Context c, boolean byHand) {
        SharedPreferences p = prefs(c);
        String result;
        try {
            JSONObject feed = new JSONObject(fetch(FEED + "?t=" + System.currentTimeMillis() / 60_000));
            JSONArray items = feed.getJSONArray("items");
            JSONObject told = new JSONObject(p.getString("told", "{}"));
            boolean primed = p.getBoolean("primed", false);
            long now = System.currentTimeMillis();
            double need = LEVELS[Math.max(0, Math.min(LEVELS.length - 1, level(c)))];
            boolean models = models(c);

            List<JSONObject> fresh = new ArrayList<>();
            for (int k = 0; k < items.length(); k++) {
                JSONObject i = items.optJSONObject(k);
                if (i == null) continue;
                String id = i.optString("id", "");
                if (id.isEmpty() || told.has(id)) continue;
                long t = time(i);
                if (t == 0 || now - t > MAX_AGE_H * 3_600_000L) continue;
                double bar = need - (models && "models".equals(i.optString("c")) ? MODEL_BONUS : 0);
                if (score(i) < bar) continue;
                fresh.add(i);
            }
            fresh.sort((a, b) -> Double.compare(score(b), score(a)));
            boolean byEvent = false;
            try {
                List<JSONObject> ev = events(c, told, now);
                // the first check by events only learns what is there, also right after an update of the app
                fresh = p.getBoolean("primedEvents", false) ? ev : new ArrayList<>();
                byEvent = true;
                for (JSONObject i : ev) {  // a story inside an announced event is not announced again as "followed"
                    JSONArray ps = i.optJSONArray("posts");
                    for (int k = 0; ps != null && k < ps.length(); k++)
                        if (ps.optString(k).startsWith("s")) told.put(ps.optString(k).substring(1), now);
                }
            } catch (Exception x) {
                // never seen today.json: the single stories picked above. Later it is only a hiccup: wait for the next check
                if (p.getBoolean("primedEvents", false)) fresh = new ArrayList<>();
            }
            for (JSONObject i : fresh) told.put(i.optString("id"), now);

            // the first check only learns what is already there, so installing the app doesn't set off a burst
            int shown = 0;
            if (primed && allowed(c)) shown = post(c, fresh);
            // what the reader follows; a problem here must not lose the check above
            int own = 0;
            if (Follows.on(c)) try {
                List<Follows.Hit> hits = Follows.check(c, items, told, now);
                if (primed && allowed(c)) own = postFollows(c, hits);
                for (Follows.Hit h : hits) if (h.id.startsWith("s")) told.put(h.id.substring(1), now);
                Follows.forget(p, now);
            } catch (Exception ignored) {}

            // forget stories that left the feed or are old enough never to come back
            for (Iterator<String> it = told.keys(); it.hasNext(); ) {
                String id = it.next();
                if (now - told.optLong(id, now) > 5 * 86_400_000L) it.remove();
            }
            p.edit().putString("told", told.toString()).putBoolean("primed", true)
                    .putBoolean("primedEvents", byEvent || p.getBoolean("primedEvents", false)).apply();

            if (!primed) result = "Ready. You'll hear about stories that come in from now on.";
            else if (fresh.isEmpty() && own > 0) result = own + " new about what you follow.";
            else if (fresh.isEmpty()) result = "Nothing new at your level.";
            else if (!allowed(c)) result = fresh.size() + " new, but notifications are off for this app.";
            else result = (shown == 1 ? "1 new story sent" : shown + " new stories sent")
                    + (own > 0 ? ", " + own + " about what you follow." : ".");
        } catch (Exception e) {
            result = "Couldn't reach the site (" + (e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage()) + ").";
        }
        p.edit().putLong("lastAt", System.currentTimeMillis()).putString("last", result)
                .putBoolean("lastByHand", byHand).apply();
        return result;
    }

    static PendingIntent open(Context c, String id, int req) {
        Intent in = new Intent(c, MainActivity.class).setAction(Intent.ACTION_VIEW)
                .putExtra(MainActivity.EXTRA_STORY, id)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        return PendingIntent.getActivity(c, req, in, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    static PendingIntent openPage(Context c, String path, int req) {
        Intent in = new Intent(c, MainActivity.class).setAction(Intent.ACTION_VIEW)
                .putExtra(MainActivity.EXTRA_PAGE, path)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        return PendingIntent.getActivity(c, req, in, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
    }

    /** At most three per check, in their own channel so Android can silence them separately. */
    static int postFollows(Context c, List<Follows.Hit> hits) {
        makeChannel(c);
        int n = 0;
        for (Follows.Hit h : hits) {
            if (n >= 3) break;
            int nid = ("follow/" + h.id).hashCode();
            c.getSystemService(NotificationManager.class).notify(nid, new Notification.Builder(c, CHANNEL_FOLLOW)
                    .setSmallIcon(R.drawable.ic_notify)
                    .setColor(c.getColor(R.color.accent))
                    .setContentTitle(h.title)
                    .setContentText(h.text)
                    .setStyle(new Notification.BigTextStyle().bigText(h.text.length() > 400 ? h.text.substring(0, 400) + "…" : h.text))
                    .setSubText(h.why)
                    .setWhen(h.at)
                    .setShowWhen(true)
                    .setAutoCancel(true)
                    .setContentIntent(openPage(c, h.path, nid))
                    .build());
            n++;
        }
        return n;
    }

    static int post(Context c, List<JSONObject> list) {
        if (list.isEmpty()) return 0;
        makeChannel(c);
        NotificationManager nm = c.getSystemService(NotificationManager.class);
        int color = c.getColor(R.color.accent);
        int n = 0;
        for (JSONObject i : list) {
            if (n >= MAX_EACH) break;
            String id = i.optString("id");
            String title = i.optString("t", "New story");
            String text = i.optString("s", "");
            String sec = i.has("sec") ? i.optString("sec") : section(i.optString("c"));
            int nid = id.hashCode();
            Notification.Builder b = new Notification.Builder(c, CHANNEL)
                    .setSmallIcon(R.drawable.ic_notify)
                    .setColor(color)
                    .setContentTitle(title)
                    .setContentText(text)
                    .setStyle(new Notification.BigTextStyle().bigText(text))
                    .setSubText(sec)
                    .setWhen(time(i))
                    .setShowWhen(true)
                    .setAutoCancel(true)
                    .setGroup("stories")
                    .setContentIntent(i.has("page") ? openPage(c, i.optString("page"), nid) : open(c, id, nid));
            nm.notify(nid, b.build());
            n++;
        }
        if (n > 1 || list.size() > n) {
            int more = list.size() - n;
            Notification.InboxStyle box = new Notification.InboxStyle();
            for (int k = 0; k < n; k++) box.addLine(list.get(k).optString("t"));
            if (more > 0) box.setSummaryText(more == 1 ? "and 1 more on the site" : "and " + more + " more on the site");
            nm.notify(0, new Notification.Builder(c, CHANNEL)
                    .setSmallIcon(R.drawable.ic_notify)
                    .setColor(color)
                    .setContentTitle(list.size() + " important things in AI")
                    .setStyle(box)
                    .setGroup("stories")
                    .setGroupSummary(true)
                    .setAutoCancel(true)
                    .setContentIntent(open(c, "", 0))
                    .build());
        }
        return n;
    }

    static void test(Context c) {
        makeChannel(c);
        c.getSystemService(NotificationManager.class).notify(1, new Notification.Builder(c, CHANNEL)
                .setSmallIcon(R.drawable.ic_notify)
                .setColor(c.getColor(R.color.accent))
                .setContentTitle("Notifications work")
                .setContentText("Important AI stories will show up like this.")
                .setAutoCancel(true)
                .setContentIntent(open(c, "", 1))
                .build());
    }
}
