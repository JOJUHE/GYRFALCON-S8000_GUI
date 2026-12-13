"""Gyrfalcon S8000 - cell comparison and cell history (HTML reports).

Zellvergleich: discharge curves and key figures of several logs side by
side (e.g. two brands of 1.5 V Li-ion cells), first used for the report
Hixon 3500 mWh / Dregin 3600 mWh of 11.12.2026.

Zellhistorie: all runs of one cell ID from zusammenfassung.csv with the
course of capacity, energy and internal resistance.

The reports are written into the log folder and opened in the browser;
a PDF is made with the print function of the browser.
"""

import csv
import datetime
import html
import math
import os
import statistics
import tkinter as tk
import webbrowser
import pathlib
from tkinter import filedialog, messagebox, ttk

import s8000_core as core

SCRIPT_VERSION = "01.00R000"
SCRIPT_DATE = "12.12.2026"
AI_CREDITS_USED = 13140

TITLE = "Gyrfalcon S8000 Auswertung"
COLORS = ["#1f5fbf", "#d9822b", "#2e8b57", "#8e44ad", "#c0392b",
          "#16a085", "#7f8c8d", "#b7950b"]
# a sample belongs to a discharge stage below this current
DISCHARGE_A = -0.02
REST_MINUTES = 16
CUT_OFF_V = 0.3
CSS = ("body{font-family:Segoe UI,Arial,sans-serif;margin:28px;color:#222;"
       "max-width:960px}h1{font-size:21px;margin-bottom:4px}h2{font-size:"
       "16px;margin-top:26px}table{border-collapse:collapse;width:100%}"
       "th,td{border:1px solid #bbb;padding:4px 8px;font-size:13px;"
       "text-align:left;vertical-align:top}thead th{background:#eef2f7}"
       "td.n{color:#666;font-size:12px}li{margin:5px 0}.small{font-size:"
       "11px;color:#666}@media print{body{margin:10mm}h2{page-break-after:"
       "avoid}svg{page-break-inside:avoid}}")


def num(text):
    text = (text or "").strip()
    return float(text.replace(",", ".")) if text else 0.0


def fmt(value, digits=0):
    if value is None:
        return "-"
    return ("%.*f" % (digits, value)).replace(".", ",")


def read_log(path):
    """Rows of a cell log CSV as dicts."""
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f, delimiter=";"))[1:]
    data = []
    for row in rows:
        if len(row) < core.CSV_MIN_COLUMNS:
            continue
        data.append({
            "t": datetime.datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S"),
            "v": num(row[2]), "a": num(row[3]), "mah": num(row[4]),
            "mwh": num(row[5]), "status": row[7],
            "phase": row[12] if len(row) > 12 else ""})
    return data


def read_summary(log_dir):
    """Lines of zusammenfassung.csv (newest first) with the folder."""
    path = os.path.join(log_dir, core.SUMMARY_NAME)
    if not os.path.exists(path):
        return []
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = [dict(r, _dir=log_dir)
                for r in csv.DictReader(f, delimiter=";")]
    return sorted(rows, key=lambda r: r.get("Start", ""), reverse=True)


def nominal_of(row):
    """Nominal energy from a summary line (energy / percent), or None."""
    pct = num(row.get("Energie_Prozent"))
    mwh = num(row.get("Entladeenergie_mWh"))
    return round(mwh * 100.0 / pct) if pct > 0 and mwh > 0 else None


def last_discharge(data):
    """Indexes of the last contiguous discharge stage."""
    indexes = [i for i, d in enumerate(data) if d["a"] < DISCHARGE_A]
    if not indexes:
        return []
    block = [indexes[-1]]
    for i in reversed(indexes[:-1]):
        if i != block[-1] - 1:
            break
        block.append(i)
    return list(reversed(block))


