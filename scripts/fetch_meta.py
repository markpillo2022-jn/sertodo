#!/usr/bin/env python3
"""Pull fresh numbers for one Meta ad account and write data.json for the dashboard.

Everything account-specific lives in config.json, so the same script works for any
ad account. The access token comes ONLY from the META_ACCESS_TOKEN environment
variable (a GitHub Actions secret). It is never written to disk or printed.
"""
import calendar, json, os, sys, urllib.parse, urllib.request, urllib.error
from datetime import datetime, date, timezone
from zoneinfo import ZoneInfo

API = os.environ.get("META_API_VERSION", "v24.0")
TOKEN = os.environ.get("META_ACCESS_TOKEN", "").strip()
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# Meta can report the same step under several action types; take the first one present.
STEPS = {
    "link_click": ["link_click"],
    "lpv": ["omni_landing_page_view", "landing_page_view"],
    "lead": ["lead", "offsite_conversion.fb_pixel_lead", "onsite_web_lead"],
    "view_content": ["omni_view_content", "offsite_conversion.fb_pixel_view_content", "view_content"],
    "add_to_cart": ["omni_add_to_cart", "offsite_conversion.fb_pixel_add_to_cart", "add_to_cart"],
    "checkout": ["omni_initiated_checkout", "offsite_conversion.fb_pixel_initiate_checkout", "initiate_checkout"],
    "purchase": ["omni_purchase", "offsite_conversion.fb_pixel_purchase", "purchase"],
}
FUNNEL_KEYS = list(STEPS) + ["purchase_value"]


def get(path, params):
    url = f"https://graph.facebook.com/{API}/{path}?" + urllib.parse.urlencode(params)
    rows = []
    while url:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {TOKEN}"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                body = json.load(r)
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")
            try:
                msg = json.loads(msg)["error"]["message"]
            except Exception:
                pass
            sys.exit(f"Meta API error on {path}: {e.code} {msg}")
        rows += body.get("data", [])
        url = body.get("paging", {}).get("next")
    return rows


def pick(items, names):
    found = {i["action_type"]: float(i["value"]) for i in (items or [])}
    for n in names:
        if n in found:
            return found[n]
    return 0.0


def summarize(row):
    out = {"spend": round(float(row.get("spend", 0) or 0), 2)}
    for k, names in STEPS.items():
        out[k] = int(round(pick(row.get("actions"), names)))
    out["purchase_value"] = round(pick(row.get("action_values"), STEPS["purchase"]), 2)
    return out


def add(a, b):
    out = dict(a)
    for k in ["spend"] + FUNNEL_KEYS:
        out[k] = round(out.get(k, 0) + b.get(k, 0), 2) if k in ("spend", "purchase_value") else out.get(k, 0) + b.get(k, 0)
    return out


def tr(since, until):
    return json.dumps({"since": since, "until": until})


