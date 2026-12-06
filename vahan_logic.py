"""Calculations for the Vahan Rajasthan two-wheeler dashboard (no Streamlit here, so it can be tested).

Data comes from the Supabase function public.vahan_app_data():
  rows: [month 'YYYY-MM', office_code, maker, fuel, registrations]
  offices: [{code, office, town, hub}]
  status: {last_refresh, data_date 'YYYY-MM-DD' (IST date of the latest Vahan pull), jobs_left, portal_total, office_total}

Rules (same as the Claude dashboard):
- Financial year runs April-March; FY 2026 = Apr 2026 - Mar 2027.
- Every filter is a list; an empty list means "all".
- Change vs last FY needs exactly one FY picked. It compares the selected months with the same
  months a year earlier; the month in progress counts to date against the full month last year.
- Pro-rata: the month in progress (month of the latest pull) is scaled to a full month at its
  daily average so far: to-date / day of the pull x days in month (e.g. 23 Nov: / 23 x 30).
- Growth over last month (MoM): the latest selected month vs the calendar month before it
  (whatever the month filter). If the latest month is in progress it counts to date, and
  "MoM pro-rata" uses its pro-rata figure instead.
"""
from __future__ import annotations

import calendar
from dataclasses import dataclass, field

import pandas as pd

MONTH_NAMES = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
FY_MONTHS = [4, 5, 6, 7, 8, 9, 10, 11, 12, 1, 2, 3]


def fy_label(fy: int) -> str:
    return f"FY {fy}-{(fy + 1) % 100:02d}"


def month_label(key: str) -> str:
    y, m = key.split("-")
    return f"{MONTH_NAMES[int(m)]} {y}"


def fy_of(year: int, month: int) -> int:
    return year if month >= 4 else year - 1


def prev_month_key(key: str) -> str:
    y, m = int(key[:4]), int(key[5:7])
    return f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"


def fy_month_keys(fy: int) -> list[tuple[str, int]]:
    """[(YYYY-MM, calendar month)] for the 12 months of a financial year, April first."""
    return [(f"{fy if m >= 4 else fy + 1}-{m:02d}", m) for m in FY_MONTHS]


def build_frame(payload: dict) -> pd.DataFrame:
    rows = payload.get("rows") or []
    df = pd.DataFrame(rows, columns=["month", "office_code", "maker", "fuel", "regs"])
    offices = pd.DataFrame(payload.get("offices") or [], columns=["code", "office", "town", "hub"])
    df = df.merge(offices.rename(columns={"code": "office_code"}), on="office_code", how="left")
    df["regs"] = pd.to_numeric(df["regs"], errors="coerce").fillna(0).astype(int)
    df["year"] = df["month"].str[:4].astype(int)
    df["cal_month"] = df["month"].str[5:7].astype(int)
    df["fy"] = [fy_of(y, m) for y, m in zip(df["year"], df["cal_month"])]
    return df


@dataclass
class Filters:
    hubs: list[str] = field(default_factory=list)
    towns: list[str] = field(default_factory=list)
    rtos: list[str] = field(default_factory=list)
    fys: list[int] = field(default_factory=list)
    months: list[int] = field(default_factory=list)
    fuels: list[str] = field(default_factory=list)


@dataclass
class Progress:
    month: str          # month in progress, YYYY-MM
    elapsed: int | None
    days: int | None

    @property
    def factor(self) -> float:
        if self.elapsed and self.days and self.elapsed < self.days:
            return self.days / self.elapsed
        return 1.0


def progress_from(status: dict, df: pd.DataFrame) -> Progress:
    dd = (status or {}).get("data_date")
    if dd:
        y, m, d = int(dd[:4]), int(dd[5:7]), int(dd[8:10])
        return Progress(f"{y}-{m:02d}", d, calendar.monthrange(y, m)[1])
    return Progress(df["month"].max() if len(df) else "", None, None)