def analyse(path, name, nominal=None):
    """Key figures and curves of the last discharge stage of a log."""
    data = read_log(path)
    block = last_discharge(data)
    if len(block) < 3:
        raise ValueError("%s: kein Entladeabschnitt im Protokoll" % name)
    dis = [data[i] for i in block]
    start = dis[0]["t"]
    before = [d for d in data[:block[0]]
              if abs(d["a"]) < 0.02 and d["status"] != "Empty"
              and d["v"] > CUT_OFF_V]
    after = data[block[-1] + 1:]
    cell = {"name": name, "file": os.path.basename(path), "date": start,
            "nominal": nominal}
    cell["idle_v"] = before[-1]["v"] if before else None
    cell["current"] = statistics.mean(d["a"] for d in dis)
    cell["curve"] = [((d["t"] - start).total_seconds() / 3600.0, d["v"],
                      abs(d["mwh"])) for d in dis]
    cell["minutes"] = (dis[-1]["t"] - start).total_seconds() / 60.0
    cell["mwh"] = max(abs(d["mwh"]) for d in dis)
    cell["mah"] = max(abs(d["mah"]) for d in dis)
    cell["pct"] = 100.0 * cell["mwh"] / nominal if nominal else None
    cell["mean_v"] = statistics.mean(d["v"] for d in dis)
    count = len(dis)
    mid = [d["v"] for d in dis[int(count * 0.2):int(count * 0.8)]] \
        or [d["v"] for d in dis]
    cell["mid_lo"], cell["mid_hi"] = min(mid), max(mid)
    cell["spread_mv"] = 1000.0 * (cell["mid_hi"] - cell["mid_lo"])
    cell["end_v"] = dis[-1]["v"]
    nxt = after[0] if after else None
    cell["cut_off"] = nxt is not None and (nxt["status"] == "Empty"
                                           or nxt["v"] < CUT_OFF_V)
    rest = []
    for d in after:
        # the rest ends with the next charge or a 0 V activation (the
        # charger reports 0 A there, but the inner cell voltage)
        if abs(d["a"]) >= 0.02 or d["status"] == core.ACTIVATION_STATUS \
                or d["phase"] in ("activate", "wake") \
                or (d["t"] - dis[-1]["t"]).total_seconds() \
                > REST_MINUTES * 60:
            break
        rest.append(d)
    cell["rest"] = [((d["t"] - dis[-1]["t"]).total_seconds() / 60.0, d["v"])
                    for d in rest]
    cell["rest_v"] = rest[-1]["v"] if rest else None
    charge = [d for d in after if d["a"] > 0.05]
    cell["recharge"] = None
    if charge:
        cell["recharge"] = (
            (charge[-1]["t"] - charge[0]["t"]).total_seconds() / 60.0,
            max(d["mwh"] for d in charge),
            statistics.mean(d["a"] for d in charge))
    return cell


def nice_ticks(lo, hi, count=8):
    """Round tick values covering lo..hi (about count steps)."""
    span = max(hi - lo, 1e-9)
    raw = span / count
    magnitude = 10 ** math.floor(math.log10(raw))
    step = next(m * magnitude for m in (1, 2, 2.5, 5, 10)
                if m * magnitude >= raw)
    first = math.floor(lo / step + 1e-9) * step
    ticks = []
    value = first
    while value <= hi + step * 0.5:
        ticks.append(round(value, 10))
        value += step
    return ticks, step