def main():
    if not TOKEN:
        sys.exit("META_ACCESS_TOKEN is not set. Add it under Settings > Secrets and variables > Actions.")
    cfg = json.load(open(os.path.join(ROOT, "config.json")))
    tz = ZoneInfo(cfg["timezone"])
    now_local = datetime.now(tz)
    today = now_local.date()
    y, m = map(int, cfg["month"].split("-"))
    month_start = date(y, m, 1)
    month_end = date(y, m, calendar.monthrange(y, m)[1])
    until = min(today, month_end).isoformat()
    act = f"act_{cfg['ad_account_id']}"
    ins = {"fields": "campaign_id,campaign_name,spend,actions,action_values", "use_unified_attribution_setting": "true"}

    # Account by day: spend, purchases, sales
    by_day = {}
    for r in get(f"{act}/insights", {**ins, "level": "account", "time_increment": "1",
                                      "time_range": tr(month_start.isoformat(), until)}):
        s = summarize(r)
        by_day[r["date_start"]] = {"spend": s["spend"], "purchases": s["purchase"], "value": s["purchase_value"]}

    # Every campaign by day, so BFCM spend can be split out of each day
    bfcm_ids = {c for p in cfg["phases"].values() for c in p["campaign_ids"]}
    bfcm_by_day = {}
    for r in get(f"{act}/insights", {**ins, "level": "campaign", "time_increment": "1",
                                      "time_range": tr(month_start.isoformat(), until)}):
        if r["campaign_id"] in bfcm_ids:
            bfcm_by_day[r["date_start"]] = bfcm_by_day.get(r["date_start"], 0) + float(r.get("spend", 0) or 0)

    days, d = [], month_start
    while d <= min(today, month_end):
        k = d.isoformat()
        row = by_day.get(k, {"spend": 0.0, "purchases": 0, "value": 0.0})
        days.append({"date": k, **row, "bfcm": round(bfcm_by_day.get(k, 0), 2)})
        d = date.fromordinal(d.toordinal() + 1)

    # Campaign totals for the month, with status
    status = {c["id"]: c for c in get(f"{act}/campaigns", {
        "fields": "id,name,effective_status,daily_budget,stop_time", "limit": "200"})}
    kinds = cfg.get("campaign_kinds", {})
    campaigns = []
    for r in get(f"{act}/insights", {**ins, "level": "campaign", "time_range": tr(month_start.isoformat(), until)}):
        s = summarize(r)
        if s["spend"] <= 0:
            continue
        c = status.get(r["campaign_id"], {})
        campaigns.append({"id": r["campaign_id"], "name": r["campaign_name"],
                          "status": c.get("effective_status", ""), "stop_time": c.get("stop_time"),
                          "kind": kinds.get(r["campaign_id"], "sales"), **s})
    campaigns.sort(key=lambda c: -c["spend"])

    # Live daily budgets: active ad sets (ABO) plus active campaigns with a campaign budget (CBO).
    now_utc = datetime.now(timezone.utc)
    def ended(t):
        return bool(t) and datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc) < now_utc
    adsets_all = get(f"{act}/adsets", {"fields": "id,name,campaign_id,effective_status,daily_budget,end_time",
                                       "limit": "300", "effective_status": json.dumps(["ACTIVE"])})
    live_camps = {cid: c for cid, c in status.items() if c.get("effective_status") == "ACTIVE" and not ended(c.get("stop_time"))}
    items = []
    for cid, c in live_camps.items():
        if c.get("daily_budget"):
            items.append({"name": c["name"], "campaign_id": cid, "daily_budget": int(c["daily_budget"]) / 100, "level": "campaign"})
    for a in adsets_all:
        if a.get("daily_budget") and a["campaign_id"] in live_camps and not ended(a.get("end_time")):
            items.append({"name": a["name"], "id": a["id"], "campaign_id": a["campaign_id"],
                          "daily_budget": int(a["daily_budget"]) / 100, "level": "adset"})
    sale_ids = set(cfg["phases"]["p3"]["campaign_ids"])
    sale = round(sum(i["daily_budget"] for i in items if i["campaign_id"] in sale_ids), 2)
    total = round(sum(i["daily_budget"] for i in items), 2)

    # Phases: funnel totals across the phase's campaigns
    phases = {}
    adset_meta = {a["id"]: a for a in adsets_all}
    for key, p in cfg["phases"].items():
        if date.fromisoformat(p["since"]) > today:
            phases[key] = {"started": False, **summarize({})}
            continue
        pu = min(date.fromisoformat(p["until"]), today).isoformat()
        tot, per_camp = summarize({}), []
        for cid in p["campaign_ids"]:
            rows = get(f"{cid}/insights", {**ins, "time_range": tr(p["since"], pu)})
            s = summarize(rows[0] if rows else {})
            tot = add(tot, s)
            per_camp.append({"id": cid, "name": status.get(cid, {}).get("name", cid), **s})
        ph = {"started": True, **tot, "campaigns": per_camp}
        if key == "p3":
            per_day = {}
            for cid in p["campaign_ids"]:
                for r in get(f"{cid}/insights", {**ins, "time_range": tr(p["since"], pu), "time_increment": "1"}):
                    per_day[r["date_start"]] = add(per_day.get(r["date_start"], summarize({})), summarize(r))
            ph["days"] = [{"date": k, **v} for k, v in sorted(per_day.items())]
            ads = []
            for cid in p["campaign_ids"]:
                for r in get(f"{cid}/insights", {**ins, "level": "adset", "fields": ins["fields"] + ",adset_id,adset_name",
                                                  "time_range": tr(p["since"], pu)}):
                    a = adset_meta.get(r["adset_id"], {})
                    ads.append({"id": r["adset_id"], "name": r["adset_name"], "campaign_id": cid,
                                "status": a.get("effective_status", "OFF") if a else "OFF",
                                "daily_budget": int(a["daily_budget"]) / 100 if a.get("daily_budget") else None,
                                **summarize(r)})
            ph["adsets"] = sorted(ads, key=lambda a: -a["spend"])
        phases[key] = ph

    data = {
        "updated_at": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "source": "Meta Ads Manager",
        "config": {k: cfg[k] for k in ("client", "repo", "ad_account_id", "timezone", "tz_label", "month",
                                       "roas_target", "sale_start", "sale_end", "phases", "adset_labels", "notes",
                                       "day_notes", "timeline_start")},
        "daily": days,
        "campaigns": campaigns,
        "budget": {"total": total, "sale": sale, "other": round(total - sale, 2), "items": items},
        "phases": phases,
    }
    with open(os.path.join(ROOT, "data.json"), "w") as f:
        json.dump(data, f, indent=1)
    spent = sum(x["spend"] for x in days)
    print(f"OK: month spend ${spent:,.2f}, live budget ${total:,.2f}/day, through {until}")


if __name__ == "__main__":
    main()