class Dash:
    """All figures for one set of filters."""

    def __init__(self, df: pd.DataFrame, f: Filters, prog: Progress):
        self.df, self.f, self.prog = df, f, prog
        self.all_fys = sorted(df["fy"].unique().tolist()) if len(df) else []
        self.fys = sorted(f.fys) if f.fys else self.all_fys
        self.single = len(self.fys) == 1
        self.latest = df["month"].max() if len(df) else ""
        self.ly_loaded = self.single and bool((df["fy"] == self.fys[0] - 1).any())
        # selected month keys, up to the latest loaded month
        self.sel = sorted(
            (k, m) for fy in self.fys for k, m in fy_month_keys(fy)
            if (not f.months or m in f.months) and k <= self.latest
        )
        self.sel_cal = {m for _, m in self.sel}
        self.pm_in = any(k == prog.month for k, _ in self.sel)
        # growth over last month: latest selected month vs the month before it
        self.focus = self.sel[-1][0] if self.sel else None
        self.prev = prev_month_key(self.focus) if self.focus else None
        self.focus_in_progress = self.focus is not None and self.focus == prog.month
        self.prev_loaded = self.prev is not None and bool((df["month"] == self.prev).any())

    # --- slicing -------------------------------------------------------
    def _slice(self, geo=True, rto=True, fuel=True, months=True) -> pd.DataFrame:
        d, f = self.df, self.f
        mask = pd.Series(True, index=d.index)
        if geo and f.hubs:
            mask &= d["hub"].isin(f.hubs)
        if geo and f.towns:
            mask &= d["town"].isin(f.towns)
        if rto and f.rtos:
            mask &= d["office_code"].isin(f.rtos)
        if fuel and f.fuels:
            mask &= d["fuel"].isin(f.fuels)
        if months and f.months:
            mask &= d["cal_month"].isin(f.months)
        return d[mask]

    def _compare(self, d: pd.DataFrame, by: str | None, dm: pd.DataFrame | None = None) -> pd.DataFrame:
        """regs, regs_pm, regs_pr, regs_ly, share, change, change_pr, plus month-on-month
        (regs_fm, regs_prev, mom, mom_pr) grouped by `by` (or one row).
        `dm` is the same slice without the month filter, for the previous month."""
        key = by or "_all"
        d = d.assign(_all="All") if by is None else d
        if dm is None:
            dm = d
        elif by is None:
            dm = dm.assign(_all="All")
        cur = d[d["fy"].isin(self.fys)]
        out = cur.groupby(key)["regs"].sum().rename("regs").to_frame()
        out["regs_pm"] = cur[cur["month"] == self.prog.month].groupby(key)["regs"].sum()
        if self.single:
            ly = d[(d["fy"] == self.fys[0] - 1) & d["cal_month"].isin(self.sel_cal)]
            out = out.join(ly.groupby(key)["regs"].sum().rename("regs_ly"), how="outer")
        else:
            out["regs_ly"] = pd.NA
        out = out.fillna({"regs": 0, "regs_pm": 0})
        out["regs_pr"] = (out["regs"] + out["regs_pm"] * (self.prog.factor - 1)).round().astype(int)
        total = out["regs"].sum()
        out["share"] = out["regs"] / total if total else pd.NA
        if self.ly_loaded:
            ly_ = pd.to_numeric(out["regs_ly"], errors="coerce").fillna(0)
            out["regs_ly"] = ly_.astype(int)
            out["change"] = (out["regs"] / ly_.where(ly_ > 0)) - 1
            out["change_pr"] = (out["regs_pr"] / ly_.where(ly_ > 0)) - 1
        else:
            out["regs_ly"] = pd.NA
            out["change"] = pd.NA
            out["change_pr"] = pd.NA
        # month on month
        if self.focus and self.prev_loaded:
            fm = dm[dm["month"] == self.focus].groupby(key)["regs"].sum()
            pv = dm[dm["month"] == self.prev].groupby(key)["regs"].sum()
            out["regs_fm"] = fm.reindex(out.index).fillna(0).astype(int)
            out["regs_prev"] = pv.reindex(out.index).fillna(0).astype(int)
            base = out["regs_prev"].where(out["regs_prev"] > 0)
            f = self.prog.factor if self.focus_in_progress else 1.0
            out["mom"] = out["regs_fm"] / base - 1
            out["mom_pr"] = (out["regs_fm"] * f) / base - 1
        else:
            out["regs_fm"] = pd.NA
            out["regs_prev"] = pd.NA
            out["mom"] = pd.NA
            out["mom_pr"] = pd.NA
        out = out[(out["regs"] > 0) | (pd.to_numeric(out["regs_ly"], errors="coerce").fillna(0) > 0)]
        out["regs"] = out["regs"].astype(int)
        return out.sort_values("regs", ascending=False)

    # --- figures -------------------------------------------------------
    def kpi(self) -> dict:
        t = self._compare(self._slice(), None, self._slice(months=False))
        row = t.iloc[0].to_dict() if len(t) else {"regs": 0, "regs_pr": 0, "regs_ly": pd.NA, "change": pd.NA, "change_pr": pd.NA, "regs_pm": 0,
                                                  "regs_fm": pd.NA, "regs_prev": pd.NA, "mom": pd.NA, "mom_pr": pd.NA}
        d = self._slice()
        pm_mtd = int(d[(d["month"] == self.prog.month) & d["fy"].isin(self.fys)]["regs"].sum()) if self.pm_in else None
        ly_key = f"{int(self.prog.month[:4]) - 1}{self.prog.month[4:]}" if self.prog.month else ""
        pm_ly = int(d[d["month"] == ly_key]["regs"].sum()) if self.pm_in and (self.df["month"] == ly_key).any() else None
        pm_pr = round(pm_mtd * self.prog.factor) if pm_mtd is not None else None
        nan = lambda v: None if v is pd.NA or (isinstance(v, float) and pd.isna(v)) else v
        return {
            "regs": int(row["regs"]), "regs_pr": int(row["regs_pr"]),
            "regs_ly": nan(row.get("regs_ly")), "change": nan(row.get("change")), "change_pr": nan(row.get("change_pr")),
            "no_cmp": "" if nan(row.get("change")) is not None else ("multi" if not self.single else "ly"),
            "first": self.sel[0][0] if self.sel else None, "last": self.sel[-1][0] if self.sel else None,
            "n_months": len(self.sel), "pm_in": self.pm_in,
            "pm_mtd": pm_mtd, "pm_pr": pm_pr, "pm_ly": pm_ly,
            "pm_change": (pm_mtd / pm_ly - 1) if pm_mtd is not None and pm_ly else None,
            "pm_change_pr": (pm_pr / pm_ly - 1) if pm_pr is not None and pm_ly else None,
            "focus": self.focus, "prev": self.prev, "focus_in_progress": self.focus_in_progress,
            "fm": nan(row.get("regs_fm")),
            "fm_pr": round(nan(row.get("regs_fm")) * self.prog.factor) if self.focus_in_progress and nan(row.get("regs_fm")) is not None else nan(row.get("regs_fm")),
            "prev_v": nan(row.get("regs_prev")),
            "mom": nan(row.get("mom")), "mom_pr": nan(row.get("mom_pr")),
        }

    def trend(self) -> pd.DataFrame:
        """Latest selected FY by month (ignores the month filter), with the year before and pro-rata."""
        fy = max(self.fys) if self.fys else 0
        d = self._slice(months=False)
        by_month = d.groupby("month")["regs"].sum()
        loaded = set(self.df["month"].unique())
        out = []
        for key, m in fy_month_keys(fy):
            ly_key = f"{int(key[:4]) - 1}{key[4:]}"
            cur = int(by_month.get(key, 0)) if key <= self.latest else None
            prog = key == self.prog.month
            out.append({
                "month": key, "label": MONTH_NAMES[m], "cal_month": m, "fy": fy,
                "regs": cur, "regs_pr": round(cur * self.prog.factor) if prog and cur is not None else None,
                "regs_ly": int(by_month.get(ly_key, 0)) if ly_key in loaded else None,
                "in_progress": prog, "picked": (not self.f.months) or m in self.f.months,
            })
        return pd.DataFrame(out)

    def by_hub(self) -> pd.DataFrame:
        return self._compare(self._slice(geo=False, rto=False), "hub", self._slice(geo=False, rto=False, months=False)).reset_index()

    def by_rto(self) -> pd.DataFrame:
        t = self._compare(self._slice(rto=False), "office_code", self._slice(rto=False, months=False))
        info = self.df.drop_duplicates("office_code").set_index("office_code")[["office", "town", "hub"]]
        return t.join(info).reset_index()

    def by_fuel(self) -> pd.DataFrame:
        return self._compare(self._slice(fuel=False), "fuel", self._slice(fuel=False, months=False)).reset_index()

    def makers(self) -> pd.DataFrame:
        t = self._compare(self._slice(), "maker", self._slice(months=False)).reset_index()
        t.insert(0, "rank", range(1, len(t) + 1))
        return t

    def rto_makers(self, code: str) -> pd.DataFrame:
        """Makers within one RTO for the current year/month/fuel filters (share is within that RTO)."""
        f = Filters(hubs=[], towns=[], rtos=[code], fys=self.f.fys, months=self.f.months, fuels=self.f.fuels)
        return Dash(self.df, f, self.prog).makers()

    def all_rto_makers(self) -> pd.DataFrame:
        """Every RTO x maker in the selection (for download): one block of rto_makers() per RTO."""
        info = self.df.drop_duplicates("office_code").set_index("office_code")[["office", "town", "hub"]]
        parts = []
        for code in self.by_rto()["office_code"]:
            m = self.rto_makers(code)
            if len(m):
                m.insert(0, "office_code", code)
                parts.append(m)
        if not parts:
            return pd.DataFrame()
        out = pd.concat(parts, ignore_index=True)
        return out.join(info, on="office_code")