def chart(title, series, x_label, y_label, x_max, y_lo, y_hi, marks=(),
          hlines=(), width=900, height=340, x_min=0.0, x_step=None,
          dots=False):
    """SVG line chart; series = [(name, color, [(x, y), ...]), ...]."""
    left, right, top, bottom = 62, 20, 34, 46
    pw, ph = width - left - right, height - top - bottom
    if x_step:
        first = math.ceil(x_min / x_step - 1e-9) * x_step
        x_ticks = [first + x_step * i for i in
                   range(int((x_max - first) / x_step + 1e-9) + 1)]
        digits_x = 0 if float(x_step).is_integer() else 1
    else:
        x_ticks, step = nice_ticks(x_min, x_max or 1.0, 10)
        x_max = x_ticks[-1]
        digits_x = 0 if float(step).is_integer() else 2 if step < 0.5 \
            else 1
    y_ticks, step = nice_ticks(y_lo, y_hi if y_hi > y_lo else y_lo + 1.0)
    y_lo, y_hi = y_ticks[0], y_ticks[-1]
    digits_y = 0 if float(step).is_integer() else 2

    def sx(x):
        return left + pw * (x - x_min) / (x_max - x_min)

    def sy(y):
        return top + ph * (1 - (y - y_lo) / (y_hi - y_lo))

    out = ["<svg xmlns='http://www.w3.org/2000/svg' width='%d' height='%d' "
           "font-family='Segoe UI,Arial' font-size='12'>" % (width, height),
           "<text x='%d' y='20' font-size='14' font-weight='bold'>%s</text>"
           % (left, html.escape(title)),
           "<rect x='%d' y='%d' width='%d' height='%d' fill='#fff' "
           "stroke='#999'/>" % (left, top, pw, ph)]
    for y in y_ticks:
        out.append("<line x1='%d' x2='%d' y1='%.1f' y2='%.1f' "
                   "stroke='#eee'/><text x='%d' y='%.1f' text-anchor='end'>"
                   "%s</text>" % (left, left + pw, sy(y), sy(y), left - 6,
                                  sy(y) + 4, fmt(y, digits_y)))
    for x in x_ticks:
        if x < x_min - 1e-9 or x > x_max + 1e-9:
            continue
        out.append("<line x1='%.1f' x2='%.1f' y1='%d' y2='%d' "
                   "stroke='#eee'/><text x='%.1f' y='%d' "
                   "text-anchor='middle'>%s</text>"
                   % (sx(x), sx(x), top, top + ph, sx(x), top + ph + 16,
                      fmt(x, digits_x)))
    for y, label in hlines:
        if y_lo <= y <= y_hi:
            out.append("<line x1='%d' x2='%d' y1='%.1f' y2='%.1f' "
                       "stroke='#c00' stroke-dasharray='5,4'/><text x='%d' "
                       "y='%.1f' fill='#c00'>%s</text>"
                       % (left, left + pw, sy(y), sy(y), left + 6,
                          sy(y) - 4, html.escape(label)))
    for index, (x, color, label) in enumerate(marks):
        if x_min <= x <= x_max:
            out.append("<line x1='%.1f' x2='%.1f' y1='%d' y2='%d' "
                       "stroke='%s' stroke-dasharray='6,4'/><text x='%.1f' "
                       "y='%d' fill='%s' text-anchor='end'>%s</text>"
                       % (sx(x), sx(x), top, top + ph, color, sx(x) - 4,
                          top + 14 + 15 * index, color, html.escape(label)))
    for name, color, points in series:
        if len(points) > 1:
            out.append("<polyline fill='none' stroke='%s' stroke-width='2' "
                       "points='%s'/>" % (color, " ".join(
                           "%.1f,%.1f" % (sx(x), sy(y)) for x, y in points)))
        if dots or len(points) == 1:
            out.extend("<circle cx='%.1f' cy='%.1f' r='4' fill='%s'/>"
                       % (sx(x), sy(y), color) for x, y in points)
    legend_x = left + pw - 220
    for i, (name, color, _) in enumerate(series):
        y = top + ph - 14 - 18 * (len(series) - 1 - i)
        out.append("<line x1='%d' x2='%d' y1='%d' y2='%d' stroke='%s' "
                   "stroke-width='3'/><text x='%d' y='%d'>%s</text>"
                   % (legend_x, legend_x + 24, y, y, color, legend_x + 30,
                      y + 4, html.escape(name)))
    out.append("<text x='%d' y='%d' text-anchor='middle'>%s</text>"
               % (left + pw / 2, height - 8, html.escape(x_label)))
    out.append("<text x='14' y='%d' transform='rotate(-90 14 %d)' "
               "text-anchor='middle'>%s</text>"
               % (top + ph / 2, top + ph / 2, html.escape(y_label)))
    out.append("</svg>")
    return "".join(out)


