"""Gyrfalcon S8000 - window "Ladegeraet" (like the TestController panels).

Tabs:
    Schacht-Steuerung   program of a slot: load a stored program, change
                        values live (SUPEr:PROGram:...), start/stop and
                        0 V activation at the charger (no log)
    Programme im Geraet the 32 stored programs: list, edit, store in Flash
    Geraeteeinstellungen GSV switches and default program per slot

All charger access runs as job in the Worker thread of Gyrfalcon_S8000.py
(App.device_call), so logged runs keep being polled. ProfileEditor is
also used by the parameter dialog of the slot cards.

Started directly, it opens the main program, connects to the charger and
shows this window (same as Gyrfalcon_S8000.py --device-window):

    python s8000_device_gui.py [--port COM20]
"""

import datetime
import os
import sys
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

import s8000_core as core

SCRIPT_VERSION = "01.00R002"
SCRIPT_DATE = "12.12.2026"
AI_CREDITS_USED = 13140

TITLE = "Gyrfalcon S8000 Ladeger\u00e4t"
HINT_COLOR = "#3d7ad6"
ERROR_COLOR = "#c0392b"
GRAY = "#666666"
TABS = ("slot", "programs", "settings")

SLOT_HINT = (
    "Start, Stopp und 0-V-Aktivierung wirken wie die Tasten am "
    "Ladeger\u00e4t: es l\u00e4uft das Programm des Schachts. Ein Protokoll "
    "entsteht nur, wenn im Hauptfenster \"Am Ladeger\u00e4t gestartete "
    "Abl\u00e4ufe automatisch mitschreiben\" eingeschaltet ist.\n"
    "L\u00e4uft im Schacht ein Protokoll, lassen sich die Werte trotzdem "
    "live \u00e4ndern (wird im Bericht vermerkt); Stopp beendet dann auch das "
    "Protokoll. 1,5-V-Li-Ion-Programme haben keine live \u00e4nderbaren "
    "Werte.")
PROGRAM_HINT = (
    "Gespeichert wird dauerhaft im Ladeger\u00e4t (wie im Konfigurator von "
    "TestController). Dazu m\u00fcssen alle Sch\u00e4chte leer sein und kein "
    "Ablauf laufen. Nach dem Speichern wird das Programm zur\u00fcckgelesen "
    "und gepr\u00fcft.")
SETTINGS_HINT = (
    "Die Einstellungen werden dauerhaft im Ladeger\u00e4t gespeichert. "
    "UI MODE (Simple/Professional) gibt es nur am Ger\u00e4t: GSV > UI MODE; "
    "f\u00fcr PC-Abl\u00e4ufe \"Professional\" w\u00e4hlen.")


def parse_number(text):
    return float(str(text).strip().replace(",", "."))


def build_value_rows(frame, params, values):
    """Entry (or combobox) per parameter; returns {key: StringVar}."""
    entries = {}
    for row, param in enumerate(params):
        ttk.Label(frame, text=param.label).grid(row=row, column=0,
                                                sticky="w", padx=(0, 8))
        value = values.get(param.key, core.BASE_VALUES[param.key])
        if param.kind == "choice":
            var = tk.StringVar(value=core.CYCLE_MODE_NAMES.get(
                value, core.CYCLE_MODES[0][1]))
            ttk.Combobox(frame, textvariable=var, state="readonly", width=26,
                         values=[n for _, n in core.CYCLE_MODES]).grid(
                row=row, column=1, columnspan=2, sticky="w", pady=1)
        else:
            var = tk.StringVar(value=core.format_number(value))
            ttk.Entry(frame, textvariable=var, width=10).grid(
                row=row, column=1, sticky="w", pady=1)
            ttk.Label(frame, text="%s   (%s ... %s)" % (
                param.unit, core.format_number(param.lo),
                core.format_number(param.hi)), foreground=GRAY).grid(
                    row=row, column=2, sticky="w")
        entries[param.key] = var
    return entries


def read_value_rows(entries):
    """({key: value}, [errors]); unreadable numbers stay as text."""
    values, errors = {}, []
    codes = dict((n, c) for c, n in core.CYCLE_MODES)
    for key, var in entries.items():
        param = core.PARAM_BY_KEY[key]
        text = var.get()
        if param.kind == "choice":
            values[key] = codes.get(text, "CDC")
            continue
        try:
            number = parse_number(text)
        except ValueError:
            errors.append("%s: keine Zahl" % param.label)
            values[key] = text
            continue
        values[key] = int(round(number)) if param.kind == "int" else number
    return values, errors


