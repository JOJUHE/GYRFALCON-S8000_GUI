"""Gyrfalcon S8000 Zellprotokoll - GUI for logged charging of cells.

Controls the 4 slots of an Enova Gyrfalcon S8000 universal charger via
its USB serial port (SCPI, see s8000_core.py): charge, discharge,
cycle / capacity test, storage voltage, refresh and break-in with
profiles per cell type. Every run is logged as CSV, HTML report with
curves and one line in zusammenfassung.csv (see docs/gyrfalcon-s8000.md).
The window "Ladegeraet" (s8000_device_gui.py) offers super control of a
slot, the 32 stored programs and the GSV settings.

    python Gyrfalcon_S8000.py [--port COM20] [--log-dir DIR] [--device-window]
"""

import argparse
import bisect
import collections
import datetime
import itertools
import json
import math
import os
import pathlib
import queue
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

from serial.tools import list_ports

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import s8000_core as core  # noqa: E402
import s8000_device_gui as device_gui  # noqa: E402
import s8000_reports as reports  # noqa: E402

SCRIPT_VERSION = "01.06R000"
SCRIPT_DATE = "12.12.2026"
VERSION_TEXT = "%s vom %s" % (SCRIPT_VERSION, SCRIPT_DATE)
AI_CREDITS_USED = 13140
TITLE = "Gyrfalcon S8000 Zellprotokoll"

SETTINGS_DIR = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
    "Gyrfalcon S8000")
SETTINGS_PATH = os.path.join(SETTINGS_DIR, "settings.json")
DEFAULT_LOG_DIR = os.path.join(os.path.expanduser("~"), "Documents",
                               "Gyrfalcon_S8000_Protokolle")
CH340_VID = 0x1A86

POLL_S = 2.0
START_GRACE_S = 8
EMPTY_ABORT_S = 20
ERROR_POLLS = 3
VERIFY_LATEST_S = 60
DETECT_STATES = ("Empty", "Accessed", "Ready")
IDLE_STATES = ("Ready", "Accessed")
TIMEOUTS_TO_RECONNECT = 3
HISTORY_POINTS = 40000
VOLT_COLOR = "#1f5fbf"
AMP_COLOR = "#c0392b"
# canvases are always white: explicit text colour (macOS dark mode
# would otherwise draw white text)
TEXT_COLOR = "#222222"
# readable on light (Windows) and dark (macOS dark mode) backgrounds
HINT_COLOR = "#3d7ad6"
WARN_COLOR = "#d35400"

LED_COLORS = {
    "OFF": "#e4e4e4", "WHITE": "#ffffff", "RED": "#e8685c",
    "RED BLINKING": "#f19a90", "BLUE": "#8ab8e6", "YELLOW": "#ffe14d",
    "PURPLE BLINKING": "#c7a4e3", "GREEN": "#8fd18a",
}
LED_NAMES = {
    "OFF": "aus", "WHITE": "wei\u00df", "RED": "rot",
    "RED BLINKING": "rot blinkend", "BLUE": "blau", "YELLOW": "gelb",
    "PURPLE BLINKING": "lila blinkend", "GREEN": "gr\u00fcn",
}

HELP_TEXT = """\
GYRFALCON S8000 ZELLPROTOKOLL - BEDIENUNG

1. Verbinden
   - Am Ladeger\u00e4t GSV > UI MODE auf "Professional" stellen. Im Simple
     Mode ersetzt das Ger\u00e4t die PC-Werte durch sein Auto-Programm; das
     Programm erkennt das nach dem Start und bricht mit Hinweis ab.
   - COM-Port des Ladeger\u00e4ts w\u00e4hlen (USB-SERIAL CH340), "Verbinden".
   - Die vier Sch\u00e4chte zeigen laufend Spannung, Strom, Kapazit\u00e4t,
     Energie, Innenwiderstand und den Status des Ladeger\u00e4ts.

2. Zelle starten
   - Zelle einlegen, optional eine Zell-ID eingeben (Hand oder
     Barcode-Scanner; Enter springt zum n\u00e4chsten Schacht).
     Ohne Zell-ID wird Datum/Uhrzeit + Schacht verwendet.
   - Profil w\u00e4hlen. "Parameter..." zeigt und \u00e4ndert alle Werte
     (Zelltyp, Aufgabe, Str\u00f6me, Spannungen, Zeiten) und speichert sie
     auf Wunsch als eigenes Profil.
   - "Start" \u00fcbergibt den Schacht an den PC, setzt die Werte als
     tempor\u00e4res Programm (nichts wird im Ladeger\u00e4t gespeichert) und
     startet den Ablauf. "Alle starten" startet alle belegten Sch\u00e4chte.

3. Ende
   - Meldet das Ladeger\u00e4t "Completed", wird der Schacht freigegeben und
     das Protokoll geschlossen. "Stopp" bricht ab.
   - Wird die Zelle entnommen, endet das Protokoll nach 20 s.
   - Die Kurve bleibt nach dem Entnehmen stehen; eine neu eingelegte
     Zelle beginnt eine neue Kurve. "Kurve l\u00f6schen" leert sie
     (Protokolldateien bleiben unver\u00e4ndert). "Vergr\u00f6\u00dfern" oder
     Doppelklick zeigt sie gro\u00df; die Maus zeigt dort die Messwerte.

4. Reparatur 1,5-V-Li-Ion (Zelltyp "Li-Ion 1,5 V")
   - Profile "Reparatur + Test" (AA 3300 / AAA 1110 mWh) oder
     "Reparatur (nur aktivieren + laden)". Start auch bei "leer": eine
     Zelle mit abgeschalteter Schutzschaltung zeigt 0 V.
   - Ablauf: 0 V am Ausgang -> 0-V-Aktivierung (200 mA, 2 min, bis zu
     5 Runden) bis der Zellausgang wieder da ist -> laden -> Pause ->
     Entladetest -> Pause -> (bei Bedarf erneut aktivieren) -> nachladen.
   - Bewertung: Entladeenergie / Nennenergie: gut / schwach / defekt.
   - Innen unter 2 V oder keine Ladungsaufnahme: "DEFEKT", nicht laden.
   - Tief entladene Zellen nur unter Aufsicht und auf nicht brennbarer
     Unterlage behandeln; warme Zellen sofort entnehmen. Der Lader misst
     keine Temperatur.

5. Protokoll (Ordner oben w\u00e4hlbar)
   - <Start>_S<Schacht>_<Zell-ID>.csv: Messverlauf (Messintervall oben)
   - <Start>_S<Schacht>_<Zell-ID>.html: Bericht mit Kurve, Stufen
     (Lade-/Entladekapazit\u00e4t) und Parametern; "Bericht" \u00f6ffnet ihn.
   - zusammenfassung.csv: eine Zeile je Zelle.
   CSV-Dateien nutzen ";" und Dezimalkomma (Excel deutsch).

6. Beenden
   - Laufen noch Zellen, fragt das Programm, ob sie gestoppt werden oder
     am Ladeger\u00e4t weiterlaufen sollen (dann endet nur das Protokoll).
   - Nach einem Absturz oder Stromausfall des PCs bleiben die Sch\u00e4chte
     unter PC-Steuerung. Beim n\u00e4chsten Verbinden \u00fcbernimmt das
     Programm sie wieder und setzt das Protokoll fort.

7. Ladeger\u00e4t (Knopf "Ladeger\u00e4t ..." bzw. Men\u00fc "Ladeger\u00e4t")
   - Schacht-Steuerung: Programm des Schachts anzeigen, eines der 32
     Ger\u00e4teprogramme laden, Werte live \u00e4ndern (auch w\u00e4hrend des
     Laufs), Start/Stopp und 0-V-Aktivierung wie am Ger\u00e4t (Protokoll
     nur mit automatischem Mitschreiben, siehe 8). Live-\u00c4nderungen an
     protokollierten Abl\u00e4ufen stehen im Bericht.
   - Programme im Ger\u00e4t: alle 32 lesen, bearbeiten, Namen vorschlagen
     lassen und dauerhaft speichern (alle Sch\u00e4chte leer). Ein
     Ger\u00e4teprogramm kann auch als PC-Profil \u00fcbernommen werden.
   - Ger\u00e4teeinstellungen (GSV): L\u00fcfter, T\u00f6ne, Schutzfunktionen,
     Autostart, Ri-Messung, 0-V-Aktivierung, Standardprogramm je Schacht.
     UI MODE l\u00e4sst sich nur am Ger\u00e4t umstellen.

8. Am Ladeger\u00e4t gestartete Abl\u00e4ufe mitschreiben
   - Schalter oben "Am Ladeger\u00e4t gestartete Abl\u00e4ufe automatisch
     mitschreiben" (Standard: ein). Startet ein Schacht am Ger\u00e4t (LED
     rot, z. B. Autostart nach dem Einlegen), entsteht ein Protokoll wie
     beim PC-Start; Banner "Mitschrift: ...". Ende bei LED gr\u00fcn
     (fertig), Fehler, Stopp am Ger\u00e4t oder entnommener Zelle.
   - Zell-ID vor dem Einlegen in die Schachtkarte eingeben oder scannen;
     nach dem Ende wird das Feld f\u00fcr die n\u00e4chste Zelle geleert.
   - "Ger\u00e4teprogramm" zeigt das Programm des Schachts. Passt die Zelle
     nicht dazu (z. B. 1,5-V-Zelle in einem Li-Ion-4,2-V-Schacht, am
     Ger\u00e4t "Check Batt Type"), erscheint ein Hinweis unter dem Banner.

9. Auswertung (Men\u00fc "Auswertung")
   - Zellen vergleichen: Protokolle w\u00e4hlen, Namen und Nennenergie
     eintragen; Bericht mit Kennzahlen nebeneinander und Kurven
     \u00fcbereinander (letzter Entladeabschnitt). PDF: im Browser drucken.
   - Zellhistorie: alle L\u00e4ufe einer Zell-ID mit Energie- und
     Ri-Verlauf und Links zu den Einzelberichten.
"""