def findings(cells):
    """Neutral statements derived from the key figures."""
    out = []
    by_energy = sorted(cells, key=lambda c: c["mwh"], reverse=True)

    def energy(c):
        pct = " = %s %% des Aufdrucks" % fmt(c["pct"], 1) \
            if c["pct"] is not None else ""
        return "%s %s mWh%s" % (html.escape(c["name"]), fmt(c["mwh"]), pct)

    out.append("<b>Abgegebene Energie:</b> " + "; ".join(
        energy(c) for c in by_energy) + ".")
    with_pct = [c for c in cells if c["pct"] is not None]
    if len(with_pct) > 1:
        best = max(with_pct, key=lambda c: c["pct"])
        out.append("<b>Bezogen auf den Aufdruck</b> erreicht %s den "
                   "h\u00f6chsten Anteil (%s %%)."
                   % (html.escape(best["name"]), fmt(best["pct"], 1)))
    by_spread = sorted(cells, key=lambda c: c["spread_mv"])
    out.append("<b>Spannungskonstanz</b> zwischen 20 %% und 80 %% der "
               "Entladezeit (kleiner = stabiler): %s." % "; ".join(
                   "%s %s mV" % (html.escape(c["name"]),
                                 fmt(c["spread_mv"])) for c in by_spread))
    for c in cells:
        if c["cut_off"]:
            out.append("<b>%s schaltet am Ende selbst ab</b> (bei %s V "
                       "unter Last, danach 0 V am Ausgang)."
                       % (html.escape(c["name"]), fmt(c["end_v"], 3)))
    idle = [c for c in cells if c["idle_v"] is not None]
    if len(idle) > 1:
        out.append("<b>Leerlaufspannung vor dem Entladen:</b> %s." % "; ".join(
            "%s %s V" % (html.escape(c["name"]), fmt(c["idle_v"], 3))
            for c in idle))
    return out


