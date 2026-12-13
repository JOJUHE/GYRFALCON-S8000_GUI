"""Gyrfalcon S8000 core - SCPI driver, cell profiles and cell logs.

Enova Gyrfalcon S8000: universal charger/analyser with 4 slots, CH340
USB serial port (115200 8N1), SCPI text commands terminated by CR LF
(Enova "SCPI Command Reference and Examples with TestController Scripts",
serial interface from firmware 3.0.33).

Slots are run in "PC control" mode, so nothing is written to the Flash of
the charger:

    CONTrol:TRANsferChannelControlToPC Ch1,Yes
    PROGram:TYPE Ch1,Li ... (temporary program 255 of the slot)
    CONTrol:PROCess:STARt Ch1
    STATus:CONTrol:PROCess:COMPleted? Ch1   -> "Completed" when finished
    CONTrol:RELEase Ch1

Every run is logged as CSV (measurement series), HTML report with curves
and one line in the summary CSV of the log folder.

Device functions like TestController (Enova TC definition file 1.7.9):
GSV settings (CONFig:...), the 32 stored programs (read with
PROGram:...? <n>, stored via CONTrol:PROGram:PREProcess None ->
PROGram:SETUp/SERIalno None,<n> -> values -> CONTrol:PROGram:SAVE None ->
CONTrol:PROGram:COMPleted None) and super control of a slot
(SUPEr:PROGram:SETUp, SUPEr:PROGram:<value>, SUPEr:CONTrol:RUN/STOP).

    python s8000_core.py --port COM20      (prints identity and slots)
"""

import argparse
import csv
import datetime
import html
import os
import re
import threading
import time

try:
    import serial
except ImportError:  # pragma: no cover - only the GUI needs pyserial
    serial = None

SCRIPT_VERSION = "01.04R000"
SCRIPT_DATE = "12.12.2026"
AI_CREDITS_USED = 13140

BAUDRATE = 115200
SLOTS = (1, 2, 3, 4)
EOL = b"\r\n"

ERROR_TEXT = {
    -100: "Befehlsfehler",
    -109: "Parameter fehlt",
    -113: "unbekannter Befehl",
    -120: "Zahlenformat falsch",
    -140: "Zeichenparameter falsch",
    -200: "Ausf\u00fchrungsfehler",
    -221: "Einstellungskonflikt",
    -222: "Wert au\u00dferhalb des Bereichs",
    -224: "unzul\u00e4ssiger Wert",
}
ERROR_RE = re.compile(r"-\d{3}")

# charger end states with a hint what to change
STATUS_HINTS = {
    "ErrMaxCap": "Max. Kapazit\u00e4t des Profils erreicht \u2013 Wert unter "
                 "Parameter erh\u00f6hen (bis 9999 mAh)",
    "ErrTimeout": "Max. Lade-/Entladezeit erreicht \u2013 Zeit unter "
                  "Parameter erh\u00f6hen",
    "ErrVoltOver": "Spannung zu hoch \u2013 Zelltyp pr\u00fcfen",
}


def error_text(status):
    """'FEHLER (status)' plus a hint for known charger errors."""
    hint = next((h for key, h in STATUS_HINTS.items() if key in status), "")
    return "FEHLER (%s)%s" % (status, " \u2013 " + hint if hint else "")


# STATus? texts in German for the slot cards (raw texts stay in the logs)
STATUS_TEXT = {
    "Empty": "leer",
    "Ready": "bereit",
    "Accessed": "Zelle erkannt",
    "Default Setup": "Einstellmen\u00fc am Ger\u00e4t offen",
    "Charging": "l\u00e4dt",
    "CC_Charging": "l\u00e4dt (Konstantstrom)",
    "CV_Charging": "l\u00e4dt (Konstantspannung)",
    "Charge Done": "Laden fertig",
    "CC_DISCharging": "entl\u00e4dt",
    "Discharging": "entl\u00e4dt",
    "Discharge Done": "Entladen fertig",
    "Cycle Done": "Zyklus fertig",
    "0V Activation": "0-V-Aktivierung",
}
# LED of the slot button (user manual): red = program runs, green =
# finished, yellow = setup menu, purple blinking = 0 V activation,
# red blinking = error, white = ready, off = empty
ACTIVE_LEDS = ("RED", "BLUE", "PURPLE BLINKING")
DONE_LED = "GREEN"
ERROR_LED = "RED BLINKING"
SETUP_LED = "YELLOW"
PROGRAM_HINT = ("am Ger\u00e4t SETUP + Schachttaste dr\u00fccken und das "
                "passende Programm w\u00e4hlen")


def status_text(status):
    """German text of a charger status."""
    if not status:
        return ""
    if "Err" in status:
        return error_text(status)
    if status in STATUS_TEXT:
        return STATUS_TEXT[status]
    if status.startswith("Done"):
        return "fertig (%s)" % status
    return status


def slot_hint(status, led, voltage, program_type, program_label):
    """Hint for an idle slot whose state needs an action (empty if ok).
    12.12.2026: the display showed "Check Batt Type" for a 1.5 V cell in a
    slot with a Li-ion 4.2 V program, STATus? only returned "Ready"."""
    if status == "Empty":
        return ""
    if status == SETUP_STATUS or led == SETUP_LED:
        return ("Einstellmen\u00fc am Ger\u00e4t offen \u2013 Men\u00fc "
                "verlassen, notfalls Ger\u00e4t aus- und einschalten")
    if led == ERROR_LED:
        return ("Fehler am Ger\u00e4t \u2013 Anzeige am Ladeger\u00e4t "
                "pr\u00fcfen")
    if status not in ("Ready", "Accessed") or not program_type:
        return ""
    mismatch = ""
    if program_type in LI and 0.8 <= voltage < 1.9:
        mismatch = "1,5-V-Li-Ion oder NiMH"
    elif program_type in ("LD", "Ni") and voltage >= 1.9:
        mismatch = "Li-Ion oder LiFePO4"
    if not mismatch:
        return ""
    return ("Zelle (%s V) passt nicht zu Programm %s (%s) \u2013 %s? "
            "Am Ger\u00e4t steht \"Check Batt Type\": %s"
            % (format_number(voltage, 2), program_label,
               TYPE_NAMES.get(program_type, program_type), mismatch,
               PROGRAM_HINT))


TYPES = [
    ("Li", "Li-Ion 4,20 V"),
    ("Li430", "Li-Ion 4,30 V"),
    ("Li435", "Li-Ion 4,35 V"),
    ("LF", "LiFePO4 3,60 V"),
    ("Ni", "NiMH / NiCd"),
    ("LD", "Li-Ion 1,5 V (Akku mit Regler)"),
]
TYPE_NAMES = dict(TYPES)
TASK_NAMES = {
    "C": "Laden",
    "D": "Entladen",
    "Cy": "Zyklus / Kapazit\u00e4tstest",
    "St": "Lagerspannung",
    "Re": "Refresh",
    "Br": "Break-in (Formieren)",
    "Rp": "Reparatur 0 V (Aktivieren + Laden)",
    "RpT": "Reparatur + Kapazit\u00e4tstest mit Bewertung",
}
# PC-side workflows (no charger task): 0 V activation, charge, test
REPAIR_TASKS = {"Rp", "RpT"}
LI = {"Li", "Li430", "Li435", "LF"}
NOT_LD = LI | {"Ni"}
ALL_TYPES = NOT_LD | {"LD"}
TYPE_TASKS = {
    "Li": ["C", "D", "Cy", "St", "Re"],
    "Li430": ["C", "D", "Cy", "St", "Re"],
    "Li435": ["C", "D", "Cy", "St", "Re"],
    "LF": ["C", "D", "Cy", "St", "Re"],
    "Ni": ["C", "D", "Cy", "Re", "Br"],
    "LD": ["RpT", "Rp", "C", "D", "Cy", "Re"],
}
MAX_END_V = {"Li": 4.20, "Li430": 4.30, "Li435": 4.35, "LF": 3.65}
CYCLE_MODES = [
    ("CDC", "Laden > Entladen > Laden"),
    ("DCD", "Entladen > Laden > Entladen"),
    ("CD", "Laden > Entladen"),
    ("DC", "Entladen > Laden"),
]
CYCLE_MODE_NAMES = dict(CYCLE_MODES)
DELTA_PEAK_ADVICE = 10

CHARGE_TASKS = {"C", "Cy", "St", "Re", "Br", "Rp", "RpT"}
DISCHARGE_TASKS = {"D", "Cy", "St", "Re", "Br", "RpT"}
REST_TASKS = {"Cy", "Re", "Br", "RpT"}

# Order of the 1-based indexes returned by PROGram:TYPE?/TASK?/CYCLe:MODE?
TYPE_ORDER = ["Ni", "Li", "LF", "Li430", "Li435", "LD"]
TASK_ORDER = ["C", "D", "Cy", "Br", "Re", "St"]
CYCLE_ORDER = ["CDC", "DCD", "DC", "CD"]
VERIFY_KEYS = ("charge_a", "charge_end_v", "storage_v", "discharge_a",
               "discharge_cut_v", "cycle_mode", "cycle_count")

PROGRAMS = range(32)
TEMP_PROGRAM = 255
LONG_NAME_LEN = 16
SHORT_NAME_LEN = 10
# Program names use the byte codes 0x7F..0x87 for these symbols
# (TestController replaceChars(value, "\x7f" + NAME_SYMBOLS))
NAME_SYMBOLS = "\u2191\u2193\u29bb\u23b2\u2195\u22a5\u2126\u250d\u2515"
NAME_CODE_BASE = 0x7F
CONFIG_CHANNEL = "None"
PREPROCESS_WAIT_S = 3.0
SETUP_STATUS = "Default Setup"
SETUP_HINT = ("\"Default Setup\" hei\u00dft: am Ladeger\u00e4t ist das "
              "Einstellmen\u00fc offen (gelbe LED). Men\u00fc am Ger\u00e4t "
              "verlassen, notfalls das Ger\u00e4t aus- und einschalten, dann "
              "erneut speichern.")