# ---------------------------------------------------------------- town x OEM share
EV_FUELS = ("PURE EV", "ELECTRIC(BOV)")
FUEL_TYPES = ("Petrol", "EV")


def is_ev(fuel) -> bool:
    f = str(fuel or "").strip().upper()
    return f in EV_FUELS or f.startswith("ELECTRIC")


def fuel_type(fuel) -> str:
    """'EV' for PURE EV and ELECTRIC(BOV); everything else (petrol, E20, CNG, flex-fuel...) is 'Petrol'."""
    return "EV" if is_ev(fuel) else "Petrol"


def is_petrol(fuel) -> bool:
    """Petrol fuel type: every fuel except PURE EV and ELECTRIC(BOV)."""
    return not is_ev(fuel)


# segment split: these manufacturers take the uploaded town ratios; every other maker is put 100% in OTHERS_SEGMENT
SEGMENT_OEMS = (
    "HERO MOTOCORP LTD", "HONDA MOTORCYCLE AND SCOOTER INDIA (P) LTD", "TVS MOTOR COMPANY LTD", "BAJAJ AUTO LTD",
    "ROYAL-ENFIELD (UNIT OF EICHER LTD)", "INDIA YAMAHA MOTOR PVT LTD", "SUZUKI MOTORCYCLE INDIA PVT LTD",
)
OTHERS_SEGMENT = "S2"


