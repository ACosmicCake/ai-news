package io.github.acosmiccake.ainews;

import android.content.Context;
import android.content.SharedPreferences;

import org.json.JSONArray;
import org.json.JSONObject;

import java.text.Normalizer;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Pattern;

/**
 * What the reader follows on the site (models, people, fields), handed over by the page, and what is new about it.
 * A thing that was just followed only learns what is already there; notifications start with the next new item.
 */
final class Follows {
    /** A story about a followed model needs this attention score: far less than an ordinary story. */
    static final double MODEL_BAR = 2.0;
    /** At most one notification per followed person in this time. */
    static final long PERSON_GAP_MS = 12 * 3_600_000L;
    private static final long FRESH_MS = 48 * 3_600_000L;       // stories and takes
    private static final long RESULT_MS = 14 * 86_400_000L;     // results are often found days after they were posted

    /** Leaders also post about rockets and football. */
    private static final Pattern AI = Pattern.compile("\\b(ai|agi|llms?|gpt[\\w.-]*|chatgpt|claude|gemini|llama|deepseek|qwen|"
            + "mistral|grok|openai|anthropic|deepmind|agents?|agentic|robots?|robotics|neural|transformers?|diffusion|"
            + "machine learning|inference|prompts?|codex|kimi|models?|compute|gpus?|superintelligence|alignment)\\b",
            Pattern.CASE_INSENSITIVE);

    static final class Hit {
        String id, title, text, why, path;
        long at;
        double w;
    }

    private Follows() {}

    static boolean on(Context c) { return Alerts.prefs(c).getBoolean("follows", true); }

    static JSONObject get(Context c) {
        try { return new JSONObject(Alerts.prefs(c).getString("following", "{}")); } catch (Exception e) { return new JSONObject(); }
    }

    /** Called by the page whenever the list changes. Anything that isn't a small, well-formed list is ignored. */
    static void set(Context c, String json) {
        if (json == null || json.length() > 40_000) return;
        try { Alerts.prefs(c).edit().putString("following", new JSONObject(json).toString()).apply(); } catch (Exception ignored) {}
    }

    static String names(Context c) {
        JSONObject f = get(c);
        StringBuilder b = new StringBuilder();
        for (String ty : new String[]{"m", "p", "f"})
            for (JSONObject o : list(f.optJSONArray(ty))) b.append(b.length() > 0 ? ", " : "").append(o.optString("n"));
        return b.toString();
    }

    static List<JSONObject> list(JSONArray a) {
        List<JSONObject> l = new ArrayList<>();
        for (int k = 0; a != null && k < a.length(); k++) if (a.optJSONObject(k) != null) l.add(a.optJSONObject(k));
        return l;
    }

    /** Lower case, no accents or punctuation, letters apart from digits: "Kling-4.5" and "kling 4.5" are the same. */
    static String norm(String s) {
        s = Normalizer.normalize(s == null ? "" : s, Normalizer.Form.NFD).replaceAll("[\\u0300-\\u036f]", "").toLowerCase(Locale.ROOT);
        s = s.replaceAll("[^a-z0-9.]+", " ").replaceAll("\\bv(?=\\d)", "").replaceAll("([a-z])(?=\\d)", "$1 ").replaceAll("\\.(?=\\s|$)", "");
        return " " + s.trim() + " ";
    }