class Switch(object):
    """One on/off setting of the GSV menu (stored in the charger Flash)."""

    def __init__(self, key, label, scpi, words, hint=""):
        self.key = key
        self.label = label
        self.scpi = scpi
        self.words = words
        self.hint = hint


GSV_SWITCHES = [
    Switch("fans", "L\u00fcfter", "CONFig:FANS:ENABle", ("OFF", "ON")),
    Switch("key_beep", "Tastenton", "CONFig:BEEPer:KEY:ENABle",
           ("OFF", "ON")),
    Switch("done_beep", "Signalton bei Ablaufende",
           "CONFig:BEEPer:PROCesscompletion:ENABle", ("OFF", "ON")),
    Switch("screen_flash", "Bildschirm blinkt bei Ablaufende",
           "CONFig:SCREenflash:ENABle", ("NO", "YES")),
    Switch("lisp", "Li-Ion/LiFePO4-Schutz (LISP)", "CONFig:LISPfn:ENABle",
           ("OFF", "ON"), "Li-Ion/LiFePO4 unter 2 V werden nicht geladen"),
    Switch("ldsp", "1,5-V-Li-Ion-Schutz (LDSP)", "CONFig:LDSPfn:ENABle",
           ("OFF", "ON"), "1,5-V-Zellen \u00fcber 2 V werden nicht geladen"),
    Switch("autostart", "Programm beim Einlegen automatisch starten",
           "CONFig:AUTOstart:ENABle", ("NO", "YES"),
           "nicht beim ersten Einschalten"),
    Switch("test_ir", "Innenwiderstand messen", "CONFig:TESTir:ENABle",
           ("NO", "YES"), "Messwert nur zur Orientierung"),
    Switch("activation", "0-V-Aktivierung erlauben",
           "CONFig:ACTIvatebattery:ENABle", ("NO", "YES"),
           "n\u00f6tig f\u00fcr die Reparatur von 1,5-V-Zellen"),
    Switch("calibration", "Kalibrierung am Ger\u00e4t erlauben",
           "CONFig:CALIbration:ENABle", ("NO", "YES"),
           "nur f\u00fcr den Abgleich von Spannung und Strom"),
]
GSV_BY_KEY = dict((s.key, s) for s in GSV_SWITCHES)

# values that SUPEr:PROGram:... may change on a running slot program
# (TestController "Super Controller"; not for 1.5 V Li-Ion)
SUPER_KEYS = ("cycle_mode", "cycle_count", "precharge_v", "precharge_a",
              "charge_a", "charge_end_a", "charge_end_v", "target_v",
              "delta_peak", "discharge_a", "discharge_reduce_a",
              "discharge_cut_v")


class Param(object):
    """One program parameter of a profile."""

    def __init__(self, key, label, unit, scpi, lo, hi, types, tasks,
                 kind="float"):
        self.key = key
        self.label = label
        self.unit = unit
        self.scpi = scpi
        self.lo = lo
        self.hi = hi
        self.types = types
        self.tasks = tasks
        self.kind = kind

    def applies(self, cell_type, task):
        return cell_type in self.types and task in self.tasks

    def scpi_value(self, value):
        if self.kind == "choice":
            return str(value)
        if self.key == "delta_peak":
            value = int(value)
            return "Advice" if value == DELTA_PEAK_ADVICE else "%dmV" % value
        if self.unit in ("A", "V"):
            return "%.3f%s" % (float(value), self.unit)
        if self.unit == "min":
            return "%dmin" % int(value)
        if self.unit in ("mAh", "mWh"):
            return "%d%s" % (int(value), self.unit)
        return "%d" % int(value)


PARAMS = [
    Param("cycle_mode", "Zyklusablauf", "", "PROGram:CYCLe:MODE",
          None, None, ALL_TYPES, {"Cy"}, "choice"),
    Param("cycle_count", "Anzahl Zyklen", "", "PROGram:CYCLe:COUNts",
          1, 10, ALL_TYPES, {"Cy"}, "int"),
    Param("capacity", "Max. Kapazit\u00e4t (Sicherheitsabbruch)", "mAh",
          "PROGram:CAPAcity", 100, 9999, NOT_LD, CHARGE_TASKS, "int"),
    Param("capacity_mwh", "Max. Energie (Sicherheitsabbruch)", "mWh",
          "PROGram:CAPAcity", 100, 9999, {"LD"}, CHARGE_TASKS, "int"),
    Param("precharge_a", "Vorladestrom", "A", "PROGram:CURRent:PRECharge",
          0.03, 2.0, NOT_LD, CHARGE_TASKS),
    Param("precharge_v", "Vorladen bis Spannung", "V",
          "PROGram:VOLTage:PREChargetofastcharge", 0.5, 3.8, NOT_LD,
          CHARGE_TASKS),
    Param("precharge_min", "Max. Vorladezeit", "min",
          "PROGram:TIME:PRECharge", 1, 1000, NOT_LD, CHARGE_TASKS, "int"),
    Param("charge_a", "Ladestrom", "A", "PROGram:CURRent:CHARge",
          0.03, 2.0, NOT_LD, CHARGE_TASKS),
    Param("charge_end_v", "Ladeschlussspannung", "V",
          "PROGram:VOLTage:TERMination", 0.03, 4.4, LI,
          CHARGE_TASKS - {"St"}),
    Param("storage_v", "Lagerspannung", "V", "PROGram:VOLTage:TERMination",
          2.5, 4.4, LI, {"St"}),
    Param("charge_end_a", "Abschaltstrom (CV-Phase)", "A",
          "PROGram:CURRent:TERMination", 0.03, 2.0, LI, CHARGE_TASKS),
    Param("target_v", "Zielspannung NiMH", "V", "PROGram:VOLTage:TARGet",
          1.0, 2.0, {"Ni"}, CHARGE_TASKS),
    Param("delta_peak", "-dV Abschaltung (10 = Ger\u00e4teempfehlung)", "mV",
          "PROGram:DELTaPeak", 0, 10, {"Ni"}, CHARGE_TASKS, "int"),
    Param("restart_v", "Nachladen unter (0 = aus)", "V",
          "PROGram:VOLTage:RESTart", 0.0, 4.0, NOT_LD, {"C"}),
    Param("charge_min", "Max. Ladezeit", "min", "PROGram:TIME:CHARge",
          1, 1000, ALL_TYPES, CHARGE_TASKS, "int"),
    Param("discharge_a", "Entladestrom", "A", "PROGram:CURRent:DISCharge",
          0.03, 1.0, ALL_TYPES, DISCHARGE_TASKS),
    Param("discharge_reduce_a", "Entlade-Reduzierstrom", "A",
          "PROGram:CURRent:DISCharge:REDUce", 0.02, 1.0, NOT_LD,
          DISCHARGE_TASKS),
    Param("discharge_cut_v", "Entladeschlussspannung", "V",
          "PROGram:VOLTage:CUT", 0.5, 4.4, ALL_TYPES, DISCHARGE_TASKS),
    Param("discharge_min", "Max. Entladezeit", "min", "PROGram:TIME:CUT",
          1, 1000, ALL_TYPES, DISCHARGE_TASKS, "int"),
    Param("rest_charge_min", "Pause nach dem Laden", "min",
          "PROGram:TIME:RESTing:CHARge", 1, 1000, ALL_TYPES, REST_TASKS,
          "int"),
    Param("rest_discharge_min", "Pause nach dem Entladen", "min",
          "PROGram:TIME:RESTing:DISCharge", 1, 1000, ALL_TYPES, REST_TASKS,
          "int"),
    Param("activation_rounds", "Max. 0-V-Aktivierungen (je 2 min, 200 mA)",
          "", None, 0, 10, {"LD"}, REPAIR_TASKS, "int"),
    Param("nominal_mwh", "Nennenergie der Zelle (Aufdruck)", "mWh", None,
          100, 9999, {"LD"}, {"RpT"}, "int"),
    Param("good_pct", "Bewertung \"gut\" ab", "%", None, 1, 100, {"LD"},
          {"RpT"}, "int"),
    Param("weak_pct", "Bewertung \"schwach\" ab (darunter defekt)", "%",
          None, 1, 100, {"LD"}, {"RpT"}, "int"),
]
PARAM_BY_KEY = dict((p.key, p) for p in PARAMS)

BASE_VALUES = {
    "cycle_mode": "CDC", "cycle_count": 1, "capacity": 3500,
    "capacity_mwh": 5000, "precharge_a": 0.1, "precharge_v": 3.0,
    "precharge_min": 180, "charge_a": 1.0, "charge_end_v": 4.2,
    "storage_v": 3.7, "charge_end_a": 0.1, "target_v": 1.55,
    "delta_peak": DELTA_PEAK_ADVICE, "restart_v": 0.0, "charge_min": 600,
    "discharge_a": 0.5, "discharge_reduce_a": 0.1, "discharge_cut_v": 2.8,
    "discharge_min": 600, "rest_charge_min": 15, "rest_discharge_min": 15,
    "activation_rounds": 5, "nominal_mwh": 3300, "good_pct": 80,
    "weak_pct": 50,
}
TYPE_VALUES = {
    "Li": {},
    "Li430": {"charge_end_v": 4.3},
    "Li435": {"charge_end_v": 4.35},
    "LF": {"charge_end_v": 3.6, "storage_v": 3.3, "precharge_v": 2.0,
           "discharge_cut_v": 2.5},
    "Ni": {"capacity": 2500, "precharge_v": 0.9, "discharge_cut_v": 1.0},
    "LD": {"discharge_cut_v": 1.0},
}