def value_text(values):
    parts = []
    for key, value in values.items():
        param = core.PARAM_BY_KEY[key]
        if param.kind == "choice":
            parts.append("%s %s" % (param.label,
                                    core.CYCLE_MODE_NAMES.get(value, value)))
        else:
            parts.append("%s %s %s" % (param.label,
                                       core.format_number(value), param.unit))
    return ", ".join(parts)


class ProfileEditor(ttk.Frame):
    """Cell type, task and the values of a profile or stored program."""

    def __init__(self, master, profile, device_only=False, width=40):
        ttk.Frame.__init__(self, master)
        self.device_only = device_only
        self.entries = {}
        self.profile = dict(profile)
        ttk.Label(self, text="Zelltyp").grid(row=0, column=0, sticky="w")
        self.type_var = tk.StringVar()
        box = ttk.Combobox(self, textvariable=self.type_var, state="readonly",
                           width=width, values=[n for _, n in core.TYPES])
        box.grid(row=0, column=1, sticky="we", pady=2)
        box.bind("<<ComboboxSelected>>", self._type_changed)
        ttk.Label(self, text="Aufgabe").grid(row=1, column=0, sticky="w")
        self.task_var = tk.StringVar()
        self.task_box = ttk.Combobox(self, textvariable=self.task_var,
                                     state="readonly", width=width)
        self.task_box.grid(row=1, column=1, sticky="we", pady=2)
        self.task_box.bind("<<ComboboxSelected>>",
                           lambda event: self._build_fields())
        self.fields = ttk.LabelFrame(self, text="Werte", padding=6)
        self.fields.grid(row=2, column=0, columnspan=2, sticky="we",
                         pady=(8, 4))
        self.columnconfigure(1, weight=1)
        self.set_profile(profile)

    def set_profile(self, profile):
        self.profile = dict(profile)
        self.entries = {}
        self.type_var.set(core.TYPE_NAMES[self.profile["type"]])
        self._fill_tasks(self.profile["task"])

    def type_code(self):
        for code, name in core.TYPES:
            if name == self.type_var.get():
                return code
        return "Li"

    def task_code(self):
        for code, name in core.TASK_NAMES.items():
            if name == self.task_var.get():
                return code
        return "C"

    def _tasks(self):
        tasks = core.TYPE_TASKS[self.type_code()]
        if self.device_only:
            tasks = [t for t in tasks if t not in core.REPAIR_TASKS]
        return tasks

    def _params(self):
        params = core.applicable_params(self.type_code(), self.task_code())
        if self.device_only:
            params = [p for p in params if p.scpi]
        return params

    def _fill_tasks(self, task):
        tasks = self._tasks()
        self.task_box["values"] = [core.TASK_NAMES[t] for t in tasks]
        self.task_var.set(core.TASK_NAMES[task if task in tasks
                                          else tasks[0]])
        self._build_fields()

    def _type_changed(self, event=None):
        self._read_fields()
        cell_type = self.type_code()
        if cell_type != self.profile["type"]:
            keep = dict((k, v) for k, v in self.profile.items()
                        if k in ("name", "number", "long_name",
                                 "short_name"))
            self.profile = core.make_profile(keep.get("name", ""),
                                             cell_type, self.task_code())
            self.profile.update(keep)
            self.entries = {}
        self._fill_tasks(self.task_code())

    def _read_fields(self):
        self.profile.update(read_value_rows(self.entries)[0])

    def _build_fields(self):
        self._read_fields()
        for child in self.fields.winfo_children():
            child.destroy()
        self.entries = build_value_rows(self.fields, self._params(),
                                        self.profile)

    def collect(self):
        """(profile, errors of unreadable numbers)."""
        values, errors = read_value_rows(self.entries)
        profile = dict(self.profile)
        profile.update(values)
        profile["type"] = self.type_code()
        profile["task"] = self.task_code()
        return profile, errors