def compare_html(cells, title="Zellvergleich"):
    """Report with key figures and overlaid curves of analysed cells."""
    for index, cell in enumerate(cells):
        cell["color"] = COLORS[index % len(COLORS)]
    esc = html.escape

    def row(label, values, note=""):
        return ("<tr><th>%s</th>%s<td class='n'>%s</td></tr>"
                % (label, "".join("<td>%s</td>" % v for v in values), note))

    def each(fn):
        return [fn(c) for c in cells]

    rows = [
        row("Nennenergie (Aufdruck)", each(
            lambda c: "%d mWh" % c["nominal"] if c["nominal"] else "-")),
        row("Entladung gemessen am", each(
            lambda c: c["date"].strftime("%d.%m.%Y %H:%M"))),
        row("Entladestrom", each(lambda c: "%s A" % fmt(-c["current"], 2))),
        row("Leerlaufspannung vor dem Entladen", each(
            lambda c: "%s V" % fmt(c["idle_v"], 3) if c["idle_v"] else "-"),
            "ohne Last"),
        row("Abgegebene Energie", each(
            lambda c: "<b>%s mWh</b>" % fmt(c["mwh"]))),
        row("Anteil der Nennenergie", each(
            lambda c: "<b>%s %%</b>" % fmt(c["pct"], 1)
            if c["pct"] is not None else "-")),
        row("Abgegebene Ladung", each(lambda c: "%s mAh" % fmt(c["mah"]))),
        row("Entladedauer", each(lambda c: "%s min" % fmt(c["minutes"]))),
        row("Mittlere Spannung unter Last", each(
            lambda c: "%s V" % fmt(c["mean_v"], 3))),
        row("Spannung zwischen 20 % und 80 % der Entladezeit", each(
            lambda c: "%s \u2013 %s V (%s mV)" % (
                fmt(c["mid_lo"], 3), fmt(c["mid_hi"], 3),
                fmt(c["spread_mv"]))), "kleiner = stabiler"),
        row("Ende der Entladung", each(
            lambda c: "<b>schaltet bei %s V ab</b> (0 V)" % fmt(c["end_v"], 3)
            if c["cut_off"] else "%s V" % fmt(c["end_v"], 3))),
        row("Spannung nach Entladeende (Ruhe)", each(
            lambda c: "%s V nach %s min" % (fmt(c["rest_v"], 3),
                                            fmt(c["rest"][-1][0]))
            if c["rest"] else "-")),
        row("Wiederaufladen", each(
            lambda c: "%s min, %s mWh, %s A" % (
                fmt(c["recharge"][0]), fmt(c["recharge"][1]),
                fmt(c["recharge"][2], 2)) if c["recharge"] else "-")),
    ]
    volts = [v for c in cells for _, v, _ in c["curve"]] + \
        [v for c in cells for _, v in c["rest"]]
    y_lo = max(0.0, round(min(volts) - 0.05, 1))
    y_hi = round(max(volts) + 0.05, 1)
    cut = [c for c in cells if c["curve"]]
    chart_time = chart(
        "Entladespannung \u00fcber der Zeit",
        [(c["name"], c["color"], [(t, v) for t, v, _ in c["curve"]])
         for c in cut], "Zeit in Stunden", "Spannung V",
        max(c["curve"][-1][0] for c in cut) * 1.02, y_lo, y_hi)
    nominals = [c["nominal"] or 0 for c in cells]
    chart_energy = chart(
        "Entladespannung \u00fcber der abgegebenen Energie",
        [(c["name"], c["color"], [(e, v) for _, v, e in c["curve"]])
         for c in cut], "abgegebene Energie in mWh", "Spannung V",
        max([c["mwh"] for c in cells] + nominals) * 1.05, y_lo, y_hi,
        marks=[(c["nominal"], c["color"], "Aufdruck %s" % c["name"])
               for c in cells if c["nominal"]])
    charts = [chart_time, chart_energy]
    if any(c["rest"] for c in cells):
        charts.append(chart(
            "Ausgangsspannung nach Entladeende (ohne Last)",
            [(c["name"], c["color"], [(0.0, c["end_v"])] + c["rest"])
             for c in cells], "Minuten nach Entladeende", "Spannung V",
            REST_MINUTES, 0.0, y_hi))
    head = "".join("<th style='color:%s'>%s</th>" % (c["color"],
                                                     esc(c["name"]))
                   for c in cells)
    return (
        "<!DOCTYPE html><html lang='de'><head><meta charset='utf-8'>"
        "<title>%s</title><style>%s</style></head><body><h1>%s</h1>"
        "<p class='small'>Gemessen mit Enova Gyrfalcon S8000. Ausgewertet "
        "wird jeweils der letzte Entladeabschnitt des Protokolls. Erstellt "
        "%s mit Gyrfalcon S8000 Zellprotokoll.</p>"
        "<h2>Ergebnis</h2><ul>%s</ul>"
        "<h2>Messwerte</h2><table><thead><tr><th></th>%s<th>Hinweis</th>"
        "</tr></thead><tbody>%s</tbody></table>"
        "<h2>Kurven</h2>%s"
        "<h2>Rahmenbedingungen</h2><ul class='small'>"
        "<li>Spannung am Schachtkontakt gemessen (inkl. "
        "Kontaktwiderstand), Zelltemperatur nicht gemessen.</li>"
        "<li>Vergleichbar sind nur Messungen mit gleichem Entladestrom und "
        "gleicher Entladeschlussspannung.</li>"
        "<li>Messdaten: %s</li></ul></body></html>"
        % (esc(title), CSS, esc(title),
           datetime.datetime.now().strftime("%d.%m.%Y %H:%M"),
           "".join("<li>%s</li>" % f for f in findings(cells)), head,
           "".join(rows), "<br>".join(charts),
           ", ".join(esc(c["file"]) for c in cells)))