def make_profile(name, cell_type, task, **values):
    """Profile dict with type defaults; values override single keys."""
    profile = dict(BASE_VALUES)
    profile.update(TYPE_VALUES.get(cell_type, {}))
    profile.update(values)
    profile.update({"name": name, "type": cell_type, "task": task})
    return profile


BUILTIN_PROFILES = [
    make_profile("Li-Ion 4,20 V laden 1,0 A", "Li", "C"),
    make_profile("Li-Ion 4,20 V laden 0,5 A", "Li", "C", charge_a=0.5,
                 charge_end_a=0.05),
    make_profile("Li-Ion 4,20 V Kapazit\u00e4tstest (L>E>L 1,0/0,5 A)",
                 "Li", "Cy"),
    make_profile("Li-Ion 4,20 V Lagerspannung 3,70 V", "Li", "St"),
    make_profile("Li-Ion 4,20 V entladen 0,5 A bis 2,80 V", "Li", "D"),
    make_profile("Li-Ion 4,30 V laden 1,0 A", "Li430", "C"),
    make_profile("Li-Ion 4,35 V laden 1,0 A", "Li435", "C"),
    make_profile("LiFePO4 laden 1,0 A", "LF", "C"),
    make_profile("LiFePO4 Kapazit\u00e4tstest (L>E>L 1,0/0,5 A)", "LF",
                 "Cy"),
    make_profile("LiFePO4 Lagerspannung 3,30 V", "LF", "St"),
    make_profile("NiMH laden 1,0 A", "Ni", "C"),
    make_profile("NiMH Kapazit\u00e4tstest (L>E>L 1,0/0,5 A)", "Ni", "Cy"),
    make_profile("NiMH Refresh", "Ni", "Re"),
    make_profile("Li-Ion 1,5 V laden", "LD", "C"),
    make_profile("Li-Ion 1,5 V AA Reparatur + Test (3300 mWh)", "LD",
                 "RpT", nominal_mwh=3300, discharge_a=0.5),
    make_profile("Li-Ion 1,5 V AAA Reparatur + Test (1110 mWh)", "LD",
                 "RpT", nominal_mwh=1110, discharge_a=0.3),
    make_profile("Li-Ion 1,5 V Reparatur (nur aktivieren + laden)", "LD",
                 "Rp"),
]


def applicable_params(cell_type, task):
    return [p for p in PARAMS if p.applies(cell_type, task)]


def validate_profile(profile):
    """List of error texts (empty if the profile may be started)."""
    errors = []
    cell_type = profile.get("type")
    task = profile.get("task")
    if cell_type not in TYPE_TASKS:
        return ["Unbekannter Zelltyp: %s" % cell_type]
    if task not in TYPE_TASKS[cell_type]:
        return ["Aufgabe %s ist f\u00fcr %s nicht m\u00f6glich"
                % (TASK_NAMES.get(task, task), TYPE_NAMES[cell_type])]
    for param in applicable_params(cell_type, task):
        value = profile.get(param.key)
        if param.kind == "choice":
            if value not in CYCLE_MODE_NAMES:
                errors.append("%s: ung\u00fcltig (%s)" % (param.label, value))
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            errors.append("%s: keine Zahl (%s)" % (param.label, value))
            continue
        if not param.lo - 1e-9 <= number <= param.hi + 1e-9:
            errors.append("%s: %s %s liegt nicht in %s ... %s"
                          % (param.label, value, param.unit, param.lo,
                             param.hi))
    limit = MAX_END_V.get(cell_type)
    if task == "RpT":
        try:
            if float(profile["weak_pct"]) >= float(profile["good_pct"]):
                errors.append("Bewertung: \"schwach ab\" muss kleiner als "
                              "\"gut ab\" sein")
        except (TypeError, ValueError, KeyError):
            pass
    if limit is not None:
        for key in ("charge_end_v", "storage_v"):
            param = PARAM_BY_KEY[key]
            if not param.applies(cell_type, task):
                continue
            try:
                value = float(profile.get(key))
            except (TypeError, ValueError):
                continue
            if value > limit + 1e-9:
                errors.append("%s %.3f V ist h\u00f6her als erlaubt f\u00fcr "
                              "%s (max. %.2f V)" % (param.label, value,
                                                    TYPE_NAMES[cell_type],
                                                    limit))
    return errors


def channel(slot):
    return "Ch%d" % slot


def _value_commands(target, profile):
    commands = ["PROGram:TYPE %s,%s" % (target, profile["type"]),
                "PROGram:TASK %s,%s" % (target, profile["task"])]
    for param in applicable_params(profile["type"], profile["task"]):
        if param.scpi is None:
            continue
        commands.append("%s %s,%s" % (param.scpi, target,
                                      param.scpi_value(profile[param.key])))
    return commands


def program_commands(slot, profile):
    """SCPI commands that set the temporary program of a slot."""
    if profile["task"] in REPAIR_TASKS:
        raise ValueError("Reparatur ist ein PC-Ablauf, kein "
                         "Ger\u00e4teprogramm")
    return _value_commands(channel(slot), profile)


def decode_name(text):
    """Program name from the charger with its symbol codes as Unicode."""
    return "".join(NAME_SYMBOLS[ord(c) - NAME_CODE_BASE]
                   if 0 <= ord(c) - NAME_CODE_BASE < len(NAME_SYMBOLS)
                   else c for c in text.strip().strip('"'))


def encode_name(text):
    """Unicode program name -> characters sent to the charger."""
    return "".join(chr(NAME_CODE_BASE + NAME_SYMBOLS.index(c))
                   if c in NAME_SYMBOLS else c for c in text)


def name_errors(label, text, length):
    errors = []
    if not text.strip():
        errors.append("%s fehlt" % label)
    if len(text) > length:
        errors.append("%s: h\u00f6chstens %d Zeichen" % (label, length))
    bad = sorted(set(c for c in text if c not in NAME_SYMBOLS
                     and not " " <= c <= "~" or c == '"'))
    if bad:
        errors.append("%s: Zeichen nicht erlaubt: %s" % (label, " ".join(bad)))
    return errors


NAME_TASK = {"C": "CH", "D": "DI", "Cy": "CY", "St": "ST", "Re": "RE",
             "Br": "BR"}
NAME_TYPE = {"Li": "LI", "Li430": "L3", "Li435": "L5", "LF": "LF",
             "Ni": "NI", "LD": "LD"}


def suggest_names(profile):
    """(short, long) name like the factory programs (read 11.12.2026:
    CHLI + up arrow + 1.00A as short name, + bracket + 4.20V as long)."""
    cell_type, task = profile["type"], profile["task"]
    up, down, start, end = (NAME_SYMBOLS[0], NAME_SYMBOLS[1],
                            NAME_SYMBOLS[7], NAME_SYMBOLS[8])

    def value(key, unit):
        if PARAM_BY_KEY[key].applies(cell_type, task):
            return "%.2f%s" % (float(profile[key]), unit)
        return ""

    short = NAME_TASK.get(task, task) + NAME_TYPE.get(cell_type, cell_type)
    if task == "D":
        short += down + value("discharge_a", "A")
        tail = end + value("discharge_cut_v", "V")
    else:
        charge = value("charge_a", "A")
        if not charge and cell_type == "LD":
            charge = "1.50V"
        short += up + charge if charge else ""
        volt = (value("storage_v", "V") or value("charge_end_v", "V")
                or value("target_v", "V"))
        tail = start + volt if volt else ""
        if task == "Cy":
            tail = down + value("discharge_a", "A")
    short = short[:SHORT_NAME_LEN]
    return short, (short + tail)[:LONG_NAME_LEN]


def validate_program(profile):
    """Errors of a program that shall be stored in the charger."""
    if profile.get("task") in REPAIR_TASKS:
        return ["Reparatur ist ein PC-Ablauf und kann nicht im "
                "Ladeger\u00e4t gespeichert werden"]
    errors = validate_profile(profile)
    errors += name_errors("Langname", profile.get("long_name", ""),
                          LONG_NAME_LEN)
    errors += name_errors("Kurzname", profile.get("short_name", ""),
                          SHORT_NAME_LEN)
    try:
        if int(profile.get("number")) not in PROGRAMS:
            raise ValueError
    except (TypeError, ValueError):
        errors.append("Programmnummer muss 0 ... 31 sein")
    return errors


def name_block(text):
    """Program name as SCPI block (#<digits><length><data>): the charger
    rejects symbol codes >= 0x80 in quoted strings with -101 (tested
    11.12.2026, FW 3.0.80)."""
    data = encode_name(text)
    length = "%d" % len(data)
    return "#%d%s%s" % (len(length), length, data)


def stored_program_commands(profile):
    """Commands between PREProcess and SAVE (TestController configurator):
    load program n as template, select it as target, set all values."""
    number = int(profile["number"])
    target = CONFIG_CHANNEL
    return (["PROGram:SETUp %s,%d" % (target, number),
             "PROGram:SERIalno %s,%d" % (target, number)]
            + _value_commands(target, profile)
            + ["PROGram:LONGName %s,%s" % (target,
                                           name_block(profile["long_name"])),
               "PROGram:SHORtName %s,%s" % (target,
                                            name_block(profile[
                                                "short_name"]))])