# jobs: run in the Worker thread with worker.dev connected -------------
def _not_logged(worker, slot):
    if slot in worker.runs:
        raise core.S8000Error("Schacht %d l\u00e4uft mit Protokoll \u2013 "
                              "erst dort \"Stopp\" dr\u00fccken" % slot, 0)


def job_read_slot(worker, slot):
    dev = worker.dev
    run = worker.runs.get(slot)
    return {"slot": slot, "status": dev.status(slot),
            "number": dev.slot_program(slot),
            "profile": dev.read_profile(slot), "logged": run is not None,
            "cell_id": run.cell_id if run is not None else ""}


def job_select(worker, slot, number):
    _not_logged(worker, slot)
    worker.dev.select_program(slot, number)
    worker.log("Schacht %d: Programm %d geladen" % (slot, number))
    return job_read_slot(worker, slot)


def job_run(worker, slot):
    _not_logged(worker, slot)
    worker.dev.run_program(slot)
    worker.log("Schacht %d: Programm am Ladeger\u00e4t gestartet" % slot)
    return job_read_slot(worker, slot)


def job_stop(worker, slot):
    worker.stop_slot(slot)
    return job_read_slot(worker, slot)


def job_change(worker, slot, cell_type, task, values):
    worker.dev.change_running(slot, cell_type, task, values)
    text = value_text(values)
    run = worker.runs.get(slot)
    if run is not None:
        run.profile.update(values)
        run.verified = True
        run.note(datetime.datetime.now(), "Live ge\u00e4ndert: %s" % text)
        worker.post_runs()
    worker.log("Schacht %d: live ge\u00e4ndert: %s" % (slot, text))
    return job_read_slot(worker, slot)


def job_activation(worker, slot, start):
    _not_logged(worker, slot)
    if start:
        worker.dev.activate(slot)
    else:
        worker.dev.exit_activation(slot)
    worker.log("Schacht %d: 0-V-Aktivierung %s" % (
        slot, "gestartet" if start else "beendet"))
    return job_read_slot(worker, slot)


def job_read_program(worker, number):
    return worker.dev.read_program(number)


def job_save_program(worker, profile):
    if worker.runs:
        raise core.S8000Error(
            "Erst alle protokollierten Abl\u00e4ufe beenden (Schacht %s)"
            % ", ".join(str(s) for s in sorted(worker.runs)), 0)
    diffs, stored = worker.dev.save_program(profile)
    worker.log("Programm %d im Ladeger\u00e4t gespeichert: %s - %s%s" % (
        stored["number"], stored["long_name"], core.profile_summary(stored),
        " - ABWEICHUNG: %s" % "; ".join(diffs) if diffs else ""))
    return diffs, stored


def job_read_settings(worker):
    return worker.dev.read_settings()


def job_write_settings(worker, changes):
    for key, value in changes.items():
        worker.dev.write_setting(key, value)
    values = worker.dev.read_settings()
    worker.post("config", values["activation"])
    worker.log("Ger\u00e4teeinstellungen gespeichert: %s" % ", ".join(
        "%s=%s" % (k, v) for k, v in changes.items()))
    return values