def cell_ids(summary):
    """[(cell ID, number of runs, last start)] newest first."""
    seen = {}
    for row in summary:
        cid = row.get("Zell-ID", "")
        if not cid:
            continue
        count, last = seen.get(cid, (0, ""))
        seen[cid] = (count + 1, max(last, row.get("Start", "")))
    return sorted(((cid, n, last) for cid, (n, last) in seen.items()),
                  key=lambda item: item[2], reverse=True)


def history_html(cell_id, summary):
    """All runs of one cell ID (oldest first) with trend charts."""
    esc = html.escape
    runs = sorted((r for r in summary if r.get("Zell-ID") == cell_id),
                  key=lambda r: r.get("Start", ""))
    columns = ("Start", "Schacht", "Profil", "Aufgabe", "Ergebnis",
               "Ladeenergie_mWh", "Entladeenergie_mWh",
               "Entladekapazitaet_mAh", "Ri_mOhm", "Bewertung",
               "Energie_Prozent")
    labels = ("Start", "Schacht", "Profil", "Aufgabe", "Ergebnis",
              "Laden mWh", "Entladen mWh", "Entladen mAh", "Ri m\u03a9",
              "Bewertung", "% Nenn")
    body = []
    for index, run in enumerate(runs, 1):
        cells = ["%d" % index] + [esc(run.get(c, "")) for c in columns]
        report = run.get("HTML", "")
        if report and os.path.exists(os.path.join(run["_dir"], report)):
            cells.append("<a href='%s'>Bericht</a>" % esc(report))
        else:
            cells.append("")
        body.append("<tr>%s</tr>" % "".join("<td>%s</td>" % c
                                            for c in cells))
    series = []
    for key, name, color in (("Entladeenergie_mWh", "Entladeenergie mWh",
                              COLORS[0]),
                             ("Ladeenergie_mWh", "Ladeenergie mWh",
                              COLORS[1])):
        points = [(i, num(r.get(key))) for i, r in enumerate(runs, 1)
                  if num(r.get(key)) > 0]
        if points:
            series.append((name, color, points))
    charts = []
    count = len(runs)
    if series:
        top = max(y for _, _, pts in series for _, y in pts)
        charts.append(chart("Energie je Lauf", series, "Lauf Nr.", "mWh",
                            count + 0.5, 0.0, top * 1.1, x_min=0.5,
                            x_step=1, dots=True))
    ri = [(i, num(r.get("Ri_mOhm"))) for i, r in enumerate(runs, 1)
          if num(r.get("Ri_mOhm")) > 0]
    if ri:
        charts.append(chart("Innenwiderstand je Lauf",
                            [("Ri m\u03a9", COLORS[2], ri)], "Lauf Nr.",
                            "m\u03a9", count + 0.5, 0.0,
                            max(y for _, y in ri) * 1.3, x_min=0.5,
                            x_step=1, dots=True))
    dis = [num(r.get("Entladeenergie_mWh")) for r in runs
           if num(r.get("Entladeenergie_mWh")) > 0]
    trend = ""
    if len(dis) > 1:
        trend = ("<p>Entladeenergie erster/letzter Lauf: %s / %s mWh "
                 "(%s %%).</p>" % (fmt(dis[0]), fmt(dis[-1]),
                                   fmt(100.0 * (dis[-1] - dis[0]) / dis[0],
                                       1)))
    head = "".join("<th>%s</th>" % esc(t) for t in ("Nr.",) + labels
                   + ("",))
    return (
        "<!DOCTYPE html><html lang='de'><head><meta charset='utf-8'>"
        "<title>Zellhistorie %s</title><style>%s</style></head><body>"
        "<h1>Zellhistorie %s</h1><p class='small'>%d L\u00e4ufe aus %s, "
        "erstellt %s.</p>%s<h2>L\u00e4ufe</h2><table><thead><tr>%s</tr>"
        "</thead><tbody>%s</tbody></table><h2>Verlauf</h2>%s</body></html>"
        % (esc(cell_id), CSS, esc(cell_id), len(runs), core.SUMMARY_NAME,
           datetime.datetime.now().strftime("%d.%m.%Y %H:%M"), trend, head,
           "".join(body), "<br>".join(charts) or
           "<p>keine Energiewerte</p>"))