    /**
     * New items about what is followed, strongest first. "seen" (follow key and item -> time) is updated in place;
     * items of a follow that was not checked before are only marked as seen.
     */
    static List<Hit> check(Context c, JSONArray stories, JSONObject told, long now) throws Exception {
        SharedPreferences p = Alerts.prefs(c);
        JSONObject f = get(c), seen = new JSONObject(p.getString("fseen", "{}")), known = new JSONObject(p.getString("fknown", "{}")), keep = new JSONObject();
        Map<String, Hit> out = new HashMap<>();

        for (JSONObject m : list(f.optJSONArray("m"))) {
            String key = "m/" + m.optString("k");
            JSONArray alt = m.optJSONArray("alt");
            List<Hit> l = new ArrayList<>();
            for (JSONObject i : list(stories)) {
                long t = Alerts.time(i);
                if (t == 0 || now - t > FRESH_MS || Alerts.score(i) < MODEL_BAR) continue;
                String text = norm(i.optString("t") + " " + i.optString("mn"));
                boolean about = false;
                for (int k = 0; alt != null && k < alt.length() && !about; k++) {
                    String a = norm(alt.optString(k));
                    about = a.trim().length() > 2 && text.contains(a);
                }
                if (about) l.add(hit("s" + i.optString("id"), i.optString("t"), i.optString("s"), m.optString("n"), t, Alerts.score(i)));
            }
            take(key, l, 2, known, keep, seen, told, now, out);
        }

        if (f.optJSONArray("p") != null && f.optJSONArray("p").length() > 0) {
            List<JSONObject> takes = list(new JSONObject(Alerts.fetch(Alerts.SITE + "voices.json?t=" + now / 60_000)).optJSONArray("takes"));
            for (JSONObject o : list(f.optJSONArray("p"))) {
                String key = "p/" + o.optString("k"), n = o.optString("n");
                List<Hit> l = new ArrayList<>();
                for (JSONObject t : takes) {
                    if (!o.optString("k").equals(t.optString("p")) || "news".equals(t.optString("k"))) continue;
                    String title = t.isNull("t") ? "" : t.optString("t"), text = t.isNull("x") ? "" : t.optString("x");
                    long at = when(t.optString("at"));
                    if (at == 0 || now - at > FRESH_MS || !AI.matcher(title + " " + text).find()) continue;
                    String sid = t.isNull("sid") ? "" : t.optString("sid"), id = t.optString("id");
                    String page = !sid.isEmpty() ? "s" + sid : "x".equals(t.optString("k")) ? "x" + id.replaceFirst("^x", "") : "v" + id;
                    l.add(hit(page, n + (title.isEmpty() ? "" : ": " + title), text, n, at, t.optDouble("w", 0)));
                }
                boolean rest = now - p.getLong("ptold/" + key, 0) < PERSON_GAP_MS;
                int before = out.size();
                take(key, l, rest ? 0 : 1, known, keep, seen, told, now, out);
                if (out.size() > before) p.edit().putLong("ptold/" + key, now).apply();
            }
        }

        if (f.optJSONArray("f") != null && f.optJSONArray("f").length() > 0) {
            List<JSONObject> fields = list(new JSONObject(Alerts.fetch(Alerts.SITE + "frontier.json?t=" + now / 60_000)).optJSONArray("fields"));
            for (JSONObject o : list(f.optJSONArray("f"))) {
                String key = "f/" + o.optString("k");
                List<Hit> l = new ArrayList<>();
                for (JSONObject g : fields) {
                    if (!o.optString("k").equals(g.optString("k"))) continue;
                    for (JSONObject r : list(g.optJSONArray("items"))) {
                        long at = when(r.optString("at"));
                        if (at == 0 || now - at > RESULT_MS) continue;
                        String sid = r.isNull("sid") ? "" : r.optString("sid");
                        l.add(hit(sid.isEmpty() ? r.optString("id") : "s" + sid, r.optString("t"), r.isNull("x") ? "" : r.optString("x"), o.optString("n"), at, r.optDouble("w", 0)));
                    }
                }
                take(key, l, 2, known, keep, seen, told, now, out);
            }
        }

        p.edit().putString("fseen", seen.toString()).putString("fknown", keep.toString()).apply();
        List<Hit> l = new ArrayList<>(out.values());
        l.sort((a, b) -> Double.compare(b.w, a.w));
        return l;
    }

    /** Marks every item as seen, and passes on the strongest new ones unless this follow is being checked for the first time. */
    private static void take(String key, List<Hit> l, int max, JSONObject known, JSONObject keep, JSONObject seen, JSONObject told,
                             long now, Map<String, Hit> out) throws Exception {
        l.sort((a, b) -> Double.compare(b.w, a.w));
        int n = 0;
        for (Hit h : l) {
            String s = key + "/" + h.id;
            boolean fresh = !seen.has(s) && !(h.id.startsWith("s") && told.has(h.id.substring(1)));
            seen.put(s, now);
            if (fresh && known.has(key) && n < max && !out.containsKey(h.id)) { out.put(h.id, h); n++; }
        }
        keep.put(key, 1);
    }

    /** Drops marks of items that have not been on the site for a while. */
    static void forget(SharedPreferences p, long now) throws Exception {
        JSONObject seen = new JSONObject(p.getString("fseen", "{}"));
        for (java.util.Iterator<String> it = seen.keys(); it.hasNext(); )
            if (now - seen.optLong(it.next(), now) > 16 * 86_400_000L) it.remove();
        p.edit().putString("fseen", seen.toString()).apply();
    }

    private static Hit hit(String page, String title, String text, String why, long at, double w) {
        Hit h = new Hit();
        h.id = page; h.title = title; h.text = text; h.why = "Following " + why; h.path = "#/p/" + android.net.Uri.encode(page);
        h.at = at; h.w = w;
        return h;
    }

    private static long when(String s) {
        try { return java.time.OffsetDateTime.parse(s).toInstant().toEpochMilli(); } catch (Exception e) { return 0; }
    }
}