def program_diffs(want, got):
    """Differences between two programs (type, task, values, names)."""
    diffs = []
    for key, names in (("type", TYPE_NAMES), ("task", TASK_NAMES)):
        if want[key] != got[key]:
            diffs.append("%s statt %s" % (names.get(got[key], got[key]),
                                          names.get(want[key], want[key])))
    if diffs:
        return diffs
    for param in applicable_params(want["type"], want["task"]):
        if param.scpi is None:
            continue
        a, b = want[param.key], got.get(param.key)
        if param.kind == "choice":
            same = a == b
        else:
            try:
                same = abs(float(a) - float(b)) < 0.0015
            except (TypeError, ValueError):
                same = False
        if not same:
            diffs.append("%s %s statt %s %s" % (
                param.label, format_number(b), format_number(a), param.unit))
    for key, label in (("long_name", "Langname"), ("short_name", "Kurzname")):
        if key in want and want[key] != got.get(key):
            diffs.append("%s \"%s\" statt \"%s\"" % (label, got.get(key),
                                                     want[key]))
    return diffs


def super_params(cell_type, task):
    """Values of a running slot program that may be changed live."""
    if cell_type == "LD":
        return []
    return [p for p in applicable_params(cell_type, task)
            if p.key in SUPER_KEYS]


def super_commands(slot, cell_type, task, values):
    """SUPEr:PROGram:... commands for changed values of a slot program."""
    allowed = dict((p.key, p) for p in super_params(cell_type, task))
    commands = []
    for key, value in values.items():
        if key not in allowed:
            raise ValueError("%s ist im laufenden Programm nicht "
                             "\u00e4nderbar" % PARAM_BY_KEY[key].label)
        param = allowed[key]
        commands.append("SUPEr:%s %s,%s" % (param.scpi, channel(slot),
                                            param.scpi_value(value)))
    return commands


def phase_profile(profile, task):
    """Copy of a repair profile for one charger task (C or D)."""
    result = dict(profile)
    result["task"] = task
    return result


def profile_summary(profile):
    """Short text with the main values of a profile."""
    cell_type = profile.get("type")
    task = profile.get("task")
    parts = ["%s, %s" % (TYPE_NAMES.get(cell_type, cell_type),
                         TASK_NAMES.get(task, task))]
    for key, short in (("charge_a", "Laden %s A"),
                       ("charge_end_v", "bis %s V"),
                       ("storage_v", "Lager %s V"),
                       ("discharge_a", "Entladen %s A"),
                       ("discharge_cut_v", "bis %s V"),
                       ("cycle_count", "%s Zyklus/Zyklen"),
                       ("nominal_mwh", "Nenn %s mWh")):
        param = PARAM_BY_KEY[key]
        if param.applies(cell_type, task):
            parts.append(short % format_number(profile[key]))
    return ", ".join(parts)


def format_number(value, digits=None):
    """Number with decimal comma (German Excel / reports)."""
    if value is None or value == "":
        return ""
    if isinstance(value, str):
        return value
    if digits is None:
        if float(value) == int(value):
            return "%d" % int(value)
        text = ("%.3f" % value).rstrip("0").rstrip(".")
        return text.replace(".", ",")
    return ("%.*f" % (digits, value)).replace(".", ",")


class S8000Error(Exception):
    """Error answer, timeout or unexpected answer of the charger."""

    def __init__(self, message, code=None):
        Exception.__init__(self, message)
        self.code = code


class S8000(object):
    """SCPI connection to one Gyrfalcon S8000."""

    def __init__(self, port, timeout=0.6, serial_factory=None):
        factory = serial_factory
        if factory is None:
            if serial is None:
                raise S8000Error("pyserial fehlt (pip install pyserial)")
            factory = serial.Serial
        self.port = port
        self.timeout = timeout
        self.ser = factory(port, BAUDRATE, timeout=timeout)
        self.lock = threading.Lock()

    def close(self):
        try:
            self.ser.close()
        except Exception:
            pass

    def _readline(self, timeout):
        self.ser.timeout = timeout
        try:
            return self.ser.readline()
        finally:
            self.ser.timeout = self.timeout

    def _exchange(self, command, timeout):
        try:
            data = command.encode("latin-1") + EOL
        except UnicodeEncodeError:
            raise S8000Error("%s: Zeichen nicht \u00fcbertragbar" % command,
                             0)
        with self.lock:
            self.ser.reset_input_buffer()
            self.ser.write(data)
            raw = self._readline(timeout)
        text = raw.decode("latin-1").strip()
        if ERROR_RE.fullmatch(text):
            code = int(text)
            raise S8000Error("%s -> %d %s" % (command, code,
                                              ERROR_TEXT.get(code, "")),
                             code)
        return raw, text

    def query(self, command, allow_empty=False):
        raw, text = self._exchange(command, self.timeout)
        if not raw and not allow_empty:
            raise S8000Error("%s -> keine Antwort" % command)
        return text

    def send(self, command, wait=0.15):
        """Set/action command; an error answer raises S8000Error."""
        self._exchange(command, wait)

    def identify(self):
        try:
            return self.query("*IDN?")
        except S8000Error:
            # 11.12.2026: first command after opening COM20 answered -101
            return self.query("*IDN?")

    def uptime(self):
        return self.query("*UPT?")

    def measure_all(self):
        """[(voltage V, current A, capacity Ah, energy Wh)] for slot 1..4."""
        text = self.query("MEASure:ALL? 1,2,3,4")
        return parse_measure_all(text)

    def status(self, slot):
        return self.query("STATus? %s" % channel(slot))

    def led(self, slot):
        return self.query("STATus:LED? %s" % channel(slot))

    def internal_resistance(self, slot):
        try:
            return int(self.query("MEASure:IR? %s" % channel(slot)))
        except ValueError:
            return 0

    def stage_time(self, slot):
        return self.query("CHECk:TIME:STAGe? %s" % channel(slot))

    def total_time(self, slot):
        return self.query("CHECk:TIME:TOTAl? %s" % channel(slot))

    def cycle_count(self, slot):
        try:
            return int(self.query("CHECk:CYCLe:COUNt? %s" % channel(slot)))
        except ValueError:
            return 0

    def process_state(self, slot):
        return self.query("STATus:CONTrol:PROCess:COMPleted? %s"
                          % channel(slot))

    def is_transferred(self, slot):
        text = self.query("CONTrol:TRANsferChannelControlToPC? %s"
                          % channel(slot))
        return text == "Transferred"

    def take_control(self, slot):
        self.send("CONTrol:TRANsferChannelControlToPC %s,Yes"
                  % channel(slot), wait=0.3)
        if not self.is_transferred(slot):
            raise S8000Error("Schacht %d: Steuerung wurde nicht an den PC "
                             "\u00fcbergeben" % slot)

    def release(self, slot):
        self.send("CONTrol:RELEase %s" % channel(slot), wait=0.3)

    def stop(self, slot):
        self.send("SUPEr:CONTrol:STOP %s" % channel(slot), wait=0.3)

    def activation_enabled(self):
        return self.query("CONFig:ACTIvatebattery:ENABle?") == "1"

    def enable_activation(self):
        """GSV ACTIVATE BATT ENABLE = YES (stored in the charger Flash)."""
        self.send("CONFig:ACTIvatebattery:ENABle YES", wait=0.4)

    def activate(self, slot):
        """0 V activation: 200 mA for 2 min, ends by itself."""
        self.send("SUPEr:CONTrol:ACTIvatebattery:STARt %s" % channel(slot),
                  wait=0.4)

    def exit_activation(self, slot):
        self.send("SUPEr:CONTrol:ACTIvatebattery:EXIT %s" % channel(slot),
                  wait=0.4)

    def start_process(self, slot, profile):
        """Take control of the slot, set the program and start it."""
        errors = validate_profile(profile)
        if errors:
            raise S8000Error("; ".join(errors))
        self.take_control(slot)
        try:
            for command in program_commands(slot, profile):
                self.send(command)
            self.send("CONTrol:PROCess:STARt %s" % channel(slot), wait=0.3)
        except Exception:
            try:
                self.release(slot)
            except Exception:
                pass
            raise

    def _index(self, command, order):
        try:
            return order[int(self.query(command)) - 1]
        except (ValueError, IndexError):
            raise S8000Error("%s: unerwartete Antwort" % command)

    def read_profile(self, slot):
        """Program of the slot as profile dict (read back from the charger)."""
        ch = channel(slot)
        cell_type = self._index("PROGram:TYPE? %s" % ch, TYPE_ORDER)
        task = self._index("PROGram:TASK? %s" % ch, TASK_ORDER)
        return self._read_values(ch, cell_type, task)

    def _read_values(self, target, cell_type, task):
        """Values of a slot ("Ch1") or stored program ("5")."""
        profile = make_profile("Vom Ladeger\u00e4t gelesen", cell_type, task)
        for param in applicable_params(cell_type, task):
            command = "%s? %s" % (param.scpi, target)
            if param.scpi is None:
                continue
            if param.kind == "choice":
                profile[param.key] = self._index(command, CYCLE_ORDER)
                continue
            try:
                value = int(self.query(command))
            except ValueError:
                continue
            profile[param.key] = value / 1000.0 \
                if param.unit in ("A", "V") else value
        return profile

    # stored programs 0..31 ---------------------------------------------
    def program_names(self, number):
        """(short name, long name) of a stored program."""
        return tuple(decode_name(self.query("PROGram:%s? %d" % (kind, number),
                                            allow_empty=True))
                     for kind in ("SHORtName", "LONGName"))

    def read_program(self, number):
        """Stored program 0..31 as profile dict with number and names."""
        target = "%d" % number
        cell_type = self._index("PROGram:TYPE? %s" % target, TYPE_ORDER)
        task = self._index("PROGram:TASK? %s" % target, TASK_ORDER)
        profile = self._read_values(target, cell_type, task)
        short, long_ = self.program_names(number)
        profile.update({"number": number, "short_name": short,
                        "long_name": long_,
                        "name": long_ or "Programm %d" % number})
        return profile

    def save_program(self, profile):
        """Store a program in the charger Flash (needs all slots idle).
        Returns (differences, program read back from the charger)."""
        errors = validate_program(profile)
        if errors:
            raise S8000Error("; ".join(errors), 0)
        # 12.12.2026: slot 4 "Default Setup" (setup menu open on the
        # display, slot empty) -> PREProcess -200; only a restart helped
        statuses = [(s, self.status(s)) for s in SLOTS]
        busy = ["Schacht %d: %s" % (slot, status)
                for slot, status in statuses if status != "Empty"]
        if busy:
            menu = any(status == SETUP_STATUS for _, status in statuses)
            raise S8000Error(
                "Zum Speichern m\u00fcssen alle Sch\u00e4chte frei sein (%s). "
                "%s" % ("; ".join(busy), SETUP_HINT if menu
                        else "Bitte die Zellen entnehmen und erneut "
                        "speichern."), 0)
        target = CONFIG_CHANNEL
        try:
            self.send("CONTrol:PROGram:PREProcess %s" % target, wait=0.3)
        except S8000Error as exc:
            if exc.code != -200:
                raise
            raise S8000Error(
                "Das Ladeger\u00e4t lehnt das Speichern ab (-200): alle "
                "Zellen entnehmen und keinen Ablauf laufen lassen", 0)
        try:
            state = ""
            deadline = time.monotonic() + PREPROCESS_WAIT_S
            while True:
                state = self.query("CONTrol:PROGram:PREProcess? %s" % target)
                if state == "Ready" or time.monotonic() >= deadline:
                    break
                time.sleep(0.3)
            if state != "Ready":
                raise S8000Error(
                    "Ladeger\u00e4t nicht bereit zum Speichern (%s): alle "
                    "Zellen entnehmen und keinen Ablauf laufen lassen"
                    % state, 0)
            for command in stored_program_commands(profile):
                self.send(command)
            self.send("CONTrol:PROGram:SAVE %s" % target, wait=0.6)
        finally:
            try:
                self.send("CONTrol:PROGram:COMPleted %s" % target, wait=0.3)
            except S8000Error:
                pass
        stored = self.read_program(int(profile["number"]))
        return program_diffs(profile, stored), stored

    # GSV settings ------------------------------------------------------
    def _switch(self, scpi):
        text = self.query("%s?" % scpi)
        try:
            return int(text) != 0
        except ValueError:
            return text.upper() in ("ON", "YES")

    def read_settings(self):
        """GSV switches, default program per slot and uptime."""
        values = dict((s.key, self._switch(s.scpi)) for s in GSV_SWITCHES)
        for slot in SLOTS:
            text = self.query("CONFig:DEFAultprogram? %s" % channel(slot))
            try:
                values["default_%d" % slot] = int(text)
            except ValueError:
                values["default_%d" % slot] = None
        values["uptime"] = self.uptime()
        return values

    def write_setting(self, key, value):
        """Write one GSV value (stored in the charger Flash)."""
        if key.startswith("default_"):
            slot = int(key[len("default_"):])
            self.send("CONFig:DEFAultprogram %s,%d" % (channel(slot),
                                                       int(value)), wait=0.3)
            return
        switch = GSV_BY_KEY[key]
        self.send("%s %s" % (switch.scpi, switch.words[1 if value else 0]),
                  wait=0.4)

    # super control (program of a slot, also while it runs) -----------
    def slot_program(self, slot):
        """Number 0..31 of the slot program or TEMP_PROGRAM."""
        try:
            return int(self.query("PROGram:SERIalno? %s" % channel(slot)))
        except ValueError:
            return TEMP_PROGRAM

    def program_info(self, slot, cache):
        """(number, cell type, label) of the slot program; cache keeps
        type and name of stored programs (clear it after changes)."""
        number = self.slot_program(slot)
        if number not in PROGRAMS:
            return (number, self._index("PROGram:TYPE? %s" % channel(slot),
                                        TYPE_ORDER),
                    "tempor\u00e4r")
        if number not in cache:
            short, long_ = self.program_names(number)
            cache[number] = (self._index("PROGram:TYPE? %d" % number,
                                         TYPE_ORDER),
                             ("%02d %s" % (number, long_ or short)).strip())
        return (number,) + cache[number]

    def select_program(self, slot, number):
        self.send("SUPEr:PROGram:SETUp %s,%d" % (channel(slot), number),
                  wait=0.4)

    def run_program(self, slot):
        self.send("SUPEr:CONTrol:RUN %s" % channel(slot), wait=0.4)

    def change_running(self, slot, cell_type, task, values):
        for command in super_commands(slot, cell_type, task, values):
            self.send(command, wait=0.3)

    def verify_program(self, slot, profile):
        """Differences between the running program and the profile."""
        ch = channel(slot)
        cell_type = self._index("PROGram:TYPE? %s" % ch, TYPE_ORDER)
        task = self._index("PROGram:TASK? %s" % ch, TASK_ORDER)
        diffs = []
        for got, want, names in ((cell_type, profile["type"], TYPE_NAMES),
                                 (task, profile["task"], TASK_NAMES)):
            if got != want:
                diffs.append("%s statt %s" % (names.get(got),
                                              names.get(want)))
        if diffs:
            return diffs
        actual = self._read_values(ch, cell_type, task)
        for key in VERIFY_KEYS:
            param = PARAM_BY_KEY[key]
            if not param.applies(profile["type"], profile["task"]):
                continue
            want, got = profile[key], actual[key]
            if param.kind == "choice":
                same = want == got
            else:
                same = abs(float(want) - float(got)) < 0.0015
            if not same:
                diffs.append("%s %s statt %s %s" % (
                    param.label, format_number(got), format_number(want),
                    param.unit))
        return diffs