def write_report(log_dir, prefix, name, page):
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    path = os.path.join(log_dir, "%s_%s_%s.html"
                        % (prefix, core.safe_name(name)[:60], stamp))
    os.makedirs(log_dir, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(page)
    return path


def open_file(path):
    webbrowser.open(pathlib.Path(path).resolve().as_uri())


class CompareDialog(tk.Toplevel):
    """Select logs, name the cells and create the comparison report."""

    def __init__(self, master, log_dir):
        tk.Toplevel.__init__(self, master)
        self.title("%s \u2013 Zellen vergleichen" % TITLE)
        self.log_dir = log_dir
        self.items = {}
        self.chosen = {}
        frame = ttk.Frame(self, padding=10)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Protokolle ausw\u00e4hlen (Strg/Cmd-Klick "
                  "f\u00fcr mehrere), dann Namen und Nennenergie "
                  "pr\u00fcfen:").pack(anchor="w")
        columns = (("start", "Start", 130), ("slot", "S", 30),
                   ("cell", "Zell-ID", 170), ("profile", "Profil", 260),
                   ("mwh", "Entladen mWh", 90), ("result", "Ergebnis", 220))
        self.tree = ttk.Treeview(frame, columns=[c[0] for c in columns],
                                 show="headings", height=12)
        for key, text, width in columns:
            self.tree.heading(key, text=text)
            self.tree.column(key, width=width, anchor="w")
        self.tree.pack(fill="both", expand=True, pady=4)
        self.tree.bind("<<TreeviewSelect>>", self._selected)
        for row in read_summary(log_dir):
            if not row.get("CSV"):
                continue
            path = os.path.join(log_dir, row["CSV"])
            iid = self.tree.insert("", "end", values=(
                row.get("Start", ""), row.get("Schacht", ""),
                row.get("Zell-ID", ""), row.get("Profil", ""),
                row.get("Entladeenergie_mWh", ""), row.get("Ergebnis", "")))
            self.items[iid] = (path, row.get("Zell-ID", ""), nominal_of(row))
        ttk.Button(frame, text="Andere Protokolldatei (CSV) hinzuf\u00fcgen "
                   "...", command=self._add_file).pack(anchor="w")
        self.cells = ttk.LabelFrame(frame, text="Ausgew\u00e4hlte Zellen",
                                    padding=6)
        self.cells.pack(fill="x", pady=6)
        bottom = ttk.Frame(frame)
        bottom.pack(fill="x")
        ttk.Label(bottom, text="\u00dcberschrift").pack(side="left")
        self.title_var = tk.StringVar(value="Zellvergleich")
        ttk.Entry(bottom, textvariable=self.title_var, width=50).pack(
            side="left", padx=6)
        ttk.Button(bottom, text="Bericht erstellen",
                   command=self._create).pack(side="right")
        self._selected()

    def _add_file(self):
        paths = filedialog.askopenfilenames(
            parent=self, initialdir=self.log_dir,
            filetypes=[("Zellprotokoll", "*.csv")])
        for path in paths:
            name = os.path.splitext(os.path.basename(path))[0]
            iid = self.tree.insert("", "end", values=(
                "", "", name, "Datei", "", ""))
            self.items[iid] = (path, name, None)
            self.tree.selection_add(iid)

    def _selected(self, event=None):
        old = dict((iid, (n.get(), v.get()))
                   for iid, (n, v) in self.chosen.items())
        for child in self.cells.winfo_children():
            child.destroy()
        self.chosen = {}
        ttk.Label(self.cells, text="Name im Bericht").grid(
            row=0, column=0, sticky="w")
        ttk.Label(self.cells, text="Nennenergie mWh (Aufdruck, optional)"
                  ).grid(row=0, column=1, sticky="w", padx=8)
        for row, iid in enumerate(self.tree.selection(), 1):
            path, name, nominal = self.items[iid]
            name, nominal = old.get(iid, (name, "%d" % nominal
                                          if nominal else ""))
            name_var = tk.StringVar(value=name)
            value_var = tk.StringVar(value=nominal)
            ttk.Entry(self.cells, textvariable=name_var, width=30).grid(
                row=row, column=0, sticky="w", pady=1)
            ttk.Entry(self.cells, textvariable=value_var, width=10).grid(
                row=row, column=1, sticky="w", padx=8)
            ttk.Label(self.cells, text=os.path.basename(path),
                      foreground="#666").grid(row=row, column=2, sticky="w")
            self.chosen[iid] = (name_var, value_var)

    def _create(self):
        if len(self.chosen) < 1:
            messagebox.showerror(TITLE, "Bitte mindestens ein Protokoll "
                                 "ausw\u00e4hlen.", parent=self)
            return
        cells, errors = [], []
        for iid, (name_var, value_var) in self.chosen.items():
            path = self.items[iid][0]
            name = name_var.get().strip() or self.items[iid][1]
            try:
                nominal = int(num(value_var.get())) or None
                cells.append(analyse(path, name, nominal))
            except (OSError, ValueError) as exc:
                errors.append(str(exc))
        if errors:
            messagebox.showerror(TITLE, "\n".join(errors), parent=self)
            return
        title = self.title_var.get().strip() or "Zellvergleich"
        path = write_report(self.log_dir, "Vergleich", " ".join(
            c["name"] for c in cells), compare_html(cells, title))
        open_file(path)
        messagebox.showinfo(TITLE, "Bericht erstellt:\n%s\n\nPDF: im "
                            "Browser drucken und \"Als PDF speichern\" "
                            "w\u00e4hlen." % path, parent=self)


class HistoryDialog(tk.Toplevel):
    """Pick a cell ID and create its history report."""

    def __init__(self, master, log_dir, cell_id=""):
        tk.Toplevel.__init__(self, master)
        self.title("%s \u2013 Zellhistorie" % TITLE)
        self.log_dir = log_dir
        self.summary = read_summary(log_dir)
        frame = ttk.Frame(self, padding=10)
        frame.pack(fill="both", expand=True)
        ids = cell_ids(self.summary)
        if not ids:
            ttk.Label(frame, text="Keine L\u00e4ufe in %s" % os.path.join(
                log_dir, core.SUMMARY_NAME)).pack()
            return
        ttk.Label(frame, text="Zell-ID").grid(row=0, column=0, sticky="w")
        self.values = ["%s   (%d L\u00e4ufe, zuletzt %s)" % (cid, n, last)
                       for cid, n, last in ids]
        self.ids = [cid for cid, _, _ in ids]
        self.var = tk.StringVar(value=self.values[
            self.ids.index(cell_id) if cell_id in self.ids else 0])
        ttk.Combobox(frame, textvariable=self.var, values=self.values,
                     state="readonly", width=60).grid(row=0, column=1,
                                                      padx=6)
        ttk.Button(frame, text="Bericht erstellen",
                   command=self._create).grid(row=0, column=2)

    def _create(self):
        cell_id = self.ids[self.values.index(self.var.get())]
        path = write_report(self.log_dir, "Historie", cell_id,
                            history_html(cell_id, self.summary))
        open_file(path)
        self.destroy()