def town_oem(dash: "Dash") -> pd.DataFrame:
    """Long table: town, maker, regs, share (within the town), town_total — for the current filters."""
    d = dash._slice()
    d = d[d["fy"].isin(dash.fys)]
    d = d.assign(regs_pm=d["regs"].where(d["month"] == dash.prog.month, 0) if dash.pm_in else 0)
    g = d.groupby(["town", "maker"], as_index=False)[["regs", "regs_pm"]].sum()
    g = g[g["regs"] > 0]
    tot = g.groupby("town")["regs"].transform("sum")
    g["town_total"] = tot
    g["share"] = g["regs"] / tot
    return g.sort_values(["town_total", "regs"], ascending=[False, False]).reset_index(drop=True)


def town_oem_pivot(long: pd.DataFrame, top_n: int = 8, values: str = "share") -> pd.DataFrame:
    """Towns down, the top-N makers (by volume in the selection) across, then Others and Total."""
    if long.empty:
        return pd.DataFrame()
    top = long.groupby("maker")["regs"].sum().sort_values(ascending=False).head(top_n).index.tolist()
    lg = long.assign(col=long["maker"].where(long["maker"].isin(top), "Others"))
    p = lg.pivot_table(index="town", columns="col", values="regs", aggfunc="sum", fill_value=0)
    cols = top + (["Others"] if "Others" in p.columns else [])
    p = p.reindex(columns=cols, fill_value=0)
    total = p.sum(axis=1)
    p = p.loc[total.sort_values(ascending=False).index]
    total = total.loc[p.index]
    # all-towns row first
    all_row = p.sum(axis=0).to_frame().T
    all_row.index = ["All towns"]
    p = pd.concat([all_row, p])
    total = pd.concat([pd.Series([total.sum()], index=["All towns"]), total])
    if values == "share":
        p = p.div(total.where(total > 0), axis=0)
    p.insert(0, "Total", total.astype(int))
    return p.reset_index().rename(columns={"index": "Town"})