def parse_measure_all(text):
    values = [float(item) for item in text.split(",") if item.strip()]
    if len(values) != 16:
        raise S8000Error("MEASure:ALL? lieferte %d statt 16 Werte: %s"
                         % (len(values), text))
    return [tuple(values[i * 4:i * 4 + 4]) for i in range(4)]


def safe_name(text):
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "Zelle"


def duration_text(seconds):
    seconds = int(round(seconds))
    hours, rest = divmod(seconds, 3600)
    return "%d:%02d:%02d" % (hours, rest // 60, rest % 60)


class Sample(object):
    """One measurement of a slot."""

    __slots__ = ("time", "voltage", "current", "capacity", "energy", "ir",
                 "status", "led", "stage_time", "cycle", "process",
                 "program", "program_type")

    def __init__(self, time_, voltage, current, capacity, energy, ir=0,
                 status="", led="", stage_time="", cycle=0, process="",
                 program="", program_type=""):
        self.time = time_
        self.voltage = voltage
        self.current = current
        self.capacity = capacity
        self.energy = energy
        self.ir = ir
        self.status = status
        self.led = led
        self.stage_time = stage_time
        self.cycle = cycle
        self.process = process
        # slot program for the card display (not written to the CSV)
        self.program = program
        self.program_type = program_type


class Stage(object):
    """Charge or discharge stage, detected from the capacity counter."""

    def __init__(self, sign, start):
        self.sign = sign
        self.start = start
        self.end = start
        self.mah = 0.0
        self.mwh = 0.0
        self.end_voltage = None

    @property
    def kind(self):
        return "Laden" if self.sign > 0 else "Entladen"


SUMMARY_NAME = "zusammenfassung.csv"
SUMMARY_HEADER = [
    "Start", "Ende", "Dauer", "Schacht", "Zell-ID", "Profil", "Zelltyp",
    "Aufgabe", "Ergebnis", "Endstatus", "Spannung_Ende_V",
    "Ladekapazitaet_mAh", "Entladekapazitaet_mAh", "Ladeenergie_mWh",
    "Entladeenergie_mWh", "Ri_mOhm", "Aktivierungen", "Bewertung",
    "Energie_Prozent", "CSV", "HTML",
]
CSV_HEADER = [
    "Zeit", "Dauer_s", "Spannung_V", "Strom_A", "Kapazitaet_mAh",
    "Energie_mWh", "Ri_mOhm", "Status", "LED", "Stufenzeit", "Zyklus",
    "Prozess", "Phase",
]
CSV_MIN_COLUMNS = 12


class CellRun(object):
    """Log of one run of one slot (CSV, HTML report, summary line).

    resume=True continues an existing CSV (restart of the program while
    the slot kept running under PC control).
    """

    def __init__(self, slot, cell_id, profile, log_dir, interval=10.0,
                 start=None, device="", resume=False):
        self.start = start or datetime.datetime.now()
        stamp = self.start.strftime("%Y%m%d_%H%M%S")
        self.slot = slot
        self.cell_id = cell_id.strip() or "Zelle_%s_S%d" % (stamp, slot)
        self.profile = dict(profile)
        self.log_dir = log_dir
        self.interval = interval
        self.device = device
        base = "%s_S%d_%s" % (stamp, slot, safe_name(self.cell_id))
        self.csv_path = os.path.join(log_dir, base + ".csv")
        self.html_path = os.path.join(log_dir, base + ".html")
        self.samples = []
        self.stages = []
        self.ir = 0
        self.last_status = ""
        self.last_logged = None
        self.end = None
        self.result = ""
        self.end_status = ""
        self.verified = False
        self.events = []
        self.phase = ""
        self.activations = 0
        self.rating = ""
        self.rating_pct = None
        self.flow = None
        # "pc" = started by this program, "device" = started at the
        # charger and only recorded (automatic logging)
        self.origin = "pc"
        os.makedirs(log_dir, exist_ok=True)
        if resume and os.path.exists(self.csv_path):
            self._load_csv()
            return
        with open(self.csv_path, "w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f, delimiter=";").writerow(CSV_HEADER)

    def note(self, when, text):
        """Step of the run for the report (e.g. activation, rating)."""
        self.events.append((when, text))

    def to_state(self):
        """JSON-able data to continue the log after a program restart."""
        return {"slot": self.slot, "cell_id": self.cell_id,
                "profile": self.profile, "log_dir": self.log_dir,
                "interval": self.interval, "device": self.device,
                "start": self.start.strftime("%Y-%m-%d %H:%M:%S"),
                "events": [(t.strftime("%Y-%m-%d %H:%M:%S"), text)
                           for t, text in self.events],
                "origin": self.origin,
                "flow": self.flow.state() if self.flow else None}

    @classmethod
    def from_state(cls, state):
        start = datetime.datetime.strptime(state["start"],
                                           "%Y-%m-%d %H:%M:%S")
        run = cls(state["slot"], state["cell_id"], state["profile"],
                  state["log_dir"], state.get("interval", 10.0), start,
                  state.get("device", ""), resume=True)
        for when, text in state.get("events") or []:
            run.note(datetime.datetime.strptime(when, "%Y-%m-%d %H:%M:%S"),
                     text)
        run.origin = state.get("origin", "pc")
        return run

    def _load_csv(self):
        def number(text):
            return float(text.replace(",", ".")) if text else 0.0

        with open(self.csv_path, newline="", encoding="utf-8-sig") as f:
            rows = list(csv.reader(f, delimiter=";"))[1:]
        for row in rows:
            if len(row) < CSV_MIN_COLUMNS:
                continue
            sample = Sample(
                datetime.datetime.strptime(row[0], "%Y-%m-%d %H:%M:%S"),
                number(row[2]), number(row[3]), number(row[4]) / 1000.0,
                number(row[5]) / 1000.0, int(number(row[6])), row[7],
                row[8], row[9], int(number(row[10])), row[11])
            self._track(sample)
            if sample.ir > 0:
                self.ir = sample.ir
            self.samples.append(sample)
            self.last_status = sample.status
            self.last_logged = sample.time
        self.verified = True

    @property
    def active(self):
        return self.end is None

    def elapsed(self, now=None):
        end = self.end or now or datetime.datetime.now()
        return (end - self.start).total_seconds()

    def _track(self, sample):
        mah = sample.capacity * 1000.0
        if abs(mah) < 0.5:
            # some chargers/types only count energy
            mah = sample.energy * 1000.0
        if abs(mah) < 0.5:
            return
        sign = 1 if mah > 0 else -1
        stage = self.stages[-1] if self.stages else None
        if (stage is None or stage.sign != sign
                or abs(mah) < stage.mah * 0.5 - 1.0):
            stage = Stage(sign, sample.time)
            self.stages.append(stage)
        stage.end = sample.time
        stage.mah = max(stage.mah, abs(mah))
        stage.mwh = max(stage.mwh, abs(sample.energy) * 1000.0)
        stage.end_voltage = sample.voltage

    def add(self, sample, force=False):
        """Track a poll sample; write it to the CSV every interval."""
        self._track(sample)
        if sample.ir > 0:
            self.ir = sample.ir
        changed = sample.status != self.last_status
        self.last_status = sample.status
        due = (self.last_logged is None or changed or force
               or (sample.time - self.last_logged).total_seconds()
               >= self.interval - 0.01)
        if not due:
            return False
        self.last_logged = sample.time
        self.samples.append(sample)
        row = [sample.time.strftime("%Y-%m-%d %H:%M:%S"),
               "%d" % round((sample.time - self.start).total_seconds()),
               format_number(sample.voltage, 3),
               format_number(sample.current, 3),
               format_number(sample.capacity * 1000.0, 1),
               format_number(sample.energy * 1000.0, 1),
               "%d" % sample.ir, sample.status, sample.led,
               sample.stage_time, "%d" % sample.cycle, sample.process,
               self.phase]
        with open(self.csv_path, "a", newline="", encoding="utf-8-sig") as f:
            csv.writer(f, delimiter=";").writerow(row)
        return True

    def last_stage(self, sign):
        for stage in reversed(self.stages):
            if stage.sign == sign:
                return stage
        return None

    def finish(self, result, end_status="", end=None):
        """Close the run: HTML report and summary line."""
        if not self.active:
            return
        self.end = end or datetime.datetime.now()
        self.result = result
        self.end_status = end_status or self.last_status
        with open(self.html_path, "w", encoding="utf-8") as f:
            f.write(self.report_html())
        self._append_summary()

    def summary_row(self):
        charge = self.last_stage(1)
        discharge = self.last_stage(-1)
        last = self.samples[-1] if self.samples else None
        return [
            self.start.strftime("%Y-%m-%d %H:%M:%S"),
            self.end.strftime("%Y-%m-%d %H:%M:%S") if self.end else "",
            duration_text(self.elapsed()), "%d" % self.slot, self.cell_id,
            self.profile.get("name", ""),
            TYPE_NAMES.get(self.profile.get("type"), ""),
            TASK_NAMES.get(self.profile.get("task"), ""), self.result,
            self.end_status,
            format_number(last.voltage, 3) if last else "",
            format_number(charge.mah, 0) if charge else "",
            format_number(discharge.mah, 0) if discharge else "",
            format_number(charge.mwh, 0) if charge else "",
            format_number(discharge.mwh, 0) if discharge else "",
            "%d" % self.ir if self.ir else "",
            "%d" % self.activations if self.activations else "",
            self.rating,
            format_number(self.rating_pct, 0)
            if self.rating_pct is not None else "",
            os.path.basename(self.csv_path),
            os.path.basename(self.html_path),
        ]

    def _append_summary(self):
        path = os.path.join(self.log_dir, SUMMARY_NAME)
        new = not os.path.exists(path)
        with open(path, "a", newline="", encoding="utf-8-sig") as f:
            writer = csv.writer(f, delimiter=";")
            if new:
                writer.writerow(SUMMARY_HEADER)
            writer.writerow(self.summary_row())

    def report_html(self):
        esc = html.escape
        row = dict(zip(SUMMARY_HEADER, self.summary_row()))

        def unit(key, text):
            return "%s %s" % (row[key], text) if row[key] else "-"

        info = [
            ("Zell-ID", self.cell_id), ("Schacht", "%d" % self.slot),
            ("Ger\u00e4t", self.device), ("Profil", row["Profil"]),
            ("Gestartet", "am Ladeger\u00e4t (automatisch mitgeschrieben)"
             if self.origin == "device" else "vom PC"),
            ("Start", row["Start"]), ("Ende", row["Ende"]),
            ("Dauer", row["Dauer"]), ("Ergebnis", self.result),
            ("Endstatus Ladeger\u00e4t", self.end_status),
            ("Spannung am Ende", unit("Spannung_Ende_V", "V")),
            ("Ladekapazit\u00e4t", unit("Ladekapazitaet_mAh", "mAh")),
            ("Entladekapazit\u00e4t", unit("Entladekapazitaet_mAh", "mAh")),
            ("Ladeenergie", unit("Ladeenergie_mWh", "mWh")),
            ("Entladeenergie", unit("Entladeenergie_mWh", "mWh")),
            ("Innenwiderstand", (row["Ri_mOhm"] + " m\u03a9")
             if row["Ri_mOhm"] else "nicht gemessen"),
        ]
        if self.activations:
            info.append(("0-V-Aktivierungen", row["Aktivierungen"]))
        if self.rating:
            info.append(("Bewertung", "%s (%s %% der Nennenergie)"
                         % (self.rating, row["Energie_Prozent"])))
        params = [("Zelltyp", TYPE_NAMES.get(self.profile["type"], "")),
                  ("Aufgabe", TASK_NAMES.get(self.profile["task"], ""))]
        for param in applicable_params(self.profile["type"],
                                       self.profile["task"]):
            value = self.profile[param.key]
            if param.kind == "choice":
                text = CYCLE_MODE_NAMES.get(value, value)
            else:
                text = "%s %s" % (format_number(value), param.unit)
            params.append((param.label, text.strip()))
        stages = []
        for index, stage in enumerate(self.stages, 1):
            stages.append((
                "%d" % index, stage.kind,
                duration_text((stage.start - self.start).total_seconds()),
                duration_text((stage.end - stage.start).total_seconds()),
                format_number(stage.mah, 0), format_number(stage.mwh, 0),
                format_number(stage.end_voltage, 3)))

        def table(rows):
            return "\n".join("<tr><th>%s</th><td>%s</td></tr>"
                             % (esc(k), esc(v)) for k, v in rows)

        stage_rows = "\n".join(
            "<tr>%s</tr>" % "".join("<td>%s</td>" % esc(c) for c in s)
            for s in stages) or ("<tr><td colspan='7'>keine Lade-/"
                                 "Entladestufe erkannt</td></tr>")
        css = ("body{font-family:Segoe UI,Arial,sans-serif;margin:24px;"
               "color:#222}h1{font-size:20px}h2{font-size:16px;margin-top:"
               "24px}table{border-collapse:collapse;margin:6px 0}"
               "th,td{border:1px solid #bbb;padding:3px 8px;text-align:"
               "left;font-size:13px}th{background:#eef2f7}.ok{color:#1b7f2a}"
               ".err{color:#c0392b}@media print{body{margin:8mm}}")
        result_cls = "ok" if self.result.startswith("OK") else "err"
        steps = ""
        if self.events:
            steps = "<h2>Ablauf</h2><table>%s</table>" % table(
                [(duration_text((when - self.start).total_seconds()), text)
                 for when, text in self.events])
        return (
            "<!DOCTYPE html><html lang='de'><head><meta charset='utf-8'>"
            "<title>Zellprotokoll %s</title><style>%s</style></head><body>"
            "<h1>Zellprotokoll %s - Gyrfalcon S8000 Schacht %d</h1>"
            "<p class='%s'><b>Ergebnis: %s</b></p>"
            "<h2>\u00dcbersicht</h2><table>%s</table>%s"
            "<h2>Verlauf</h2>%s"
            "<h2>Stufen</h2><table><tr><th>Nr.</th><th>Stufe</th>"
            "<th>Start nach</th><th>Dauer</th><th>Kapazit\u00e4t mAh</th>"
            "<th>Energie mWh</th><th>Spannung Ende V</th></tr>%s</table>"
            "<h2>Parameter</h2><table>%s</table>"
            "<p style='font-size:11px;color:#777'>Messwerte: %s<br>"
            "Erstellt mit Gyrfalcon S8000 Zellprotokoll %s</p>"
            "</body></html>"
            % (esc(self.cell_id), css, esc(self.cell_id), self.slot,
               result_cls, esc(self.result), table(info), steps,
               svg_chart(self.samples, self.start), stage_rows,
               table(params), esc(os.path.basename(self.csv_path)),
               SCRIPT_VERSION))


ACTIVATION_STATUS = "0V Activation"
WAKE_VOLTAGE = 0.5
MIN_INNER_V = 2.0
MAX_INNER_V = 4.4
MAX_ACTIVATION_A = 0.35
NO_CELL_A = 0.05
NO_CURRENT_S = 30
SHORT_CHARGE_S = 300
PROCESS_GRACE_S = 8
CUTOFF_S = 15
MAX_RESTARTS = 3
ERROR_SAMPLES = 3


def rate_energy(mwh, profile):
    """(rating text, percent of nominal energy) for a discharge test."""
    pct = 100.0 * mwh / float(profile["nominal_mwh"])
    if pct >= float(profile["good_pct"]):
        return "gut", pct
    if pct >= float(profile["weak_pct"]):
        return "schwach", pct
    return "defekt", pct


class RepairFlow(object):
    """Repair of 1.5 V Li-ion cells (task Rp/RpT), driven by poll samples.

    Measured on the S8000 (firmware 3.0.65): a cell whose protection has
    switched off reads 0 V ("Empty"). SUPEr:CONTrol:ACTIvatebattery:STARt
    feeds 200 mA for 2 min ("0V Activation", inner cell voltage visible);
    after enough rounds the cell switches its output on again and charges
    normally with the LD program. Phases:

        check -> activate -> wake -> charge [-> rest1 -> discharge -> rest2
        -> check -> activate... -> recharge]

    step() returns the final result text when the run is finished.
    """

    PHASE_TEXT = {
        "check": "pr\u00fcfe Zelle", "activate": "0-V-Aktivierung",
        "wake": "warte auf Zellausgang", "charge": "laden",
        "rest1": "Pause vor Entladetest", "discharge": "Entladetest",
        "rest2": "Pause vor Nachladen", "recharge": "nachladen",
    }

    def __init__(self, run, state=None):
        self.run = run
        self.slot = run.slot
        self.profile = run.profile
        state = state or {}
        self.phase = state.get("phase", "check")
        if self.phase in ("activate", "wake"):
            # measurements of an interrupted round are lost: start again
            self.phase = "check"
        self.final = state.get("final", False)
        self.rounds = state.get("rounds", 0)
        self.restarts = state.get("restarts", 0)
        self.rating = state.get("rating")
        self.phase_start = None
        self.first_v = None
        self.last_v = None
        self.max_a = 0.0
        self.seen_active = False
        self.cutoff_since = None
        self.error_samples = 0
        self.verified = False
        run.flow = self
        run.phase = self.phase

    def state(self):
        return {"phase": self.phase, "final": self.final,
                "rounds": self.rounds, "restarts": self.restarts,
                "rating": self.rating}

    def text(self):
        text = self.PHASE_TEXT.get(self.phase, self.phase)
        if self.phase == "activate":
            text += " %d/%d" % (self.rounds,
                                int(self.profile["activation_rounds"]))
        return text

    def _set(self, phase, now):
        self.phase = phase
        self.run.phase = phase
        self.phase_start = now
        self.cutoff_since = None
        self.error_samples = 0

    def _begin_activation(self, dev, now):
        self.rounds += 1
        self.run.activations += 1
        self.first_v = self.last_v = None
        self.max_a = 0.0
        self.seen_active = False
        dev.release(self.slot)
        dev.activate(self.slot)
        self._set("activate", now)

    def _start(self, dev, task, now):
        dev.start_process(self.slot, phase_profile(self.profile, task))
        self.verified = False
        phase = "discharge" if task == "D" else (
            "recharge" if self.final else "charge")
        self._set(phase, now)
        self.run.note(now, "%s gestartet" % self.PHASE_TEXT[phase].title())

    def abort(self, dev):
        """Stop whatever runs (user stop, program exit)."""
        if self.phase == "activate":
            dev.exit_activation(self.slot)
        elif self.phase in ("charge", "discharge", "recharge"):
            dev.stop(self.slot)
            dev.release(self.slot)

    def step(self, dev, sample):
        now = sample.time
        if self.phase_start is None:
            self.phase_start = now
        age = (now - self.phase_start).total_seconds()
        handler = getattr(self, "_" + self.phase)
        return handler(dev, sample, now, age)

    def _output_on(self, sample):
        return (sample.status not in ("Empty", ACTIVATION_STATUS)
                and sample.voltage >= WAKE_VOLTAGE)

    def _check(self, dev, sample, now, age):
        if sample.status == ACTIVATION_STATUS:
            return None
        if self._output_on(sample):
            if self.rounds:
                self.run.note(now, "Zellausgang wieder da (%.3f V)"
                              % sample.voltage)
            self._start(dev, "C", now)
            return None
        limit = int(self.profile["activation_rounds"])
        if self.rounds >= limit:
            return ("DEFEKT \u2013 Ausgang bleibt nach %d Aktivierung(en) "
                    "bei 0 V" % self.rounds)
        self.run.note(now, "0 V am Zellausgang \u2013 0-V-Aktivierung")
        self._begin_activation(dev, now)
        return None

    def _activate(self, dev, sample, now, age):
        active = sample.status == ACTIVATION_STATUS
        if active:
            self.seen_active = True
            if sample.current > MAX_ACTIVATION_A or \
                    sample.voltage > MAX_INNER_V:
                dev.exit_activation(self.slot)
                return ("FEHLER \u2013 Aktivierung abgebrochen (%.3f V, "
                        "%.3f A)" % (sample.voltage, sample.current))
            self.max_a = max(self.max_a, sample.current)
            # FW 3.0.80 reports 0 A during the whole activation although
            # the inner voltage rises: judge the cell by its voltage only
            if sample.voltage >= WAKE_VOLTAGE:
                if self.first_v is None:
                    self.first_v = sample.voltage
                    if self.rounds == 1 and self.first_v < MIN_INNER_V:
                        dev.exit_activation(self.slot)
                        return ("DEFEKT \u2013 zu tief entladen (innen "
                                "%.2f V), nicht laden, entsorgen"
                                % self.first_v)
                self.last_v = sample.voltage
            if age >= NO_CURRENT_S and self.first_v is None \
                    and self.max_a < NO_CELL_A:
                dev.exit_activation(self.slot)
                return ("ABGEBROCHEN \u2013 keine Spannung und kein Strom "
                        "bei der Aktivierung (keine Zelle/kein Kontakt)")
            return None
        if age < PROCESS_GRACE_S:
            return None
        if not self.seen_active:
            return ("FEHLER \u2013 0-V-Aktivierung startet nicht (am "
                    "Ger\u00e4t GSV > ACTIVATE BATT ENABLE einschalten)")
        if self.first_v is None:
            return ("ABGEBROCHEN \u2013 keine Spannung bei der Aktivierung "
                    "(keine Zelle/kein Kontakt)")
        current = ("%.0f mA" % (self.max_a * 1000) if self.max_a >= NO_CELL_A
                   else "Strom vom Ger\u00e4t nicht gemeldet")
        self.run.note(now, "0-V-Aktivierung Runde %d: innen %.3f \u2192 "
                      "%.3f V, %s"
                      % (self.rounds, self.first_v, self.last_v, current))
        self._set("wake", now)
        return None

    def _wake(self, dev, sample, now, age):
        if age < 6:
            return None
        if self._output_on(sample):
            self.run.note(now, "Zellausgang wieder da (%.3f V) nach %d "
                          "Aktivierung(en)" % (sample.voltage, self.rounds))
            self._start(dev, "C", now)
            return None
        if self.last_v - self.first_v < 0.005:
            return ("DEFEKT \u2013 nimmt bei der Aktivierung keine Ladung "
                    "auf (innen %.3f V)" % self.last_v)
        if self.rounds >= int(self.profile["activation_rounds"]):
            return ("DEFEKT \u2013 Ausgang bleibt nach %d Aktivierungen bei "
                    "0 V" % self.rounds)
        self._begin_activation(dev, now)
        return None

    def _charge(self, dev, sample, now, age):
        return self._process(dev, sample, now, age)

    def _recharge(self, dev, sample, now, age):
        return self._process(dev, sample, now, age)

    def _discharge(self, dev, sample, now, age):
        return self._process(dev, sample, now, age)

    def _process(self, dev, sample, now, age):
        if age < PROCESS_GRACE_S:
            return None
        if sample.process == "Completed":
            # keep PC control during the rests (no auto start of the slot)
            return self._completed(dev, sample, now)
        if not self.verified and sample.status not in (
                "Empty", "Accessed", "Ready"):
            self.verified = True
            task = "D" if self.phase == "discharge" else "C"
            diffs = dev.verify_program(self.slot,
                                       phase_profile(self.profile, task))
            if diffs:
                dev.stop(self.slot)
                dev.release(self.slot)
                return ("FEHLER \u2013 Ladeger\u00e4t hat die Werte ersetzt "
                        "(%s); UI MODE auf Professional stellen"
                        % "; ".join(diffs))
        if sample.status.startswith("Err"):
            self.error_samples += 1
            if self.error_samples >= ERROR_SAMPLES:
                dev.stop(self.slot)
                dev.release(self.slot)
                return error_text(sample.status)
        else:
            self.error_samples = 0
        if sample.status != "Empty":
            self.cutoff_since = None
            return None
        if self.cutoff_since is None:
            self.cutoff_since = now
        if (now - self.cutoff_since).total_seconds() < CUTOFF_S:
            return None
        dev.stop(self.slot)
        dev.release(self.slot)
        if self.phase == "discharge":
            self.run.note(now, "Zelle hat am Entladeende abgeschaltet")
            return self._discharge_done(now)
        self.restarts += 1
        if self.restarts > MAX_RESTARTS:
            return ("DEFEKT \u2013 schaltet beim Laden immer wieder ab "
                    "(%d Mal)" % self.restarts)
        self.run.note(now, "Zelle hat beim Laden abgeschaltet \u2013 neue "
                      "Aktivierung")
        self.rounds = 0
        self._set("check", now)
        return None

    def _completed(self, dev, sample, now):
        status = sample.status or self.run.last_status
        if "Err" in status:
            return error_text(status)
        if self.phase == "discharge":
            self.run.note(now, "Entladetest beendet (%s)" % status)
            return self._discharge_done(now)
        self.run.note(now, "%s beendet (%s)"
                      % (self.PHASE_TEXT[self.phase].title(), status))
        if self.profile["task"] == "Rp":
            return "OK \u2013 repariert und geladen"
        if self.phase == "recharge":
            return self._final_result()
        charged_s = (now - self.phase_start).total_seconds()
        if charged_s < SHORT_CHARGE_S:
            # cell was already full (cold): a rest is only needed after a
            # real charge
            self.run.note(now, "Zelle war schon voll \u2013 keine Pause vor "
                          "dem Entladetest")
            self._start(dev, "D", now)
            return None
        self._set("rest1", now)
        return None

    def _discharge_done(self, now):
        stage = self.run.last_stage(-1)
        mwh = stage.mwh if stage else 0.0
        rating, pct = rate_energy(mwh, self.profile)
        self.rating = rating
        self.run.rating = rating
        self.run.rating_pct = pct
        self.run.note(now, "Entladeenergie %.0f mWh = %.0f %% von %s mWh "
                      "\u2192 %s" % (mwh, pct, self.profile["nominal_mwh"],
                                     rating))
        self._set("rest2", now)
        return None

    def _rest1(self, dev, sample, now, age):
        if age >= float(self.profile["rest_charge_min"]) * 60:
            self._start(dev, "D", now)
        return None

    def _rest2(self, dev, sample, now, age):
        if age >= float(self.profile["rest_discharge_min"]) * 60:
            self.final = True
            self.rounds = 0
            self._set("check", now)
        return None

    def _final_result(self):
        pct = self.run.rating_pct or 0.0
        if self.rating == "gut":
            return "OK \u2013 repariert, Kapazit\u00e4t gut (%.0f %%)" % pct
        if self.rating == "schwach":
            return "SCHWACH \u2013 repariert, nur %.0f %% Kapazit\u00e4t" % pct
        return "DEFEKT \u2013 nur %.0f %% Kapazit\u00e4t" % pct


def _ticks(lo, hi, count=5):
    if hi <= lo:
        hi = lo + 1.0
    step = (hi - lo) / count
    return [lo + step * i for i in range(count + 1)]


def svg_chart(samples, start, width=900, height=340):
    """Inline SVG with voltage (blue, left) and current (red, right)."""
    # Detection phase / removed cell reads 0 V and would squash the curve
    samples = [s for s in samples if s.status != "Empty"]
    if len(samples) < 2:
        return "<p>Zu wenige Messwerte f\u00fcr eine Kurve.</p>"
    step = max(1, len(samples) // 2000)
    points = samples[::step]
    if points[-1] is not samples[-1]:
        points.append(samples[-1])
    times = [(s.time - start).total_seconds() / 3600.0 for s in points]
    volts = [s.voltage for s in points]
    amps = [s.current for s in points]
    left, right, top, bottom = 60, 60, 20, 40
    plot_w = width - left - right
    plot_h = height - top - bottom
    t_max = max(times[-1], 1e-6)
    v_lo, v_hi = min(volts), max(volts)
    pad = max((v_hi - v_lo) * 0.1, 0.05)
    v_lo, v_hi = v_lo - pad, v_hi + pad
    a_lo, a_hi = min(amps + [0.0]), max(amps + [0.0])
    pad = max((a_hi - a_lo) * 0.1, 0.05)
    a_lo, a_hi = a_lo - pad, a_hi + pad

    def x_of(t):
        return left + plot_w * t / t_max

    def y_of(value, lo, hi):
        return top + plot_h * (1.0 - (value - lo) / (hi - lo))

    parts = ["<svg xmlns='http://www.w3.org/2000/svg' width='%d' "
             "height='%d' font-family='Segoe UI,Arial' font-size='11'>"
             % (width, height),
             "<rect x='%d' y='%d' width='%d' height='%d' fill='#fff' "
             "stroke='#999'/>" % (left, top, plot_w, plot_h)]
    for value in _ticks(v_lo, v_hi):
        y = y_of(value, v_lo, v_hi)
        parts.append("<line x1='%d' y1='%.1f' x2='%d' y2='%.1f' "
                     "stroke='#e6e6e6'/>" % (left, y, left + plot_w, y))
        parts.append("<text x='%d' y='%.1f' text-anchor='end' "
                     "fill='#1f5fbf'>%s</text>"
                     % (left - 4, y + 4, format_number(value, 2)))
    for value in _ticks(a_lo, a_hi):
        y = y_of(value, a_lo, a_hi)
        parts.append("<text x='%d' y='%.1f' fill='#c0392b'>%s</text>"
                     % (left + plot_w + 4, y + 4, format_number(value, 2)))
    for value in _ticks(0.0, t_max):
        x = x_of(value)
        parts.append("<line x1='%.1f' y1='%d' x2='%.1f' y2='%d' "
                     "stroke='#e6e6e6'/>" % (x, top, x, top + plot_h))
        parts.append("<text x='%.1f' y='%d' text-anchor='middle'>%s</text>"
                     % (x, top + plot_h + 14, format_number(value, 2)))
    parts.append("<text x='%d' y='%d' text-anchor='middle'>Zeit in "
                 "Stunden</text>" % (left + plot_w // 2, height - 6))
    parts.append("<text x='12' y='%d' fill='#1f5fbf' transform='rotate(-90 "
                 "12 %d)' text-anchor='middle'>Spannung V</text>"
                 % (top + plot_h // 2, top + plot_h // 2))
    parts.append("<text x='%d' y='%d' fill='#c0392b' transform='rotate(90 "
                 "%d %d)' text-anchor='middle'>Strom A</text>"
                 % (width - 10, top + plot_h // 2, width - 10,
                    top + plot_h // 2))
    for values, lo, hi, color in ((amps, a_lo, a_hi, "#c0392b"),
                                  (volts, v_lo, v_hi, "#1f5fbf")):
        coords = " ".join("%.1f,%.1f" % (x_of(t), y_of(v, lo, hi))
                          for t, v in zip(times, values))
        parts.append("<polyline fill='none' stroke='%s' stroke-width='1.5' "
                     "points='%s'/>" % (color, coords))
    parts.append("</svg>")
    return "".join(parts)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", default="COM20")
    parser.add_argument("--programs", action="store_true",
                        help="die 32 gespeicherten Programme anzeigen")
    parser.add_argument("--settings", action="store_true",
                        help="GSV-Einstellungen anzeigen")
    args = parser.parse_args()
    dev = S8000(args.port)
    try:
        print(dev.identify())
        print("Laufzeit:", dev.uptime())
        for slot, (volt, amp, ah, wh) in zip(SLOTS, dev.measure_all()):
            print("Schacht %d: %-16s %6.3f V %6.3f A %7.1f mAh %7.1f mWh "
                  "LED %s" % (slot, dev.status(slot), volt, amp, ah * 1000,
                              wh * 1000, dev.led(slot)))
        if args.settings:
            values = dev.read_settings()
            for switch in GSV_SWITCHES:
                print("%-45s %s" % (switch.label,
                                    "ein" if values[switch.key] else "aus"))
            for slot in SLOTS:
                print("Standardprogramm Schacht %d: %s"
                      % (slot, values["default_%d" % slot]))
        if args.programs:
            for number in PROGRAMS:
                program = dev.read_program(number)
                print("%2d %-10s %-16s %s" % (
                    number, program["short_name"], program["long_name"],
                    profile_summary(program)))
    finally:
        dev.close()


if __name__ == "__main__":
    main()