def parse_number(text):
    return float(str(text).strip().replace(",", "."))


def load_settings():
    try:
        with open(SETTINGS_PATH, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(data):
    os.makedirs(SETTINGS_DIR, exist_ok=True)
    tmp = SETTINGS_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    os.replace(tmp, SETTINGS_PATH)


def result_text(status):
    if status.startswith("Err") or "Err" in status:
        return core.error_text(status)
    return "OK (%s)" % status if status else "OK"


def empty_result(run):
    """Result when the slot reads empty for a while during a run."""
    last = next((s for s in reversed(run.samples) if s.status != "Empty"),
                None)
    if run.profile.get("type") == "LD" and last is not None \
            and last.current < -0.01:
        return ("Entladen beendet: Zelle hat am Ende abgeschaltet (0 V) "
                "\u2013 mit \"Reparatur\" wieder aktivieren und laden")
    return "Abgebrochen: keine Zelle im Schacht"


class Worker(threading.Thread):
    """Owns the serial port: polls the slots and runs the cell logs."""

    def __init__(self, port, events, settings_fn, saved_runs=()):
        threading.Thread.__init__(self, daemon=True)
        self.port = port
        self.events = events
        self.settings_fn = settings_fn
        self.saved_runs = dict((s["slot"], s) for s in saved_runs
                               if isinstance(s, dict) and "slot" in s)
        self.commands = queue.Queue()
        self.stop_event = threading.Event()
        self.dev = None
        self.idn = ""
        self.runs = {}
        self.empty_since = {}
        self.error_polls = {}
        self.idle_polls = {}
        self.program_cache = {}
        # slots whose log just ended: no automatic log until the device
        # shows the slot as not running (avoids logging the run end twice)
        self.autolog_block = set()
        self.timeouts = 0
        self.ever_connected = False

    def post(self, kind, *data):
        self.events.put((kind,) + data)

    def log(self, text):
        self.post("log", text)

    def post_runs(self):
        """Active runs for the settings file (resume after a restart)."""
        self.post("runs", [run.to_state() for run in self.runs.values()])

    def submit(self, fn, *args):
        self.commands.put((fn, args))

    def device_call(self, token, fn, args):
        """Job of the device window: fn(worker, *args) -> device_result."""
        if self.dev is None:
            self.post("device_result", token, False,
                      "Ladeger\u00e4t nicht verbunden")
            return
        try:
            value = fn(self, *args)
        except (core.S8000Error, ValueError) as exc:
            self.post("device_result", token, False, str(exc))
            if isinstance(exc, core.S8000Error) and exc.code is None:
                raise
            return
        except Exception as exc:
            self.post("device_result", token, False,
                      "%s: %s" % (type(exc).__name__, exc))
            raise
        finally:
            # programs may have been stored or loaded into a slot
            self.program_cache.clear()
        self.post("device_result", token, True, value)

    def run(self):
        next_poll = 0.0
        next_connect = 0.0
        while not self.stop_event.is_set():
            try:
                if self.dev is None and time.monotonic() >= next_connect:
                    if not self._connect():
                        next_connect = time.monotonic() + 3.0
                try:
                    fn, args = self.commands.get(timeout=0.1)
                except queue.Empty:
                    fn = None
                if fn is not None:
                    fn(*args)
                if self.dev is not None and time.monotonic() >= next_poll:
                    next_poll = time.monotonic() + POLL_S
                    self._poll()
                    self.timeouts = 0
            except core.S8000Error as exc:
                self.log("Ladeger\u00e4t: %s" % exc)
                if exc.code is None:
                    self.timeouts += 1
                    if self.timeouts >= TIMEOUTS_TO_RECONNECT:
                        self._drop("keine Antwort")
            except Exception as exc:
                self._drop("%s: %s" % (type(exc).__name__, exc))
        self._close()

    def _connect(self):
        try:
            dev = core.S8000(self.port)
            idn = dev.identify()
        except Exception as exc:
            if not self.ever_connected:
                self.post("connect_failed", "%s: %s" % (self.port, exc))
                self.stop_event.set()
            return False
        if "S8000" not in idn and "GYRFALCON" not in idn.upper():
            self.log("Warnung: unerwartetes Ger\u00e4t: %s" % idn)
        self.dev = dev
        self.idn = idn
        if self.ever_connected:
            self.log("Verbindung wiederhergestellt")
        self.ever_connected = True
        self.post("connected", idn)
        try:
            self.post("config", dev.activation_enabled())
        except core.S8000Error as exc:
            self.log("0-V-Aktivierung: Einstellung nicht lesbar (%s)" % exc)
        self._adopt()
        return True

    def enable_activation(self):
        self.dev.enable_activation()
        enabled = self.dev.activation_enabled()
        self.log("0-V-Aktivierung im Ladeger\u00e4t %s"
                 % ("eingeschaltet" if enabled else "NICHT eingeschaltet"))
        self.post("config", enabled)

    def _adopt(self):
        """Continue logs of slots still under PC control (restart/crash)."""
        settings = self.settings_fn()
        for slot in core.SLOTS:
            if slot in self.runs:
                continue
            state = self.saved_runs.pop(slot, None)
            if state and state.get("origin") == "device":
                run = core.CellRun.from_state(state)
                status = self.dev.status(slot)
                if self.dev.led(slot) in core.ACTIVE_LEDS:
                    run.note(datetime.datetime.now(), "Neustart: Mitschrift "
                             "fortgesetzt (L\u00fccke im Verlauf "
                             "m\u00f6glich)")
                    self.runs[slot] = run
                    self.post("started", slot, run.cell_id, run.csv_path,
                              run.profile, "Mitschrift fortgesetzt",
                              "device")
                else:
                    run.finish("Protokoll unvollst\u00e4ndig: Ablauf am "
                               "Ger\u00e4t endete, w\u00e4hrend das Programm "
                               "nicht lief (%s)" % core.status_text(status),
                               status)
                    self.post("finished", slot, run.result, run.html_path)
                continue
            transferred = self.dev.is_transferred(slot)
            if state and state.get("flow"):
                # repair runs are also between processes (not transferred)
                run = core.CellRun.from_state(state)
                flow = core.RepairFlow(run, state["flow"])
                if flow.phase in ("charge", "discharge", "recharge") \
                        and not transferred:
                    run.note(datetime.datetime.now(), "Neustart: %s war "
                             "nicht mehr aktiv, Ablauf ab Pr\u00fcfung neu"
                             % flow.text())
                    flow.phase = run.phase = "check"
                    flow.rounds = 0
                self.runs[slot] = run
                self.post("started", slot, run.cell_id, run.csv_path,
                          run.profile, "Reparatur fortgesetzt")
                self.post("phase", slot, flow.text())
                continue
            if not transferred:
                if state:
                    run = core.CellRun.from_state(state)
                    run.finish("Protokoll unvollst\u00e4ndig: Schacht war "
                               "beim Neustart nicht mehr unter PC-Steuerung")
                    self.post("finished", slot, run.result, run.html_path)
                continue
            if state:
                run = core.CellRun.from_state(state)
                note = "Protokoll fortgesetzt"
            else:
                profile = self.dev.read_profile(slot)
                profile["name"] = "Vom Ladeger\u00e4t \u00fcbernommen"
                run = core.CellRun(slot, "", profile, settings["log_dir"],
                                   settings["interval"], device=self.idn)
                run.verified = True
                note = "laufender PC-Ablauf \u00fcbernommen, neues Protokoll"
            self.runs[slot] = run
            self.post("started", slot, run.cell_id, run.csv_path,
                      run.profile, note)
        self.saved_runs = {}
        self.post_runs()

    def _drop(self, reason):
        self.log("Verbindung zu %s verloren (%s) - neuer Versuch alle 3 s"
                 % (self.port, reason))
        if self.dev is not None:
            self.dev.close()
        self.dev = None
        self.timeouts = 0
        self.post("link", False)

    def _poll(self):
        dev = self.dev
        now = datetime.datetime.now()
        measures = dev.measure_all()
        samples = []
        auto_log = self.settings_fn().get("auto_log", False)
        for slot in core.SLOTS:
            volt, amp, ah, wh = measures[slot - 1]
            status = dev.status(slot)
            led = dev.led(slot)
            empty = status == "Empty"
            run = self.runs.get(slot)
            _, program_type, program = dev.program_info(slot,
                                                        self.program_cache)
            sample = core.Sample(
                now, volt, amp, ah, wh,
                0 if empty else dev.internal_resistance(slot),
                status, led, "" if empty else dev.stage_time(slot),
                0 if empty else dev.cycle_count(slot),
                dev.process_state(slot) if run else "", program,
                program_type)
            samples.append(sample)
            if led not in core.ACTIVE_LEDS:
                self.autolog_block.discard(slot)
            if run is None and auto_log and led in core.ACTIVE_LEDS \
                    and slot not in self.autolog_block \
                    and not dev.is_transferred(slot):
                run = self._start_device_run(slot, sample)
            if run is None:
                continue
            run.add(sample, force=sample.process == "Completed")
            if run.origin == "device":
                self._check_device_end(slot, run, sample)
                continue
            if run.flow is None:
                self._check_end(slot, run, sample)
                continue
            phase = run.flow.text()
            try:
                result = run.flow.step(dev, sample)
            except core.S8000Error as exc:
                if exc.code is None:
                    raise
                result = "FEHLER \u2013 %s" % exc
            if result:
                self._end(slot, result)
            elif run.flow.text() != phase:
                self.post("phase", slot, run.flow.text())
                self.post_runs()
        self.post("poll", samples)

    def _check_end(self, slot, run, sample):
        elapsed = run.elapsed(sample.time)
        if elapsed < START_GRACE_S:
            return
        if sample.process == "Completed":
            self._end(slot, result_text(sample.status))
            return
        if not run.verified and (sample.status not in DETECT_STATES
                                 or elapsed >= VERIFY_LATEST_S):
            run.verified = True
            diffs = self.dev.verify_program(slot, run.profile)
            if diffs:
                reason = ("Das Ladeger\u00e4t hat die Werte ersetzt (%s). "
                          "Im Simple Mode w\u00e4hlt es Programm und Strom "
                          "selbst: am Ger\u00e4t GSV > UI MODE auf "
                          "\"Professional\" stellen." % "; ".join(diffs))
                self._abort(slot, "FEHLER: falsches Programm")
                self.post("warning", slot, reason)
                return
        if sample.process.endswith("status: 0"):
            count = self.idle_polls.get(slot, 0) + 1
            self.idle_polls[slot] = count
            if count >= ERROR_POLLS and not self.dev.is_transferred(slot):
                self._end(slot, "Beendet: Schacht nicht mehr unter "
                          "PC-Steuerung (z. B. am Ger\u00e4t gestoppt)",
                          release=False)
                return
        else:
            self.idle_polls.pop(slot, None)
        if sample.status == "Empty":
            since = self.empty_since.setdefault(slot, sample.time)
            if (sample.time - since).total_seconds() >= EMPTY_ABORT_S:
                self._abort(slot, empty_result(run))
            return
        self.empty_since.pop(slot, None)
        if sample.status.startswith("Err"):
            count = self.error_polls.get(slot, 0) + 1
            self.error_polls[slot] = count
            if count >= ERROR_POLLS:
                self._abort(slot, result_text(sample.status))
        else:
            self.error_polls.pop(slot, None)

    def _start_device_run(self, slot, sample):
        """Log a run started at the charger (auto start, keys)."""
        settings = self.settings_fn()
        profile = self.dev.read_profile(slot)
        profile["name"] = "Ladeger\u00e4t: Programm %s" % sample.program
        run = core.CellRun(slot, settings.get("cell_ids", {}).get(slot, ""),
                           profile, settings["log_dir"],
                           settings["interval"], start=sample.time,
                           device=self.idn)
        run.origin = "device"
        run.verified = True
        run.note(sample.time, "Ablauf am Ladeger\u00e4t gestartet (Programm "
                 "%s), automatisch mitgeschrieben" % sample.program)
        if sample.stage_time and sample.stage_time > "00:00:30":
            run.note(sample.time, "Mitschrift begann w\u00e4hrend des "
                     "Ablaufs (Stufenzeit %s)" % sample.stage_time)
        self.runs[slot] = run
        self.post("started", slot, run.cell_id, run.csv_path, run.profile,
                  "am Ladeger\u00e4t gestartet \u2013 wird mitgeschrieben",
                  "device")
        self.post_runs()
        return run

    def _check_device_end(self, slot, run, sample):
        """End of a run started at the charger (LED / status)."""
        if run.elapsed(sample.time) < START_GRACE_S:
            return
        status, led = sample.status, sample.led
        if status == "Empty":
            since = self.empty_since.setdefault(slot, sample.time)
            if (sample.time - since).total_seconds() >= EMPTY_ABORT_S:
                self._end(slot, empty_result(run), release=False)
            return
        self.empty_since.pop(slot, None)
        if led == core.DONE_LED:
            self._end(slot, result_text(status), release=False)
            return
        if led in core.ACTIVE_LEDS and not status.startswith("Err"):
            self.idle_polls.pop(slot, None)
            return
        count = self.idle_polls.get(slot, 0) + 1
        self.idle_polls[slot] = count
        if count < ERROR_POLLS:
            return
        if led == core.ERROR_LED or status.startswith("Err"):
            result = core.error_text(status)
        else:
            result = ("Beendet: am Ladeger\u00e4t gestoppt (%s)"
                      % core.status_text(status))
        self._end(slot, result, release=False)

    def _end(self, slot, result, release=True):
        run = self.runs.pop(slot)
        self.autolog_block.add(slot)
        self.empty_since.pop(slot, None)
        self.error_polls.pop(slot, None)
        self.idle_polls.pop(slot, None)
        if release and self.dev is not None:
            try:
                self.dev.release(slot)
            except Exception as exc:
                self.log("Schacht %d: Freigabe fehlgeschlagen: %s"
                         % (slot, exc))
        run.finish(result)
        self.post("finished", slot, run.result, run.html_path, run.origin)
        self.post_runs()

    def _abort(self, slot, result):
        run = self.runs.get(slot)
        if self.dev is not None:
            try:
                if run is not None and run.flow is not None:
                    run.flow.abort(self.dev)
                else:
                    self.dev.stop(slot)
            except Exception as exc:
                self.log("Schacht %d: Stopp fehlgeschlagen: %s"
                         % (slot, exc))
        self._end(slot, result)

    def _clear_error(self, slot, status):
        """Try to reset an Err... end state (night 11.12.2026: ErrMaxCap
        stayed latched, CONTrol:PROCess:STARt was ignored)."""
        self.log("Schacht %d: Fehlerzustand %s vom letzten Ablauf \u2013 "
                 "versuche zur\u00fcckzusetzen" % (slot, status))
        try:
            self.dev.stop(slot)
            self.dev.release(slot)
        except core.S8000Error as exc:
            self.log("Schacht %d: Zur\u00fccksetzen: %s" % (slot, exc))
        time.sleep(1.0)
        return self.dev.status(slot)

    def start_slot(self, slot, cell_id, profile):
        if slot in self.runs:
            self.post("start_failed", slot, "Schacht l\u00e4uft bereits")
            return
        if self.dev is None:
            self.post("start_failed", slot, "Ladeger\u00e4t nicht verbunden")
            return
        run = None
        repair = profile["task"] in core.REPAIR_TASKS
        try:
            status = self.dev.status(slot)
            if status.startswith("Err"):
                status = self._clear_error(slot, status)
                if status.startswith("Err"):
                    self.post("start_failed", slot,
                              "Schacht %d steht noch im Fehlerzustand %s "
                              "vom letzten Ablauf. Das Ladeger\u00e4t setzt "
                              "ihn erst zur\u00fcck, wenn die Zelle entnommen "
                              "wird:\nZelle kurz herausnehmen, wieder "
                              "einlegen und erneut Start dr\u00fccken."
                              % (slot, status))
                    return
            if status == "Empty" and not repair:
                self.post("start_failed", slot, "keine Zelle im Schacht")
                return
            if status not in IDLE_STATES + ("Empty",):
                self.log("Schacht %d: lief am Ger\u00e4t (%s) - der PC "
                         "\u00fcbernimmt" % (slot, status))
            settings = self.settings_fn()
            run = core.CellRun(slot, cell_id, profile, settings["log_dir"],
                               settings["interval"], device=self.idn)
            if repair:
                core.RepairFlow(run)
            else:
                self.dev.start_process(slot, profile)
        except Exception as exc:
            if run is not None:
                try:
                    os.remove(run.csv_path)
                except OSError:
                    pass
            self.post("start_failed", slot, str(exc))
            if isinstance(exc, (core.S8000Error, OSError)) \
                    and not type(exc).__name__.startswith("Serial"):
                return
            raise
        self.runs[slot] = run
        self.post("started", slot, run.cell_id, run.csv_path, run.profile,
                  "Reparatur gestartet" if repair else "gestartet")
        if repair:
            self.post("phase", slot, run.flow.text())
        self.post_runs()

    def stop_slot(self, slot):
        if slot in self.runs:
            self._abort(slot, "Abgebrochen (Benutzer)")
        elif self.dev is not None:
            self.dev.stop(slot)
            self.log("Schacht %d: Stopp an das Ladeger\u00e4t gesendet" % slot)

    def shutdown(self, stop_runs):
        for slot in list(self.runs):
            if stop_runs:
                self._abort(slot, "Abgebrochen (Programm beendet)")
            else:
                self._end(slot, "Protokoll beendet - Zelle l\u00e4uft am "
                          "Ladeger\u00e4t weiter")
        self.stop_event.set()

    def _close(self):
        for slot in list(self.runs):
            self._end(slot, "Protokoll beendet (Verbindung getrennt)",
                      release=False)
        if self.dev is not None:
            self.dev.close()
            self.dev = None
        self.post("disconnected")


class ParamDialog(tk.Toplevel):
    """Shows and edits all values of a slot profile."""

    def __init__(self, app, card):
        tk.Toplevel.__init__(self, app.root)
        self.app = app
        self.card = card
        self.profile = dict(card.profile)
        self.title("Schacht %d - Parameter" % card.slot)
        self.transient(app.root)
        self.resizable(False, False)
        top = ttk.Frame(self, padding=10)
        top.pack(fill="both", expand=True)
        ttk.Label(top, text="Profilname").grid(row=0, column=0, sticky="w")
        self.name_var = tk.StringVar(value=self.profile.get("name", ""))
        ttk.Entry(top, textvariable=self.name_var, width=44).grid(
            row=0, column=1, sticky="we", pady=2)
        self.editor = device_gui.ProfileEditor(top, self.profile)
        self.editor.grid(row=1, column=0, columnspan=2, sticky="we")
        buttons = ttk.Frame(top)
        buttons.grid(row=4, column=0, columnspan=3, sticky="e", pady=(6, 0))
        ttk.Button(buttons, text="\u00dcbernehmen",
                   command=self._apply).pack(side="left", padx=2)
        ttk.Button(buttons, text="Als Profil speichern + \u00fcbernehmen",
                   command=lambda: self._apply(save=True)).pack(
                       side="left", padx=2)
        self.delete_button = ttk.Button(buttons, text="Profil l\u00f6schen",
                                        command=self._delete)
        self.delete_button.pack(side="left", padx=2)
        if not app.is_user_profile(self.profile.get("name")):
            self.delete_button.state(["disabled"])
        ttk.Button(buttons, text="Abbrechen",
                   command=self.destroy).pack(side="left", padx=2)
        self.grab_set()

    def _collect(self):
        profile, errors = self.editor.collect()
        profile["name"] = self.name_var.get().strip() or "Eigenes Profil"
        if not errors:
            errors = core.validate_profile(profile)
        if errors:
            messagebox.showerror(TITLE, "\n".join(errors), parent=self)
            return None
        return profile

    def _apply(self, save=False):
        profile = self._collect()
        if profile is None:
            return
        if save:
            if not self.app.save_user_profile(profile, parent=self):
                return
        self.card.set_profile(profile)
        self.destroy()

    def _delete(self):
        name = self.profile.get("name")
        if messagebox.askyesno(TITLE, "Profil \"%s\" l\u00f6schen?" % name,
                               parent=self):
            self.app.delete_user_profile(name)
            self.destroy()


class SlotCard(ttk.LabelFrame):
    """Controls and live values of one slot."""

    VALUE_ROWS = [("program", "Ger\u00e4teprogramm"),
                  ("voltage", "Spannung"), ("current", "Strom"),
                  ("capacity", "Kapazit\u00e4t"), ("energy", "Energie"),
                  ("ir", "Innenwiderstand"), ("stage", "Stufenzeit"),
                  ("cycle", "Zyklus"), ("led", "LED")]

    def __init__(self, master, app, slot):
        ttk.LabelFrame.__init__(self, master, text="Schacht %d" % slot,
                                padding=6)
        self.app = app
        self.slot = slot
        self.running = False
        self.origin = "pc"
        self.last_status = ""
        self.finished_text = ""
        self.phase_text = ""
        self.report = None
        self.history = collections.deque(maxlen=HISTORY_POINTS)
        self.profile = dict(core.BUILTIN_PROFILES[0])
        self.columnconfigure(1, weight=1)
        top = ttk.Frame(self)
        top.grid(row=0, column=0, columnspan=2, sticky="we")
        self.banner = tk.Label(top, text="nicht verbunden", bg="#f6f6f6",
                               fg=TEXT_COLOR, font=("Segoe UI", 11, "bold"),
                               height=2, relief="groove")
        self.banner.pack(fill="x")
        self.hint = ttk.Label(top, wraplength=270, foreground=WARN_COLOR,
                              justify="left")
        ttk.Label(self, text="Zell-ID").grid(row=1, column=0, sticky="w",
                                             pady=(6, 1))
        self.cell_var = tk.StringVar()
        self.cell_entry = ttk.Entry(self, textvariable=self.cell_var)
        self.cell_entry.grid(row=1, column=1, sticky="we", pady=(6, 1))
        self.cell_entry.bind("<Return>", self._next_cell)
        ttk.Label(self, text="Profil").grid(row=2, column=0, sticky="w")
        self.profile_var = tk.StringVar()
        self.profile_box = ttk.Combobox(self, textvariable=self.profile_var,
                                        state="readonly", width=30)
        self.profile_box.grid(row=2, column=1, sticky="we", pady=1)
        self.profile_box.bind("<<ComboboxSelected>>", self._pick_profile)
        self.param_button = ttk.Button(self, text="Parameter...",
                                       command=self._edit)
        self.param_button.grid(row=3, column=1, sticky="e", pady=1)
        self.summary = ttk.Label(self, wraplength=270, foreground=HINT_COLOR,
                                 justify="left")
        self.summary.grid(row=4, column=0, columnspan=2, sticky="we",
                          pady=(2, 6))
        self.values = {}
        for row, (key, label) in enumerate(self.VALUE_ROWS, 5):
            ttk.Label(self, text=label).grid(row=row, column=0, sticky="w")
            var = tk.StringVar(value="-")
            ttk.Label(self, textvariable=var,
                      font=("Consolas", 10)).grid(row=row, column=1,
                                                  sticky="e")
            self.values[key] = var
        row = 5 + len(self.VALUE_ROWS)
        self.chart = tk.Canvas(self, width=270, height=120, bg="white",
                               highlightthickness=1,
                               highlightbackground="#bbb")
        self.chart.grid(row=row, column=0, columnspan=2, sticky="we",
                        pady=(6, 2))
        self.chart.bind("<Double-Button-1>", lambda event: self._maximize())
        chart_buttons = ttk.Frame(self)
        chart_buttons.grid(row=row + 1, column=0, columnspan=2, sticky="we",
                           pady=(0, 6))
        ttk.Button(chart_buttons, text="Kurve l\u00f6schen",
                   command=self.clear_history).pack(side="left", expand=True,
                                                    fill="x")
        ttk.Button(chart_buttons, text="Vergr\u00f6\u00dfern",
                   command=self._maximize).pack(side="left", expand=True,
                                                fill="x", padx=(2, 0))
        self.chart_window = None
        buttons = ttk.Frame(self)
        buttons.grid(row=row + 2, column=0, columnspan=2, sticky="we")
        self.start_button = ttk.Button(buttons, text="Start",
                                       command=self._start)
        self.start_button.pack(side="left", expand=True, fill="x")
        self.stop_button = ttk.Button(buttons, text="Stopp",
                                      command=self._stop)
        self.stop_button.pack(side="left", expand=True, fill="x", padx=2)
        self.report_button = ttk.Button(buttons, text="Bericht",
                                        command=self._open_report)
        self.report_button.pack(side="left", expand=True, fill="x")
        self.report_button.state(["disabled"])
        self.set_profile(self.profile)

    def refresh_profiles(self):
        self.profile_box["values"] = self.app.profile_names()

    def set_profile(self, profile):
        self.profile = dict(profile)
        self.refresh_profiles()
        self.profile_var.set(self.profile.get("name", ""))
        self.summary.configure(text=core.profile_summary(self.profile))

    def _pick_profile(self, event=None):
        profile = self.app.find_profile(self.profile_var.get())
        if profile is not None:
            self.set_profile(profile)

    def _edit(self):
        ParamDialog(self.app, self)

    def _next_cell(self, event=None):
        cards = self.app.cards
        cards[self.slot % len(cards)].cell_entry.focus_set()
        return "break"

    def _start(self):
        self.app.start_slot(self)

    def _stop(self):
        self.app.stop_slot(self)

    def _open_report(self):
        if self.report and os.path.exists(self.report):
            webbrowser.open(pathlib.Path(self.report).resolve().as_uri())

    def clear_history(self):
        """Clears only the displayed curve; logs are not affected."""
        self.history.clear()
        self.draw_chart()

    def _maximize(self):
        if self.chart_window is None:
            self.chart_window = ChartWindow(self)
        else:
            self.chart_window.deiconify()
            self.chart_window.lift()

    def set_running(self, running):
        self.running = running
        state = ["disabled"] if running else ["!disabled"]
        for widget in (self.cell_entry, self.param_button):
            widget.state(state)
        box_state = ["disabled"] if running else ["readonly", "!disabled"]
        self.profile_box.state(box_state)
        self.start_button.state(state)
        self.phase_text = ""
        if running:
            self.history.clear()
            self.finished_text = ""

    def update_sample(self, sample):
        new_cell = (sample.status != "Empty"
                    and self.last_status in ("Empty", ""))
        self.last_status = sample.status
        values = self.values
        values["voltage"].set("%.3f V" % sample.voltage)
        values["current"].set("%+.3f A" % sample.current)
        values["capacity"].set("%.0f mAh" % (sample.capacity * 1000.0))
        values["energy"].set("%.0f mWh" % (sample.energy * 1000.0))
        values["ir"].set("%d m\u03a9" % sample.ir if sample.ir else "-")
        values["stage"].set(sample.stage_time or "-")
        values["cycle"].set("%d" % sample.cycle if sample.cycle else "-")
        values["led"].set(LED_NAMES.get(sample.led, sample.led))
        values["program"].set(sample.program or "-")
        text = core.status_text(sample.status)
        if self.running:
            text = "%s: %s" % ("Mitschrift" if self.origin == "device"
                               else "PC", text)
            if self.phase_text:
                text = "%s\n%s" % (self.phase_text, text)
        elif self.finished_text:
            if sample.status == "Empty":
                self.finished_text = ""
            else:
                text = "%s\n%s" % (self.finished_text, text)
        self.banner.configure(text=text, bg=LED_COLORS.get(sample.led,
                                                           "#f6f6f6"))
        hint = "" if self.running else core.slot_hint(
            sample.status, sample.led, sample.voltage, sample.program_type,
            sample.program)
        self.hint.configure(text=hint)
        if hint:
            self.hint.pack(fill="x", pady=(2, 0))
        else:
            self.hint.pack_forget()
        if new_cell and not self.running:
            # keep the curve after removal, start a new one for a new cell
            self.history.clear()
        if sample.status != "Empty" or self.running:
            self.history.append((sample.time, sample.voltage,
                                 sample.current, sample.capacity * 1000.0,
                                 sample.energy * 1000.0, sample.status))
        self.draw_chart()
        if self.chart_window is not None:
            self.chart_window.redraw()

    def set_offline(self):
        self.banner.configure(text="nicht verbunden", bg="#f6f6f6")
        self.hint.pack_forget()
        self.last_status = ""
        for var in self.values.values():
            var.set("-")

    def draw_chart(self):
        canvas = self.chart
        canvas.delete("all")
        width = canvas.winfo_width()
        height = canvas.winfo_height()
        width = width if width > 20 else 270
        height = height if height > 20 else 120
        points = list(self.history)
        if len(points) < 2:
            canvas.create_text(width // 2, height // 2, fill="#999",
                               text="Kurve erscheint nach dem Start")
            return
        step = max(1, len(points) // 300)
        points = points[::step] + ([points[-1]] if step > 1 else [])
        t0 = points[0][0]
        secs = [(p[0] - t0).total_seconds() for p in points]
        t_span = max(secs[-1], 1.0)
        # voltage top, current bottom: separate panels, never on top of
        # each other (1.5 V cells: 1.4 V discharge vs -0.5 A)
        split = 14 + (height - 34) * 0.55
        bands = {1: (14, split - 3), 2: (split + 11, height - 14)}
        for index, color in ((1, VOLT_COLOR), (2, AMP_COLOR)):
            band_top, band_bottom = bands[index]
            values = [p[index] for p in points]
            lo, hi = min(values), max(values)
            if hi - lo < 0.02:
                lo, hi = lo - 0.01, hi + 0.01
            coords = []
            for sec, point in zip(secs, points):
                coords.append(4 + (width - 8) * sec / t_span)
                coords.append(band_bottom - (band_bottom - band_top)
                              * (point[index] - lo) / (hi - lo))
            canvas.create_line(*coords, fill=color, width=1.5)
            label = "%.3f \u2013 %.3f V" if index == 1 \
                else "%+.3f \u2013 %+.3f A"
            canvas.create_text(4, band_top - 7, anchor="w", fill=color,
                               font=("Segoe UI", 8),
                               text=label % (min(values), max(values)))
        canvas.create_line(4, split + 4, width - 4, split + 4,
                           fill="#e4e4e4")
        minutes = t_span / 60.0
        canvas.create_text(width // 2, height - 6, fill="#666",
                           font=("Segoe UI", 8),
                           text="%.0f min" % minutes if minutes >= 1
                           else "%.0f s" % t_span)


def time_axis(span):
    """(divisor, unit) for the time axis of a curve of span seconds."""
    if span >= 7200:
        return 3600.0, "h"
    if span >= 120:
        return 60.0, "min"
    return 1.0, "s"


def nice_ticks(lo, hi, count=8):
    """Round axis ticks (steps 1/2/2,5/5 x 10^n) inside lo..hi."""
    raw = max((hi - lo) / count, 1e-9)
    power = 10 ** math.floor(math.log10(raw))
    step = next(m * power for m in (1, 2, 2.5, 5, 10) if m * power >= raw)
    first = math.ceil(lo / step - 1e-9) * step
    return [first + i * step for i in range(int((hi - first) / step) + 1)]


class ChartWindow(tk.Toplevel):
    """Large live curve of one slot.

    Voltage (top) and current (bottom) have their own panels so the curves
    never cover each other. Dragging with the left mouse button over a time
    range zooms in (axes scale to that range), double-click or "Gesamt"
    shows everything again. The mouse shows the values at every point.
    """

    LEFT, RIGHT, TOP, BOTTOM, GAP = 78, 24, 16, 46, 26
    VOLT_SHARE = 0.58

    def __init__(self, card):
        tk.Toplevel.__init__(self, card.app.root)
        self.card = card
        self.geometry("1100x660")
        self.minsize(600, 400)
        self.canvas = tk.Canvas(self, bg="white", highlightthickness=0)
        self.canvas.pack(fill="both", expand=True)
        bar = ttk.Frame(self, padding=(8, 4))
        bar.pack(fill="x")
        ttk.Button(bar, text="Kurve l\u00f6schen",
                   command=card.clear_history).pack(side="right")
        ttk.Button(bar, text="Gesamt anzeigen",
                   command=self.reset_zoom).pack(side="right", padx=4)
        self.info = tk.StringVar()
        ttk.Label(bar, textvariable=self.info,
                  font="TkFixedFont").pack(side="left")
        self.points = []
        self.secs = []
        self.mouse_x = None
        self.scale = None
        self.view = None
        self.drag_x = None
        self.canvas.bind("<Configure>", lambda event: self.redraw())
        self.canvas.bind("<Motion>", self._motion)
        self.canvas.bind("<Button-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Double-Button-1>", lambda event: self.reset_zoom())
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.redraw()
        self.lift()
        self.focus_force()
        # macOS delivers <Motion> only to the active window and sends
        # <Leave> while the canvas is redrawn: poll the pointer instead
        self._poll_pointer()

    def _poll_pointer(self):
        if not self.winfo_exists():
            return
        try:
            px, py = self.canvas.winfo_pointerxy()
            x = px - self.canvas.winfo_rootx()
            y = py - self.canvas.winfo_rooty()
            inside = (0 <= x < self.canvas.winfo_width()
                      and 0 <= y < self.canvas.winfo_height())
        except tk.TclError:
            inside = False
        if inside and x != self.mouse_x:
            self.mouse_x = x
            self._hover(x)
        elif not inside and self.mouse_x is not None:
            self._leave()
        self.after(100, self._poll_pointer)

    def _close(self):
        self.card.chart_window = None
        self.destroy()

    # zoom -------------------------------------------------------------
    def reset_zoom(self):
        self.view = None
        self.redraw()

    def _press(self, event):
        self.drag_x = event.x
        self._motion(event)

    def _drag(self, event):
        self._motion(event)
        self.canvas.delete("zoom")
        if self.scale is None or self.drag_x is None:
            return
        s = self.scale
        left, right = sorted((self.drag_x, event.x))
        left, right = max(left, s["x0"]), min(right, s["x1"])
        if right > left:
            self.canvas.create_rectangle(
                left, s["panels"][0][0], right, s["panels"][1][1],
                outline="#4a78c2", fill="#4a78c2", stipple="gray25",
                tags="zoom")

    def _release(self, event):
        self.canvas.delete("zoom")
        start_x, self.drag_x = self.drag_x, None
        if self.scale is None or start_x is None \
                or abs(event.x - start_x) < 8:
            return
        sec_a, sec_b = sorted((self._sec(start_x), self._sec(event.x)))
        if sec_b - sec_a < 2:
            return
        origin = self.points[0][0]
        self.view = (origin + datetime.timedelta(seconds=sec_a),
                     origin + datetime.timedelta(seconds=sec_b))
        self.redraw()

    # drawing ----------------------------------------------------------
    def redraw(self):
        canvas = self.canvas
        canvas.delete("all")
        cell = self.card.cell_var.get().strip()
        self.title("Schacht %d - Verlauf%s" % (
            self.card.slot, " Zelle %s" % cell if cell else ""))
        width, height = canvas.winfo_width(), canvas.winfo_height()
        if width < 100 or height < 100:
            width, height = 1100, 620
        self.points = list(self.card.history)
        self.scale = None
        if len(self.points) < 2:
            self.secs = []
            canvas.create_text(width // 2, height // 2, fill="#999",
                               text="Noch keine Kurve")
            self.info.set("")
            return
        origin = self.points[0][0]
        self.secs = [(p[0] - origin).total_seconds() for p in self.points]
        if self.view is None:
            v0, v1 = 0.0, max(self.secs[-1], 1.0)
        else:
            v0 = max(0.0, (self.view[0] - origin).total_seconds())
            v1 = (self.view[1] - origin).total_seconds()
        lo_i = bisect.bisect_left(self.secs, v0)
        hi_i = bisect.bisect_right(self.secs, v1)
        if hi_i - lo_i < 2:
            if self.view is not None:
                self.view = None
                self.redraw()
            return
        x0, x1 = self.LEFT, width - self.RIGHT
        top, bottom = self.TOP, height - self.BOTTOM
        split = top + (bottom - top - self.GAP) * self.VOLT_SHARE
        panels = []
        for index, (p_top, p_bottom) in ((1, (top, split)),
                                         (2, (split + self.GAP, bottom))):
            values = [p[index] for p in self.points[lo_i:hi_i]]
            lo, hi = min(values), max(values)
            if index == 2:
                lo, hi = min(lo, 0.0), max(hi, 0.0)
            pad = max((hi - lo) * 0.08, 0.005 if index == 1 else 0.01)
            panels.append((p_top, p_bottom, lo - pad, hi + pad))
        self.scale = {"x0": x0, "x1": x1, "v0": v0, "v1": v1,
                      "lo_i": lo_i, "hi_i": hi_i, "panels": panels}
        font = ("Segoe UI", 9)
        divisor, unit = time_axis(v1 - v0 if self.view else v1)
        time_ticks = nice_ticks(v0 / divisor, v1 / divisor, count=10)
        for axis, (p_top, p_bottom, lo, hi) in enumerate(panels):
            color = VOLT_COLOR if axis == 0 else AMP_COLOR
            canvas.create_rectangle(x0, p_top, x1, p_bottom, outline="#999")
            for value in nice_ticks(lo, hi, count=6 if axis == 0 else 4):
                y = self._y(value, axis)
                canvas.create_line(x0, y, x1, y, fill="#ececec")
                canvas.create_text(x0 - 6, y, anchor="e", fill=color,
                                   font=font,
                                   text=core.format_number(value, 3 if (
                                       hi - lo) < 0.1 else 2))
            for value in time_ticks:
                x = self._x(value * divisor)
                canvas.create_line(x, p_top, x, p_bottom, fill="#ececec")
            canvas.create_text(16, (p_top + p_bottom) / 2, angle=90,
                               fill=color, font=font,
                               text="Spannung V" if axis == 0 else "Strom A")
        for value in time_ticks:
            canvas.create_text(self._x(value * divisor), bottom + 12,
                               font=font, fill=TEXT_COLOR,
                               text=core.format_number(value, 1))
        zoom = (" \u2013 Ausschnitt, Doppelklick = Gesamt" if self.view
                else " \u2013 Bereich mit der Maus aufziehen = Zoom")
        canvas.create_text((x0 + x1) // 2, height - 12, font=font,
                           fill=TEXT_COLOR,
                           text="Zeit in %s ab Start %s%s" % (
                               unit, origin.strftime("%d.%m. %H:%M:%S"),
                               zoom))
        step = max(1, (hi_i - lo_i) // max(int(x1 - x0), 1))
        indexes = list(range(lo_i, hi_i, step))
        if indexes[-1] != hi_i - 1:
            indexes.append(hi_i - 1)
        for axis, color in ((0, VOLT_COLOR), (1, AMP_COLOR)):
            coords = []
            for i in indexes:
                coords += [self._x(self.secs[i]),
                           self._y(self.points[i][axis + 1], axis)]
            canvas.create_line(*coords, fill=color, width=1.6)
        if self.mouse_x is None:
            self.info.set("Maus \u00fcber die Kurve bewegen, um die Werte "
                          "zu sehen")
        else:
            self._hover(self.mouse_x)

    def _x(self, sec):
        s = self.scale
        return s["x0"] + (s["x1"] - s["x0"]) * (sec - s["v0"]) / max(
            s["v1"] - s["v0"], 1e-9)

    def _sec(self, x):
        s = self.scale
        x = min(max(x, s["x0"]), s["x1"])
        return s["v0"] + (s["v1"] - s["v0"]) * (x - s["x0"]) / (
            s["x1"] - s["x0"])

    def _y(self, value, axis):
        p_top, p_bottom, lo, hi = self.scale["panels"][axis]
        return p_bottom - (p_bottom - p_top) * (value - lo) / (hi - lo)

    def _motion(self, event):
        self.mouse_x = event.x
        self._hover(event.x)

    def _leave(self, event=None):
        self.mouse_x = None
        self.canvas.delete("hover")

    def _hover(self, x):
        canvas = self.canvas
        canvas.delete("hover")
        s = self.scale
        if s is None or not s["x0"] <= x <= s["x1"]:
            return
        sec = self._sec(x)
        i = bisect.bisect_left(self.secs, sec, s["lo_i"], s["hi_i"])
        if i >= s["hi_i"] or (i > s["lo_i"] and sec - self.secs[i - 1]
                              < self.secs[i] - sec):
            i -= 1
        when, volt, amp, mah, mwh, status = self.points[i]
        px = self._x(self.secs[i])
        canvas.create_line(px, s["panels"][0][0], px, s["panels"][1][1],
                           fill="#888", dash=(3, 3), tags="hover")
        for axis, value, color in ((0, volt, VOLT_COLOR),
                                   (1, amp, AMP_COLOR)):
            py = self._y(value, axis)
            canvas.create_oval(px - 4, py - 4, px + 4, py + 4, fill=color,
                               outline="white", tags="hover")
        lines = ["%s  (+%s)" % (when.strftime("%d.%m. %H:%M:%S"),
                                core.duration_text(self.secs[i])),
                 "Spannung  %.3f V" % volt, "Strom     %+.3f A" % amp,
                 "Kapazit\u00e4t %.0f mAh" % mah,
                 "Energie   %.0f mWh" % mwh, "Status    %s" % status]
        text = canvas.create_text(0, 0, anchor="nw", text="\n".join(lines),
                                  fill=TEXT_COLOR, font="TkFixedFont",
                                  tags="hover")
        left, top, right, bottom = canvas.bbox(text)
        box_w, box_h = right - left + 12, bottom - top + 10
        bx = px + 14 if px + 14 + box_w < s["x1"] else px - 14 - box_w
        by = s["panels"][0][0] + 6
        canvas.coords(text, bx + 6, by + 5)
        rect = canvas.create_rectangle(bx, by, bx + box_w, by + box_h,
                                       fill="#fffff0", outline="#999",
                                       tags="hover")
        canvas.tag_lower(rect, text)
        self.info.set("  |  ".join(lines))


class App(object):
    def __init__(self, root, args):
        self.root = root
        self.settings = load_settings()
        if args.log_dir:
            self.settings["log_dir"] = args.log_dir
        self.events = queue.Queue()
        self.worker = None
        self.activation_enabled = None
        self.session_log = None
        self.device_window = None
        self.device_calls = {}
        self.call_ids = itertools.count(1)
        root.title("%s %s" % (TITLE, VERSION_TEXT))
        root.minsize(1180, 760)
        root.protocol("WM_DELETE_WINDOW", self.close)
        root.report_callback_exception = self._tk_error
        self._build_menu()
        self._build_top()
        cards = ttk.Frame(root, padding=(8, 0))
        cards.pack(fill="both", expand=True)
        self.cards = []
        stored = self.settings.get("slot_profiles", [])
        for index, slot in enumerate(core.SLOTS):
            card = SlotCard(cards, self, slot)
            card.grid(row=0, column=index, sticky="nsew", padx=4, pady=4)
            cards.columnconfigure(index, weight=1)
            if index < len(stored) and isinstance(stored[index], dict) \
                    and not core.validate_profile(stored[index]):
                card.set_profile(stored[index])
            self.cards.append(card)
        self.console = scrolledtext.ScrolledText(root, height=8,
                                                 font=("Consolas", 9))
        self.console.pack(fill="both", padx=12, pady=(0, 8))
        self.log("%s %s" % (TITLE, VERSION_TEXT))
        self.refresh_ports()
        root.after(100, self._pump)
        self.device_on_connect = getattr(args, "device_window", False)
        if args.port:
            self.port_var.set(args.port)
            self.connect()
        elif self.device_on_connect and self._port():
            self.connect()

    def _build_menu(self):
        menu = tk.Menu(self.root)
        device_menu = tk.Menu(menu, tearoff=False)
        for label, tab in (("Schacht-Steuerung ...", "slot"),
                           ("Programme im Ger\u00e4t ...", "programs"),
                           ("Ger\u00e4teeinstellungen (GSV) ...",
                            "settings")):
            device_menu.add_command(
                label=label, command=lambda t=tab: self.open_device_window(t))
        menu.add_cascade(label="Ladeger\u00e4t", menu=device_menu)
        report_menu = tk.Menu(menu, tearoff=False)
        report_menu.add_command(
            label="Zellen vergleichen ...",
            command=lambda: reports.CompareDialog(
                self.root, self.current_settings()["log_dir"]))
        report_menu.add_command(
            label="Zellhistorie ...",
            command=lambda: reports.HistoryDialog(
                self.root, self.current_settings()["log_dir"]))
        menu.add_cascade(label="Auswertung", menu=report_menu)
        help_menu = tk.Menu(menu, tearoff=False)
        help_menu.add_command(label="Bedienung", command=self._help)
        help_menu.add_command(
            label="\u00dcber", command=lambda: messagebox.showinfo(
                TITLE, "%s\nVersion %s\n\nEnova Gyrfalcon S8000, SCPI "
                "\u00fcber USB (CH340, 115200 Baud)" % (TITLE,
                                                        VERSION_TEXT)))
        menu.add_cascade(label="Hilfe", menu=help_menu)
        self.root.configure(menu=menu)

    def _build_top(self):
        top = ttk.Frame(self.root, padding=(12, 8, 12, 4))
        top.pack(fill="x")
        ttk.Label(top, text="COM-Port").grid(row=0, column=0, sticky="w")
        self.port_var = tk.StringVar()
        self.port_box = ttk.Combobox(top, textvariable=self.port_var,
                                     width=34)
        self.port_box.grid(row=0, column=1, sticky="w", padx=4)
        ttk.Button(top, text="Aktualisieren",
                   command=self.refresh_ports).grid(row=0, column=2)
        self.connect_button = ttk.Button(top, text="Verbinden",
                                         command=self.toggle_connection)
        self.connect_button.grid(row=0, column=3, padx=4)
        ttk.Button(top, text="Ladeger\u00e4t ...",
                   command=self.open_device_window).grid(row=0, column=4)
        self.device_var = tk.StringVar(value="nicht verbunden")
        ttk.Label(top, textvariable=self.device_var,
                  foreground=HINT_COLOR).grid(
                      row=0, column=5, columnspan=5, sticky="w", padx=8)
        ttk.Label(top, text="Protokollordner").grid(row=1, column=0,
                                                    sticky="w", pady=4)
        self.log_dir_var = tk.StringVar(
            value=self.settings.get("log_dir", DEFAULT_LOG_DIR))
        ttk.Entry(top, textvariable=self.log_dir_var, width=60).grid(
            row=1, column=1, columnspan=3, sticky="we", padx=4)
        ttk.Button(top, text="...", width=3,
                   command=self._pick_log_dir).grid(row=1, column=4)
        ttk.Button(top, text="Ordner \u00f6ffnen",
                   command=self._open_log_dir).grid(row=1, column=5, padx=4)
        ttk.Label(top, text="Messintervall s").grid(row=1, column=6,
                                                    padx=(12, 2))
        self.interval_var = tk.StringVar(
            value="%g" % self.settings.get("interval", 10))
        ttk.Spinbox(top, from_=2, to=600, increment=1, width=5,
                    textvariable=self.interval_var).grid(row=1, column=7)
        ttk.Button(top, text="Alle starten",
                   command=self.start_all).grid(row=1, column=8, padx=(16, 2))
        ttk.Button(top, text="Alle stoppen",
                   command=self.stop_all).grid(row=1, column=9, padx=2)
        self.auto_log_var = tk.BooleanVar(
            value=self.settings.get("auto_log", True))
        ttk.Checkbutton(
            top, text="Am Ladeger\u00e4t gestartete Abl\u00e4ufe automatisch "
            "mitschreiben (Zell-ID vorher eingeben oder scannen)",
            variable=self.auto_log_var, command=self._save).grid(
                row=2, column=1, columnspan=9, sticky="w", padx=4)
        top.columnconfigure(10, weight=1)

    def _help(self):
        window = tk.Toplevel(self.root)
        window.title("%s - Bedienung" % TITLE)
        text = scrolledtext.ScrolledText(window, width=78, height=34,
                                         font=("Consolas", 10))
        text.pack(fill="both", expand=True)
        text.insert("end", HELP_TEXT)
        text.configure(state="disabled")

    def _tk_error(self, exc_type, exc, tb):
        self.log("Fehler: %s" % "".join(
            traceback.format_exception(exc_type, exc, tb)).strip())

    def log(self, text):
        line = "%s  %s" % (datetime.datetime.now().strftime("%H:%M:%S"),
                           text)
        self.console.insert("end", line + "\n")
        self.console.see("end")
        try:
            log_dir = self.log_dir_var.get()
            os.makedirs(log_dir, exist_ok=True)
            path = os.path.join(log_dir, "sitzung_%s.log"
                                % datetime.date.today().strftime("%Y%m%d"))
            with open(path, "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (datetime.date.today().isoformat(),
                                     line))
        except OSError:
            pass

    # profiles -----------------------------------------------------------
    def user_profiles(self):
        return [p for p in self.settings.get("profiles", [])
                if isinstance(p, dict) and not core.validate_profile(p)]

    def all_profiles(self):
        return self.user_profiles() + core.BUILTIN_PROFILES

    def profile_names(self):
        return [p["name"] for p in self.all_profiles()]

    def find_profile(self, name):
        for profile in self.all_profiles():
            if profile["name"] == name:
                return dict(profile)
        return None

    def is_user_profile(self, name):
        return any(p["name"] == name for p in self.user_profiles())

    def save_user_profile(self, profile, parent=None):
        name = profile["name"]
        if any(p["name"] == name for p in core.BUILTIN_PROFILES):
            messagebox.showerror(TITLE, "\"%s\" ist ein mitgeliefertes "
                                 "Profil. Bitte einen anderen Namen "
                                 "w\u00e4hlen." % name, parent=parent)
            return False
        profiles = [p for p in self.user_profiles() if p["name"] != name]
        profiles.insert(0, dict(profile))
        self.settings["profiles"] = profiles
        self._save()
        for card in self.cards:
            card.refresh_profiles()
        self.log("Profil gespeichert: %s" % name)
        return True

    def delete_user_profile(self, name):
        self.settings["profiles"] = [p for p in self.user_profiles()
                                     if p["name"] != name]
        self._save()
        for card in self.cards:
            card.refresh_profiles()
        self.log("Profil gel\u00f6scht: %s" % name)

    # settings ---------------------------------------------------------
    def current_settings(self):
        try:
            interval = max(2.0, parse_number(self.interval_var.get()))
        except ValueError:
            interval = 10.0
        return {"log_dir": self.log_dir_var.get().strip() or DEFAULT_LOG_DIR,
                "interval": interval}

    def _snapshot(self):
        """Settings for the Worker thread (read in the Tk thread only)."""
        data = self.current_settings()
        data["auto_log"] = bool(self.auto_log_var.get())
        data["cell_ids"] = dict((c.slot, c.cell_var.get().strip())
                                for c in getattr(self, "cards", []))
        self.worker_settings = data

    def _worker_settings(self):
        return dict(self.worker_settings)

    def _save(self):
        current = self.current_settings()
        self.settings.update(current)
        self.settings["auto_log"] = bool(self.auto_log_var.get())
        self.settings["port"] = self._port()
        self.settings["slot_profiles"] = [c.profile for c in self.cards] \
            if hasattr(self, "cards") else []
        try:
            save_settings(self.settings)
        except OSError as exc:
            self.log("Einstellungen nicht gespeichert: %s" % exc)

    def _pick_log_dir(self):
        path = filedialog.askdirectory(initialdir=self.log_dir_var.get())
        if path:
            self.log_dir_var.set(os.path.normpath(path))
            self._save()

    def _open_log_dir(self):
        path = self.current_settings()["log_dir"]
        os.makedirs(path, exist_ok=True)
        if sys.platform == "win32":
            os.startfile(path)
        else:
            subprocess.Popen(["open" if sys.platform == "darwin"
                              else "xdg-open", path])

    # connection -------------------------------------------------------
    def refresh_ports(self):
        ports = sorted(list_ports.comports(), key=lambda p: p.device)
        values = ["%s - %s" % (p.device, p.description) for p in ports]
        self.port_box["values"] = values
        if self.port_var.get():
            return
        wanted = self.settings.get("port")
        choice = None
        for port, value in zip(ports, values):
            if port.device == wanted:
                choice = value
        if choice is None:
            for port, value in zip(ports, values):
                if port.vid == CH340_VID:
                    choice = value
                    break
        if choice is None and values:
            choice = values[0]
        if choice:
            self.port_var.set(choice)

    def _port(self):
        return self.port_var.get().split(" ")[0].strip()

    def toggle_connection(self):
        if self.worker is None:
            self.connect()
        else:
            self.disconnect()

    def connect(self):
        port = self._port()
        if not port:
            messagebox.showerror(TITLE, "Bitte einen COM-Port w\u00e4hlen.")
            return
        self._save()
        self._snapshot()
        self.worker = Worker(port, self.events, self._worker_settings,
                             self.settings.get("active_runs", []))
        self.worker.start()
        self.connect_button.configure(text="Trennen")
        self.device_var.set("verbinde mit %s ..." % port)

    def _running_cards(self):
        return [c for c in self.cards if c.running]

    def _ask_stop_runs(self, action):
        """True = stop runs, False = keep them running, None = cancel."""
        running = self._running_cards()
        if not running:
            return False
        return messagebox.askyesnocancel(
            TITLE, "In Schacht %s l\u00e4uft noch ein Ablauf.\n\n"
            "Ja = Abl\u00e4ufe stoppen und %s\n"
            "Nein = am Ladeger\u00e4t weiterlaufen lassen (das Protokoll "
            "endet jetzt)\nAbbrechen = zur\u00fcck"
            % (", ".join(str(c.slot) for c in running), action))

    def disconnect(self, wait=False):
        if self.worker is None:
            return True
        stop_runs = self._ask_stop_runs("trennen")
        if stop_runs is None:
            return False
        worker = self.worker
        worker.submit(worker.shutdown, stop_runs)
        if wait:
            worker.join(timeout=10)
            self._pump(once=True)
        return True

    def start_slot(self, card):
        if self.worker is None:
            messagebox.showerror(TITLE, "Erst mit dem Ladeger\u00e4t "
                                 "verbinden.")
            return
        errors = core.validate_profile(card.profile)
        if errors:
            messagebox.showerror(TITLE, "\n".join(errors))
            return
        if card.profile["task"] in core.REPAIR_TASKS \
                and int(card.profile["activation_rounds"]) > 0 \
                and self.activation_enabled is False:
            if not messagebox.askyesno(
                    TITLE, "Die 0-V-Aktivierung ist im Ladeger\u00e4t "
                    "ausgeschaltet (GSV: ACTIVATE BATT ENABLE).\n\n"
                    "Jetzt einschalten? Die Einstellung wird dauerhaft im "
                    "Ladeger\u00e4t gespeichert.\n\nNein = Reparatur ohne "
                    "Aktivierung (0-V-Zellen werden als defekt gemeldet)."):
                card.profile = dict(card.profile, activation_rounds=0)
            else:
                self.worker.submit(self.worker.enable_activation)
        self._save()
        card.start_button.state(["disabled"])
        self.log("Schacht %d: Start %s - %s" % (
            card.slot, card.profile["name"],
            core.profile_summary(card.profile)))
        self.worker.submit(self.worker.start_slot, card.slot,
                           card.cell_var.get(), dict(card.profile))

    def stop_slot(self, card):
        if self.worker is None:
            return
        self.worker.submit(self.worker.stop_slot, card.slot)

    # device window ----------------------------------------------------
    def open_device_window(self, tab="slot"):
        if self.worker is None:
            messagebox.showerror(TITLE, "Erst mit dem Ladeger\u00e4t "
                                 "verbinden.")
            return
        if self.device_window is None:
            self.device_window = device_gui.DeviceWindow(self, tab)
        else:
            self.device_window.show(tab)

    def device_call(self, fn, args, callback):
        """Runs fn(worker, *args) in the Worker; callback(ok, value)."""
        if self.worker is None:
            return False
        token = next(self.call_ids)
        self.device_calls[token] = callback
        self.worker.submit(self.worker.device_call, token, fn, args)
        return True

    def start_all(self):
        started = 0
        for card in self.cards:
            if not card.running and card.last_status not in ("", "Empty"):
                self.start_slot(card)
                started += 1
        if not started:
            self.log("Kein belegter, freier Schacht zum Starten")

    def stop_all(self):
        running = self._running_cards()
        if running and messagebox.askyesno(
                TITLE, "Alle laufenden Abl\u00e4ufe stoppen?"):
            for card in running:
                self.stop_slot(card)

    # events -----------------------------------------------------------
    def _pump(self, once=False):
        try:
            while True:
                event = self.events.get_nowait()
                self._handle(event[0], event[1:])
        except queue.Empty:
            pass
        self._snapshot()
        if not once:
            self.root.after(100, self._pump)

    def _handle(self, kind, data):
        if kind == "log":
            self.log(data[0])
        elif kind == "poll":
            for card, sample in zip(self.cards, data[0]):
                card.update_sample(sample)
        elif kind == "connected":
            self.device_var.set(data[0])
            self.log("Verbunden: %s" % data[0])
            if self.device_on_connect:
                self.device_on_connect = False
                self.open_device_window()
        elif kind == "link":
            self.device_var.set("Verbindung unterbrochen ...")
            for card in self.cards:
                card.set_offline()
        elif kind == "connect_failed":
            self.log("Verbindung fehlgeschlagen: %s" % data[0])
            messagebox.showerror(TITLE, "Verbindung fehlgeschlagen:\n%s"
                                 % data[0])
        elif kind == "disconnected":
            self.worker = None
            calls, self.device_calls = self.device_calls, {}
            for callback in calls.values():
                callback(False, "Verbindung getrennt")
            self.connect_button.configure(text="Verbinden")
            self.device_var.set("nicht verbunden")
            for card in self.cards:
                card.set_running(False)
                card.set_offline()
            self.log("Getrennt")
        elif kind == "started":
            slot, cell_id, csv_path, profile, note = data[:5]
            card = self.cards[slot - 1]
            card.origin = data[5] if len(data) > 5 else "pc"
            card.set_running(True)
            card.cell_var.set(cell_id)
            card.set_profile(profile)
            self.log("Schacht %d %s, Zelle %s, Protokoll %s"
                     % (slot, note, cell_id, csv_path))
        elif kind == "config":
            self.activation_enabled = data[0]
        elif kind == "device_result":
            token, ok, value = data
            callback = self.device_calls.pop(token, None)
            if callback is not None:
                if not ok:
                    self.log("Ladeger\u00e4t: %s" % value)
                callback(ok, value)
        elif kind == "phase":
            slot, text = data
            self.cards[slot - 1].phase_text = text
            self.log("Schacht %d: %s" % (slot, text))
        elif kind == "runs":
            self.settings["active_runs"] = data[0]
            self._save()
        elif kind == "warning":
            slot, reason = data
            self.log("Schacht %d: %s" % (slot, reason))
            messagebox.showwarning(TITLE, "Schacht %d:\n%s" % (slot, reason))
        elif kind == "start_failed":
            slot, reason = data
            card = self.cards[slot - 1]
            card.set_running(False)
            self.log("Schacht %d: Start fehlgeschlagen: %s" % (slot, reason))
            messagebox.showerror(TITLE, "Schacht %d: Start fehlgeschlagen\n"
                                 "%s" % (slot, reason))
        elif kind == "finished":
            slot, result, report = data[:3]
            card = self.cards[slot - 1]
            card.set_running(False)
            if len(data) > 3 and data[3] == "device":
                # the next cell started at the charger needs a new ID
                card.cell_var.set("")
            card.report = report
            card.report_button.state(["!disabled"])
            card.finished_text = "Fertig: %s" % result
            card.banner.configure(text=card.finished_text)
            self.log("Schacht %d beendet: %s - Bericht %s"
                     % (slot, result, report))
            self.root.bell()

    def close(self):
        if not self.disconnect(wait=True):
            return
        self._save()
        self.root.destroy()


def main(argv=None):
    parser = argparse.ArgumentParser(description=TITLE)
    parser.add_argument("--port", help="COM-Port, z. B. COM20 "
                        "(verbindet sofort)")
    parser.add_argument("--log-dir", help="Protokollordner")
    parser.add_argument("--device-window", action="store_true",
                        help="verbindet und \u00f6ffnet das Fenster "
                        "\"Ladeger\u00e4t\"")
    args = parser.parse_args(argv)
    root = tk.Tk()
    App(root, args)
    root.mainloop()


if __name__ == "__main__":
    main()