class DeviceWindow(tk.Toplevel):
    """Super control, stored programs and GSV settings of the charger."""

    def __init__(self, app, tab="slot"):
        tk.Toplevel.__init__(self, app.root)
        self.app = app
        self.alive = True
        self.programs = {}
        self.slot_info = None
        self.settings = None
        self.reading = False
        self.title(TITLE)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=8, pady=8)
        self.tabs = {}
        for key, text, build in (
                ("slot", "Schacht-Steuerung", self._build_slot_tab),
                ("programs", "Programme im Ger\u00e4t",
                 self._build_program_tab),
                ("settings", "Ger\u00e4teeinstellungen (GSV)",
                 self._build_settings_tab)):
            frame = ttk.Frame(self.notebook, padding=10)
            self.notebook.add(frame, text=text)
            self.tabs[key] = frame
            build(frame)
        self.status_var = tk.StringVar()
        self.status_label = ttk.Label(self, textvariable=self.status_var,
                                      foreground=HINT_COLOR, wraplength=900,
                                      justify="left")
        self.status_label.pack(fill="x", padx=10, pady=(0, 8))
        self._fill_program_boxes()
        self.show(tab)
        self.refresh()

    # helpers ------------------------------------------------------------
    def show(self, tab):
        self.notebook.select(self.tabs.get(tab, self.tabs["slot"]))
        self.deiconify()
        self.lift()

    def close(self):
        self.alive = False
        self.app.device_window = None
        self.destroy()

    def message(self, text, error=False):
        self.status_var.set(text)
        self.status_label.configure(foreground=ERROR_COLOR if error
                                    else HINT_COLOR)

    def call(self, fn, args, done, busy="", failed=None):
        """Run fn(worker, *args) in the Worker; done(value) afterwards."""
        if busy:
            self.message(busy)

        def finished(ok, value):
            if not self.alive:
                return
            if ok:
                done(value)
                return
            if failed is not None:
                failed()
            self.message("Fehler: %s" % value, error=True)

        if not self.app.device_call(fn, args, finished):
            self.message("Nicht verbunden \u2013 erst im Hauptfenster "
                         "\"Verbinden\" dr\u00fccken", error=True)
            if failed is not None:
                failed()
            return False
        return True

    def refresh(self):
        self._read_settings()
        self._read_slot()
        self._read_programs()

    def program_label(self, number):
        program = self.programs.get(number)
        return "%d \u2013 %s" % (number, program["long_name"]
                                 if program else "(nicht gelesen)")

    @staticmethod
    def label_number(text):
        try:
            return int(text.split()[0])
        except (ValueError, IndexError):
            return None

    def _fill_program_boxes(self):
        labels = [self.program_label(n) for n in core.PROGRAMS]
        pairs = [(self.load_box, self.load_var)] + [
            (self.default_boxes[s], self.default_vars[s])
            for s in core.SLOTS]
        for box, var in pairs:
            number = self.label_number(var.get())
            box["values"] = labels
            if number is not None:
                var.set(self.program_label(number))

    # slot tab -----------------------------------------------------------
    def _build_slot_tab(self, tab):
        top = ttk.Frame(tab)
        top.pack(fill="x")
        ttk.Label(top, text="Schacht").pack(side="left")
        self.slot_var = tk.IntVar(value=1)
        for slot in core.SLOTS:
            ttk.Radiobutton(top, text=str(slot), value=slot,
                            variable=self.slot_var,
                            command=self._read_slot).pack(side="left",
                                                          padx=4)
        ttk.Button(top, text="Neu lesen",
                   command=self._read_slot).pack(side="left", padx=(12, 0))
        self.slot_text = tk.StringVar(value="-")
        ttk.Label(tab, textvariable=self.slot_text, justify="left").pack(
            fill="x", pady=(8, 4))
        row = ttk.Frame(tab)
        row.pack(fill="x", pady=4)
        ttk.Label(row, text="Programm aus dem Ger\u00e4t").pack(side="left")
        self.load_var = tk.StringVar()
        self.load_box = ttk.Combobox(row, textvariable=self.load_var,
                                     state="readonly", width=28)
        self.load_box.pack(side="left", padx=6)
        ttk.Button(row, text="In den Schacht laden",
                   command=self._load_program).pack(side="left")
        self.live_frame = ttk.LabelFrame(
            tab, text="Werte des Schachtprogramms (auch w\u00e4hrend des "
            "Laufs \u00e4nderbar)", padding=6)
        self.live_frame.pack(fill="x", pady=6)
        self.live_entries = {}
        ttk.Button(tab, text="Ge\u00e4nderte Werte senden",
                   command=self._send_live).pack(anchor="e")
        buttons = ttk.Frame(tab)
        buttons.pack(fill="x", pady=(10, 4))
        for text, command in (
                ("Start", self._run), ("Stopp", self._stop),
                ("0-V-Aktivierung starten",
                 lambda: self._activation(True)),
                ("0-V-Aktivierung beenden",
                 lambda: self._activation(False))):
            ttk.Button(buttons, text=text, command=command).pack(
                side="left", expand=True, fill="x", padx=2)
        ttk.Label(tab, text=SLOT_HINT, foreground=GRAY, wraplength=680,
                  justify="left").pack(fill="x", pady=(8, 0))

    def _read_slot(self):
        slot = self.slot_var.get()
        self.call(job_read_slot, (slot,), self._show_slot,
                  "lese Schacht %d ..." % slot)

    def _show_slot(self, info):
        self.slot_info = info
        profile = info["profile"]
        number = info["number"]
        program = "tempor\u00e4r (vom PC gesetzt oder live ge\u00e4ndert)" \
            if number not in core.PROGRAMS else self.program_label(number)
        log = "l\u00e4uft (Zelle %s)" % info["cell_id"] if info["logged"] \
            else "keins"
        self.slot_text.set("Schacht %d: %s\nProgramm: %s\n%s\nProtokoll: %s"
                           % (info["slot"], info["status"], program,
                              core.profile_summary(profile), log))
        if number in core.PROGRAMS:
            self.load_var.set(self.program_label(number))
        for child in self.live_frame.winfo_children():
            child.destroy()
        params = core.super_params(profile["type"], profile["task"])
        self.live_entries = build_value_rows(self.live_frame, params,
                                             profile)
        if not params:
            ttk.Label(self.live_frame, text="keine live \u00e4nderbaren "
                      "Werte", foreground=GRAY).grid(row=0, column=0,
                                                     sticky="w")
        self.message("Schacht %d gelesen" % info["slot"])

    def _load_program(self):
        number = self.label_number(self.load_var.get())
        if number is None:
            self.message("Bitte ein Programm w\u00e4hlen", error=True)
            return
        slot = self.slot_var.get()
        self.call(job_select, (slot, number), self._show_slot,
                  "lade Programm %d in Schacht %d ..." % (number, slot))

    def _send_live(self):
        info = self.slot_info
        if not info or not self.live_entries:
            return
        values, errors = read_value_rows(self.live_entries)
        if errors:
            messagebox.showerror(TITLE, "\n".join(errors), parent=self)
            return
        profile = info["profile"]
        changed = {}
        for key, value in values.items():
            old = profile.get(key)
            if core.PARAM_BY_KEY[key].kind == "choice":
                differs = value != old
            else:
                differs = abs(float(value) - float(old)) > 0.0005
            if differs:
                changed[key] = value
        errors = core.validate_profile(dict(profile, **changed))
        if errors:
            messagebox.showerror(TITLE, "\n".join(errors), parent=self)
            return
        if not changed:
            self.message("Keine Werte ge\u00e4ndert")
            return
        text = value_text(changed)

        def sent(info):
            self._show_slot(info)
            self.message("Schacht %d: gesendet und zur\u00fcckgelesen: %s"
                         % (info["slot"], text))

        self.call(job_change, (info["slot"], profile["type"],
                               profile["task"], changed), sent,
                  "sende an Schacht %d: %s" % (info["slot"], text))

    def _run(self):
        slot = self.slot_var.get()
        self.call(job_run, (slot,), self._show_slot,
                  "starte Schacht %d ..." % slot)

    def _stop(self):
        slot = self.slot_var.get()
        self.call(job_stop, (slot,), self._show_slot,
                  "stoppe Schacht %d ..." % slot)

    def _activation(self, start):
        slot = self.slot_var.get()
        if start and not messagebox.askyesno(
                TITLE, "0-V-Aktivierung in Schacht %d starten?\n\n200 mA "
                "f\u00fcr 2 Minuten. Nur f\u00fcr Zellen mit ausgel\u00f6ster "
                "Schutzschaltung und nur unter Aufsicht." % slot,
                parent=self):
            return
        self.call(job_activation, (slot, start), self._show_slot,
                  "0-V-Aktivierung Schacht %d ..." % slot)

    # program tab --------------------------------------------------------
    def _build_program_tab(self, tab):
        left = ttk.Frame(tab)
        left.pack(side="left", fill="both", expand=True)
        columns = (("nr", "Nr", 36), ("short", "Kurzname", 100),
                   ("long", "Langname", 150), ("type", "Zelltyp", 170),
                   ("task", "Aufgabe", 150))
        self.tree = ttk.Treeview(left, columns=[c[0] for c in columns],
                                 show="headings", height=22,
                                 selectmode="browse")
        for key, text, width in columns:
            self.tree.heading(key, text=text)
            self.tree.column(key, width=width, anchor="w",
                             stretch=key == "type")
        scroll = ttk.Scrollbar(left, orient="vertical",
                               command=self.tree.yview)
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        scroll.grid(row=0, column=1, sticky="ns")
        left.rowconfigure(0, weight=1)
        left.columnconfigure(0, weight=1)
        self.tree.bind("<<TreeviewSelect>>", self._pick_program)
        for number in core.PROGRAMS:
            self.tree.insert("", "end", iid=str(number),
                             values=(number, "", "", "", ""))
        ttk.Button(left, text="Alle Programme lesen",
                   command=self._read_programs).grid(row=1, column=0,
                                                     sticky="w", pady=(6, 0))

        right = ttk.LabelFrame(tab, text="Programm bearbeiten", padding=8)
        right.pack(side="left", fill="y", padx=(10, 0))
        ttk.Label(right, text="Programm Nr.").grid(row=0, column=0,
                                                   sticky="w")
        self.number_var = tk.StringVar(value="0")
        ttk.Spinbox(right, from_=0, to=31, width=5,
                    textvariable=self.number_var).grid(row=0, column=1,
                                                       sticky="w", pady=2)
        self.short_var = tk.StringVar()
        self.long_var = tk.StringVar()
        entries = []
        for row, (label, var, width) in enumerate((
                ("Kurzname (max. %d)" % core.SHORT_NAME_LEN, self.short_var,
                 14),
                ("Langname (max. %d)" % core.LONG_NAME_LEN, self.long_var,
                 22)), 1):
            ttk.Label(right, text=label).grid(row=row, column=0, sticky="w")
            entry = ttk.Entry(right, textvariable=var, width=width)
            entry.grid(row=row, column=1, sticky="w", pady=2)
            entry.bind("<FocusIn>", lambda e, w=entry: setattr(
                self, "name_entry", w))
            entries.append(entry)
        self.name_entry = entries[1]
        symbols = ttk.Frame(right)
        symbols.grid(row=3, column=0, columnspan=2, sticky="w", pady=2)
        ttk.Label(symbols, text="Zeichen").pack(side="left")
        for symbol in core.NAME_SYMBOLS:
            ttk.Button(symbols, text=symbol, width=2,
                       command=lambda s=symbol: self._insert_symbol(s)).pack(
                           side="left")
        ttk.Button(symbols, text="Namen vorschlagen",
                   command=self._suggest).pack(side="left", padx=(8, 0))
        self.editor = ProfileEditor(right, core.BUILTIN_PROFILES[0],
                                    device_only=True, width=30)
        self.editor.grid(row=4, column=0, columnspan=2, sticky="we",
                         pady=(6, 0))
        buttons = ttk.Frame(right)
        buttons.grid(row=5, column=0, columnspan=2, sticky="we", pady=4)
        ttk.Button(buttons, text="Im Ladeger\u00e4t speichern",
                   command=self._save_program).pack(side="left", expand=True,
                                                    fill="x")
        ttk.Button(buttons, text="Als PC-Profil speichern",
                   command=self._save_as_profile).pack(
                       side="left", expand=True, fill="x", padx=(4, 0))
        template = ttk.Frame(right)
        template.grid(row=6, column=0, columnspan=2, sticky="we", pady=4)
        ttk.Label(template, text="Vorlage").pack(side="left")
        self.template_var = tk.StringVar()
        self.template_box = ttk.Combobox(template,
                                         textvariable=self.template_var,
                                         state="readonly", width=30,
                                         postcommand=self._fill_templates)
        self.template_box.pack(side="left", padx=4)
        ttk.Button(template, text="\u00fcbernehmen",
                   command=self._use_template).pack(side="left")
        ttk.Label(right, text=PROGRAM_HINT, foreground=GRAY, wraplength=420,
                  justify="left").grid(row=7, column=0, columnspan=2,
                                       sticky="we", pady=(6, 0))

    def _read_programs(self):
        if self.reading:
            return
        self.reading = True
        self._read_program(0)

    def _read_program(self, number):
        def done(program):
            self._show_program(program)
            if number + 1 in core.PROGRAMS:
                self._read_program(number + 1)
            else:
                self.reading = False
                self.message("%d Programme gelesen" % len(core.PROGRAMS))

        def failed():
            self.reading = False

        self.call(job_read_program, (number,), done,
                  "lese Programm %d von %d ..." % (number,
                                                   len(core.PROGRAMS) - 1),
                  failed)

    def _show_program(self, program):
        number = program["number"]
        self.programs[number] = program
        self.tree.item(str(number), values=(
            number, program["short_name"], program["long_name"],
            core.TYPE_NAMES.get(program["type"], program["type"]),
            core.TASK_NAMES.get(program["task"], program["task"])))
        self._fill_program_boxes()
        if self.settings is not None:
            self._show_defaults()

    def _pick_program(self, event=None):
        selection = self.tree.selection()
        if not selection:
            return
        number = int(selection[0])
        program = self.programs.get(number)
        self.number_var.set(str(number))
        if program is None:
            self.message("Programm %d ist noch nicht gelesen" % number)
            return
        self.editor.set_profile(program)
        self.short_var.set(program["short_name"])
        self.long_var.set(program["long_name"])

    def _insert_symbol(self, symbol):
        self.name_entry.insert("insert", symbol)
        self.name_entry.focus_set()

    def _suggest(self):
        profile, errors = self.editor.collect()
        if errors:
            messagebox.showerror(TITLE, "\n".join(errors), parent=self)
            return
        short, long_ = core.suggest_names(profile)
        self.short_var.set(short)
        self.long_var.set(long_)

    def _collect_program(self):
        profile, errors = self.editor.collect()
        try:
            number = int(self.number_var.get())
        except ValueError:
            number = None
        profile.update(number=number, short_name=self.short_var.get(),
                       long_name=self.long_var.get())
        if not errors:
            errors = core.validate_program(profile)
        if errors:
            messagebox.showerror(TITLE, "\n".join(errors), parent=self)
            return None
        return profile

    def _save_program(self):
        profile = self._collect_program()
        if profile is None:
            return
        number = profile["number"]
        old = self.programs.get(number)
        if not messagebox.askyesno(
                TITLE, "Programm %d im Ladeger\u00e4t \u00fcberschreiben?\n\n"
                "bisher: %s\nneu: %s\n%s\n\nAlle Sch\u00e4chte m\u00fcssen "
                "leer sein." % (number, old["long_name"] if old
                                else "(nicht gelesen)", profile["long_name"],
                                core.profile_summary(profile)),
                parent=self):
            return
        self.call(job_save_program, (profile,), self._saved,
                  "speichere Programm %d ..." % number)

    def _saved(self, result):
        diffs, stored = result
        self._show_program(stored)
        if diffs:
            text = ("Programm %d gespeichert, das Ladeger\u00e4t meldet aber "
                    "andere Werte:\n%s" % (stored["number"],
                                           "\n".join(diffs)))
            self.message(text, error=True)
            messagebox.showwarning(TITLE, text, parent=self)
        else:
            self.message("Programm %d gespeichert und zur\u00fcckgelesen: "
                         "%s" % (stored["number"], stored["long_name"]))

    def _save_as_profile(self):
        profile, errors = self.editor.collect()
        errors = errors or core.validate_profile(profile)
        if errors:
            messagebox.showerror(TITLE, "\n".join(errors), parent=self)
            return
        name = simpledialog.askstring(
            TITLE, "Name des PC-Profils:", parent=self,
            initialvalue=self.long_var.get().strip() or "Ger\u00e4teprogramm")
        if not name or not name.strip():
            return
        for key in ("number", "short_name", "long_name"):
            profile.pop(key, None)
        profile["name"] = name.strip()
        if self.app.save_user_profile(profile, parent=self):
            self.message("PC-Profil gespeichert: %s" % profile["name"])

    def _fill_templates(self):
        self.template_box["values"] = [
            p["name"] for p in self.app.all_profiles()
            if p["task"] not in core.REPAIR_TASKS]

    def _use_template(self):
        profile = self.app.find_profile(self.template_var.get())
        if profile is None:
            return
        self.editor.set_profile(profile)
        self._suggest()

    # settings tab -------------------------------------------------------
    def _build_settings_tab(self, tab):
        self.switch_vars = {}
        for row, switch in enumerate(core.GSV_SWITCHES):
            var = tk.BooleanVar()
            ttk.Checkbutton(tab, text=switch.label, variable=var).grid(
                row=row, column=0, sticky="w", pady=1)
            ttk.Label(tab, text=switch.hint, foreground=GRAY).grid(
                row=row, column=1, sticky="w", padx=8)
            self.switch_vars[switch.key] = var
        row = len(core.GSV_SWITCHES)
        ttk.Separator(tab).grid(row=row, column=0, columnspan=2, sticky="we",
                                pady=8)
        self.default_vars = {}
        self.default_boxes = {}
        for slot in core.SLOTS:
            row += 1
            ttk.Label(tab, text="Standardprogramm Schacht %d" % slot).grid(
                row=row, column=0, sticky="w")
            var = tk.StringVar()
            box = ttk.Combobox(tab, textvariable=var, state="readonly",
                               width=30)
            box.grid(row=row, column=1, sticky="w", padx=8, pady=1)
            self.default_vars[slot] = var
            self.default_boxes[slot] = box
        row += 1
        ttk.Label(tab, text="wird beim Einschalten geladen",
                  foreground=GRAY).grid(row=row, column=1, sticky="w",
                                        padx=8)
        row += 1
        self.uptime_var = tk.StringVar()
        ttk.Label(tab, textvariable=self.uptime_var).grid(
            row=row, column=0, columnspan=2, sticky="w", pady=(8, 0))
        row += 1
        buttons = ttk.Frame(tab)
        buttons.grid(row=row, column=0, columnspan=2, sticky="w", pady=8)
        ttk.Button(buttons, text="Neu lesen",
                   command=self._read_settings).pack(side="left")
        ttk.Button(buttons, text="\u00c4nderungen im Ladeger\u00e4t "
                   "speichern", command=self._write_settings).pack(
                       side="left", padx=6)
        ttk.Label(tab, text=SETTINGS_HINT, foreground=GRAY, wraplength=640,
                  justify="left").grid(row=row + 1, column=0, columnspan=2,
                                       sticky="w")

    def _read_settings(self):
        self.call(job_read_settings, (), self._show_settings,
                  "lese Ger\u00e4teeinstellungen ...")

    def _show_defaults(self):
        for slot, var in self.default_vars.items():
            number = self.settings.get("default_%d" % slot)
            var.set(self.program_label(number) if number in core.PROGRAMS
                    else "")

    def _show_settings(self, values):
        self.settings = values
        for key, var in self.switch_vars.items():
            var.set(bool(values[key]))
        self._show_defaults()
        self.uptime_var.set("Laufzeit seit dem Einschalten: %s"
                            % values["uptime"].replace("D|", " Tag(e) "))
        self.message("Ger\u00e4teeinstellungen gelesen")

    def _setting_changes(self):
        changes = {}
        for key, var in self.switch_vars.items():
            if bool(var.get()) != bool(self.settings[key]):
                changes[key] = bool(var.get())
        for slot, var in self.default_vars.items():
            number = self.label_number(var.get())
            key = "default_%d" % slot
            if number is not None and number != self.settings[key]:
                changes[key] = number
        return changes

    def _write_settings(self):
        if self.settings is None:
            self.message("Erst die Einstellungen lesen", error=True)
            return
        changes = self._setting_changes()
        if not changes:
            self.message("Keine Einstellung ge\u00e4ndert")
            return
        lines = []
        for key, value in changes.items():
            if key in core.GSV_BY_KEY:
                lines.append("%s: %s" % (core.GSV_BY_KEY[key].label,
                                         "ein" if value else "aus"))
            else:
                lines.append("Standardprogramm Schacht %s: %s" % (
                    key.split("_")[1], self.program_label(value)))
        if not messagebox.askyesno(
                TITLE, "Dauerhaft im Ladeger\u00e4t speichern?\n\n%s"
                % "\n".join(lines), parent=self):
            return
        self.call(job_write_settings, (changes,), self._settings_written,
                  "speichere Ger\u00e4teeinstellungen ...")

    def _settings_written(self, values):
        wanted = self._setting_changes()
        self._show_settings(values)
        failed = [k for k, v in wanted.items() if values.get(k) != v]
        if failed:
            self.message("Nicht \u00fcbernommen: %s" % ", ".join(failed),
                         error=True)
        else:
            self.message("Ger\u00e4teeinstellungen gespeichert und "
                         "zur\u00fcckgelesen")


def main():
    """Main program with this window open (connects automatically)."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import Gyrfalcon_S8000
    Gyrfalcon_S8000.main(["--device-window"] + sys.argv[1:])


if __name__ == "__main__":
    main()