# ---------------------------------------------------------------- segment split from uploaded ratios
def _norm(s: str) -> str:
    return " ".join(str(s or "").upper().replace(".", " ").split())


def clean_ratios(raw: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """Tidy an uploaded ratio sheet. Returns (town, oem, segment, ratio as a fraction) and notes.
    Columns are matched by name (Town, OEM/Maker/Manufacturer optional, Segment, Ratio/Share/%).
    Ratios may be fractions (0.4) or percentages (40); each town (or town+OEM) group is scaled to 100%."""
    notes: list[str] = []
    raw = raw.dropna(axis=1, how="all")
    raw = raw.loc[:, [not str(c).startswith("Unnamed") for c in raw.columns]]
    cols = {c: _norm(c) for c in raw.columns}
    pick = lambda *names: next((c for c, n in cols.items() if any(n == x or n.startswith(x) for x in names)), None)
    c_town, c_seg = pick("TOWN", "CITY"), pick("SEGMENT", "SEG")
    c_oem = pick("OEM", "MAKER", "MANUFACTURER", "BRAND")
    c_ratio = pick("RATIO", "SHARE", "%", "PERCENT", "SPLIT", "MIX")
    if c_town and not (c_seg and c_ratio):
        # wide sheet: one row per town (+ OEM), one column per segment
        words = ("REG", "TOTAL", "VOLUME", "NOTE", "REMARK", "VAHAN")   # info columns, e.g. "Petrol regs FY26-27", "Total %"
        lead = ("HUB", "RTO", "S NO", "SR", "SL", "#")
        is_info = lambda n: any(t.startswith(w) for t in n.split() for w in words) or any(n == x or n.startswith(x + " ") for x in lead)
        seg_cols = [c for c, n in cols.items() if c not in (c_town, c_oem) and not is_info(n)]
        if not seg_cols:
            raise ValueError("The sheet needs a Town column and one column per segment (or Town, Segment and Ratio columns).")
        base = raw[[c_town] + ([c_oem] if c_oem else []) + seg_cols]
        raw = base.melt(id_vars=[c_town] + ([c_oem] if c_oem else []), value_vars=seg_cols, var_name="Segment", value_name="Ratio")
        raw["Segment"] = raw["Segment"].astype(str).str.strip()
        cols = {c: _norm(c) for c in raw.columns}
        c_seg, c_ratio = "Segment", "Ratio"
    if not (c_town and c_seg and c_ratio):
        raise ValueError("The sheet needs columns named Town, Segment and Ratio (OEM is optional).")
    df = pd.DataFrame({
        "town": raw[c_town].astype(str).str.strip(),
        "oem": raw[c_oem].fillna("").astype(str).str.strip() if c_oem else "",
        "segment": raw[c_seg].astype(str).str.strip(),
        "ratio": pd.to_numeric(raw[c_ratio].astype(str).str.replace("%", "", regex=False).str.strip(), errors="coerce"),
    })
    default_names = {"nan", "none", "all", "all makers", "all other makers", "all others", "other makers", "default", "*", "-"}
    df.loc[df["oem"].str.lower().isin(default_names), "oem"] = ""
    df = df[(df["town"] != "") & (df["town"].str.lower() != "nan") & (df["segment"] != "") & df["ratio"].notna()]
    bad = df[df["ratio"] < 0]
    if len(bad):
        notes.append(f"{len(bad)} negative ratios were dropped.")
        df = df[df["ratio"] >= 0]
    df = df.groupby(["town", "oem", "segment"], as_index=False)["ratio"].sum()
    df["ratio"] = df["ratio"].astype(float)
    sums = df.groupby(["town", "oem"])["ratio"].transform("sum")
    pct_groups = sums > 1.5  # written as percentages
    df.loc[pct_groups, "ratio"] = df.loc[pct_groups, "ratio"] / 100
    sums = df.groupby(["town", "oem"])["ratio"].transform("sum")
    off = df.loc[(sums - 1).abs() > 0.02, ["town", "oem"]].drop_duplicates()
    if len(off):
        sample = ", ".join((r.town + (f" / {r.oem}" if r.oem else "")) for r in off.head(5).itertuples())
        notes.append(f"{len(off)} town groups didn't add up to 100% and were scaled to 100% ({sample}{'…' if len(off) > 5 else ''}).")
    df["ratio"] = df["ratio"] / sums.where(sums > 0)
    df = df[df["ratio"].notna()]
    return df.reset_index(drop=True), notes


def segment_split(dash: "Dash", ratios: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """Split each town x maker's registrations into segments.
    A ratio row with an OEM applies to makers whose Vahan name matches it (e.g. 'Hero' -> HERO MOTOCORP LTD);
    otherwise the town's rows with a blank OEM apply. Towns without ratios go to 'Unassigned'."""
    notes: list[str] = []
    long = town_oem(dash)
    if long.empty:
        return pd.DataFrame(columns=["town", "maker", "segment", "regs", "regs_pm"]), notes
    if ratios is None or ratios.empty:
        listed = {_norm(m) for m in SEGMENT_OEMS}
        seg = long["maker"].map(lambda m: "Unassigned" if _norm(m) in listed else OTHERS_SEGMENT)
        out = long[["town", "maker", "regs", "regs_pm"]].assign(segment=seg)
        return out, ["No segment ratios uploaded yet."]
    r = ratios.copy()
    r["town_n"], r["oem_n"] = r["town"].map(_norm), r["oem"].map(_norm)
    by_town = {t: g for t, g in r.groupby("town_n")}
    unknown_towns = sorted(set(r["town"]) - set(dash.df["town"].dropna()), key=str)
    if unknown_towns:
        notes.append("Towns in the sheet that aren't in the RTO mapping: " + ", ".join(unknown_towns[:8]) + ("…" if len(unknown_towns) > 8 else ""))
    parts, missing, no_default = [], set(), set()
    listed = {_norm(m) for m in SEGMENT_OEMS}
    for row in long.itertuples(index=False):
        town, maker, regs, rpm = row.town, row.maker, row.regs, row.regs_pm
        if _norm(maker) not in listed:
            parts.append((town, maker, OTHERS_SEGMENT, float(regs), float(rpm)))
            continue
        g = by_town.get(_norm(town))
        if g is None:
            missing.add(town)
            parts.append((town, maker, "Unassigned", float(regs), float(rpm)))
            continue
        mk = _norm(maker)
        oem_rows = g[g["oem_n"] != ""]
        hit = oem_rows[[bool(o) and (mk == o or mk.startswith(o + " ") or o in mk) for o in oem_rows["oem_n"]]]
        if len(hit):
            best = hit.loc[hit["oem_n"].str.len().idxmax(), "oem_n"]
            use = hit[hit["oem_n"] == best]
        else:
            use = g[g["oem_n"] == ""]
        if use.empty:
            no_default.add(town)
            parts.append((town, maker, "Unassigned", float(regs), float(rpm)))
            continue
        for s in use.itertuples():
            parts.append((town, maker, s.segment, float(regs) * float(s.ratio), float(rpm) * float(s.ratio)))
    if missing:
        notes.append(f"No ratios for {len(missing)} town(s), shown as Unassigned: " + ", ".join(sorted(missing)[:8]) + ("…" if len(missing) > 8 else ""))
    if no_default:
        notes.append(f"Some of the {len(SEGMENT_OEMS)} listed makers have no ratios in these towns, so they show as Unassigned: "
                     + ", ".join(sorted(no_default)[:8]) + ("…" if len(no_default) > 8 else ""))
    out = pd.DataFrame(parts, columns=["town", "maker", "segment", "regs", "regs_pm"])
    return out, notes
