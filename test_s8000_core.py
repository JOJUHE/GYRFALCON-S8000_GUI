"""Tests for the Gyrfalcon S8000 core without hardware.

    python -m unittest test_s8000_core      (in this folder)
"""

import csv
import datetime
import os
import shutil
import tempfile
import unittest

import s8000_core as core

SCRIPT_VERSION = "01.00R011"
AI_CREDITS_USED = 13140


class FakeSerial(object):
    """Answers SCPI lines like the S8000 (set commands stay silent)."""

    def __init__(self, answers):
        self.answers = answers
        self.timeout = 0.6
        self.written = []
        self.pending = b""

    def reset_input_buffer(self):
        self.pending = b""

    def write(self, data):
        command = data.decode("latin-1").strip()
        self.written.append(command)
        answer = self.answers.get(command)
        if callable(answer):
            answer = answer(command)
        if answer is not None:
            self.pending = answer.encode("latin-1") + b"\r\n"

    def readline(self):
        data, self.pending = self.pending, b""
        return data

    def close(self):
        pass


def device(answers):
    fake = FakeSerial(answers)
    return core.S8000("COM99", serial_factory=lambda *a, **k: fake), fake


class ProfileTest(unittest.TestCase):
    def test_li_charge_commands_use_device_units(self):
        profile = core.make_profile("x", "Li", "C", charge_a=0.5)
        commands = core.program_commands(2, profile)
        self.assertEqual(commands[:2], ["PROGram:TYPE Ch2,Li",
                                        "PROGram:TASK Ch2,C"])
        self.assertIn("PROGram:CURRent:CHARge Ch2,0.500A", commands)
        self.assertIn("PROGram:VOLTage:TERMination Ch2,4.200V", commands)
        self.assertIn("PROGram:CAPAcity Ch2,3500mAh", commands)
        self.assertIn("PROGram:TIME:CHARge Ch2,600min", commands)
        self.assertFalse([c for c in commands if "DISCharge" in c
                          or "DELTaPeak" in c or "CYCLe" in c])

    def test_storage_sets_termination_to_storage_voltage(self):
        profile = core.make_profile("x", "Li", "St", storage_v=3.75)
        commands = core.program_commands(1, profile)
        terminations = [c for c in commands if "VOLTage:TERMination" in c]
        self.assertEqual(terminations,
                         ["PROGram:VOLTage:TERMination Ch1,3.750V"])

    def test_nimh_cycle_and_ld_specials(self):
        nimh = core.program_commands(
            3, core.make_profile("x", "Ni", "Cy", cycle_mode="DC",
                                 cycle_count=3))
        self.assertIn("PROGram:DELTaPeak Ch3,Advice", nimh)
        self.assertIn("PROGram:CYCLe:MODE Ch3,DC", nimh)
        self.assertIn("PROGram:CYCLe:COUNts Ch3,3", nimh)
        self.assertFalse([c for c in nimh if "TERMination" in c])
        ld = core.program_commands(4, core.make_profile("x", "LD", "C"))
        self.assertIn("PROGram:CAPAcity Ch4,5000mWh", ld)
        self.assertFalse([c for c in ld if "PRECharge" in c
                          or "CURRent:CHARge" in c])

    def test_validation_blocks_unsafe_or_impossible_profiles(self):
        for profile in core.BUILTIN_PROFILES:
            self.assertEqual(core.validate_profile(profile), [],
                             profile["name"])
        too_high = core.make_profile("x", "LF", "C", charge_end_v=4.2)
        self.assertTrue(core.validate_profile(too_high))
        self.assertTrue(core.validate_profile(
            core.make_profile("x", "Li", "D", discharge_a=1.5)))
        self.assertTrue(core.validate_profile(
            core.make_profile("x", "Ni", "St")))
        self.assertTrue(core.validate_profile(
            core.make_profile("x", "Li", "C", charge_a="viel")))


class DriverTest(unittest.TestCase):
    def test_measure_all_and_padded_answers(self):
        values = ",".join(["4.183e+00", "3.510e-01", "2.048e-02",
                           "8.540e-02"] * 4)
        dev, _ = device({"MEASure:ALL? 1,2,3,4": values,
                         "STATus? Ch1": "         Empty",
                         "MEASure:IR? Ch1": "  54"})
        self.assertEqual(dev.measure_all()[3],
                         (4.183, 0.351, 0.02048, 0.0854))
        self.assertEqual(dev.status(1), "Empty")
        self.assertEqual(dev.internal_resistance(1), 54)

    def test_error_code_and_missing_answer_raise(self):
        dev, _ = device({"PROGram:TYPE Ch1,XYZ": "-224"})
        with self.assertRaises(core.S8000Error) as ctx:
            dev.send("PROGram:TYPE Ch1,XYZ")
        self.assertEqual(ctx.exception.code, -224)
        with self.assertRaises(core.S8000Error):
            dev.query("*IDN?")

    def test_start_process_sequence_and_release_on_error(self):
        state = {"transferred": False}

        def transfer(command):
            state["transferred"] = True

        answers = {"CONTrol:TRANsferChannelControlToPC Ch1,Yes": transfer,
                   "CONTrol:TRANsferChannelControlToPC? Ch1":
                       lambda c: "Transferred" if state["transferred"]
                       else "Not transferred"}
        dev, fake = device(answers)
        profile = core.make_profile("x", "Li", "C")
        dev.start_process(1, profile)
        self.assertEqual(fake.written[0],
                         "CONTrol:TRANsferChannelControlToPC Ch1,Yes")
        self.assertEqual(fake.written[2:-1],
                         core.program_commands(1, profile))
        self.assertEqual(fake.written[-1], "CONTrol:PROCess:STARt Ch1")

        answers["PROGram:TASK Ch1,C"] = "-221"
        fake.written = []
        with self.assertRaises(core.S8000Error):
            dev.start_process(1, profile)
        self.assertEqual(fake.written[-1], "CONTrol:RELEase Ch1")
        self.assertNotIn("CONTrol:PROCess:STARt Ch1", fake.written)

    def test_verify_program_detects_replaced_auto_program(self):
        wanted = core.make_profile("x", "Li", "C", charge_a=0.5)
        answers = {"PROGram:TYPE? Ch2": "2", "PROGram:TASK? Ch2": "1"}
        for param in core.applicable_params("Li", "C"):
            value = wanted[param.key]
            answers["%s? Ch2" % param.scpi] = "%d" % round(
                value * 1000 if param.unit in ("A", "V") else value)
        dev, _ = device(answers)
        self.assertEqual(dev.verify_program(2, wanted), [])
        # Simple Mode: the charger replaced 0.5 A by its own 0.35 A
        answers["PROGram:CURRent:CHARge? Ch2"] = "350"
        diffs = dev.verify_program(2, wanted)
        self.assertEqual(len(diffs), 1)
        self.assertIn("Ladestrom 0,35 statt 0,5", diffs[0])
        answers["PROGram:TASK? Ch2"] = "6"
        self.assertEqual(dev.verify_program(2, wanted),
                         ["Lagerspannung statt Laden"])


EMPTY_SLOTS = dict(("STATus? Ch%d" % s, "Empty") for s in core.SLOTS)


def program_answers(target, profile):
    """Query answers of the charger for a program (values in mA/mV)."""
    answers = {"PROGram:TYPE? %s" % target:
               "%d" % (core.TYPE_ORDER.index(profile["type"]) + 1),
               "PROGram:TASK? %s" % target:
               "%d" % (core.TASK_ORDER.index(profile["task"]) + 1)}
    for param in core.applicable_params(profile["type"], profile["task"]):
        if param.scpi is None:
            continue
        value = profile[param.key]
        if param.kind == "choice":
            value = core.CYCLE_ORDER.index(value) + 1
        elif param.unit in ("A", "V"):
            value = value * 1000
        answers["%s? %s" % (param.scpi, target)] = "%d" % round(value)
    for kind, key in (("SHORtName", "short_name"), ("LONGName", "long_name")):
        answers["PROGram:%s? %s" % (kind, target)] = core.encode_name(
            profile.get(key, ""))
    return answers


class DeviceFunctionTest(unittest.TestCase):
    """GSV, stored programs and super control (sequences tested on the
    charger 11.12.2026, FW 3.0.80)."""

    def test_names_use_symbol_codes_and_scpi_blocks(self):
        factory = "CHLI\x7f1.00A\x864.20V"
        self.assertEqual(core.decode_name(factory),
                         "CHLI\u21911.00A\u250d4.20V")
        self.assertEqual(core.encode_name(core.decode_name(factory)),
                         factory)
        # quoted strings with codes >= 0x80 are rejected with -101
        self.assertEqual(core.name_block("DILD\u21930.50A"),
                         "#210DILD\x800.50A")
        self.assertEqual(core.suggest_names(core.make_profile("x", "Li",
                                                              "C")),
                         ("CHLI\u21911.00A", "CHLI\u21911.00A\u250d4.20V"))
        self.assertTrue(core.name_errors("Kurzname", "ZU LANGER NAME", 10))
        self.assertTrue(core.name_errors("Kurzname", "\u00e4", 10))

    def test_save_program_sequence_and_read_back(self):
        program = core.make_profile("x", "LD", "D", discharge_a=0.5)
        program["short_name"], program["long_name"] = \
            core.suggest_names(program)
        program["number"] = 31
        answers = program_answers("31", program)
        answers.update(EMPTY_SLOTS)
        answers["CONTrol:PROGram:PREProcess? None"] = "Ready"
        dev, fake = device(answers)
        diffs, stored = dev.save_program(program)
        self.assertEqual(diffs, [])
        self.assertEqual(stored["long_name"], program["long_name"])
        sent = [c for c in fake.written if "?" not in c]
        self.assertEqual(sent[0], "CONTrol:PROGram:PREProcess None")
        self.assertEqual(sent[1:-2], core.stored_program_commands(program))
        self.assertEqual(sent[1:3], ["PROGram:SETUp None,31",
                                     "PROGram:SERIalno None,31"])
        self.assertEqual(sent[-2:], ["CONTrol:PROGram:SAVE None",
                                     "CONTrol:PROGram:COMPleted None"])
        self.assertIn("PROGram:LONGName None,#216DILD\x800.50A\x871.00V",
                      sent)

    def test_save_refused_when_not_ready_or_invalid(self):
        program = core.make_profile("x", "Li", "C", number=0,
                                    short_name="A", long_name="B")
        answers = dict(EMPTY_SLOTS)
        answers["CONTrol:PROGram:PREProcess? None"] = "Not ready"
        dev, fake = device(answers)
        core.PREPROCESS_WAIT_S, wait = 0.0, core.PREPROCESS_WAIT_S
        try:
            with self.assertRaises(core.S8000Error):
                dev.save_program(program)
        finally:
            core.PREPROCESS_WAIT_S = wait
        self.assertNotIn("CONTrol:PROGram:SAVE None", fake.written)
        self.assertEqual(fake.written[-1], "CONTrol:PROGram:COMPleted None")
        # 12.12.2026: setup menu open on the display -> no PREProcess
        answers["STATus? Ch4"] = "Default Setup"
        fake.written = []
        with self.assertRaises(core.S8000Error) as ctx:
            dev.save_program(program)
        self.assertIn("Schacht 4: Default Setup", str(ctx.exception))
        self.assertIn("Einstellmen\u00fc", str(ctx.exception))
        self.assertFalse([c for c in fake.written if "PREProcess" in c])
        for bad in (dict(program, task="Rp"), dict(program, number=32),
                    dict(program, long_name="")):
            self.assertTrue(core.validate_program(bad))

    def test_settings_and_super_commands(self):
        answers = dict(("%s?" % s.scpi, "0") for s in core.GSV_SWITCHES)
        answers["CONFig:ACTIvatebattery:ENABle?"] = "1"
        for slot in core.SLOTS:
            answers["CONFig:DEFAultprogram? Ch%d" % slot] = "%d" % (slot - 1)
        answers["*UPT?"] = "1D|22:13:48"
        dev, fake = device(answers)
        values = dev.read_settings()
        self.assertTrue(values["activation"])
        self.assertFalse(values["fans"])
        self.assertEqual(values["default_4"], 3)
        dev.write_setting("done_beep", True)
        dev.write_setting("screen_flash", False)
        dev.write_setting("default_2", 7)
        self.assertEqual(fake.written[-3:], [
            "CONFig:BEEPer:PROCesscompletion:ENABle ON",
            "CONFig:SCREenflash:ENABle NO", "CONFig:DEFAultprogram Ch2,7"])
        self.assertEqual(core.super_commands(4, "Li", "C",
                                             {"charge_a": 0.5,
                                              "charge_end_v": 4.1}),
                         ["SUPEr:PROGram:CURRent:CHARge Ch4,0.500A",
                          "SUPEr:PROGram:VOLTage:TERMination Ch4,4.100V"])
        with self.assertRaises(ValueError):
            core.super_commands(1, "Li", "C", {"capacity": 5000})
        self.assertEqual(core.super_params("LD", "D"), [])


class CellRunTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_cycle_log_summary_and_report(self):
        start = datetime.datetime(2026, 12, 9, 10, 0, 0)
        profile = core.make_profile("Test", "Li", "Cy")
        run = core.CellRun(2, "  A/17 ", profile, self.dir, interval=60,
                           start=start)
        trace = [(0, 3.60, 1.0, 0.0001, "CC_Charging"),
                 (30, 3.90, 1.0, 0.0300, "CC_Charging"),
                 (60, 4.20, 0.5, 2.1000, "CV_Charging"),
                 (90, 4.10, -0.5, -0.0500, "Discharging"),
                 (150, 3.00, -0.5, -1.9500, "Discharging"),
                 (210, 3.50, 1.0, 0.0400, "CC_Charging"),
                 (270, 4.20, 0.0, 1.9800, "Done")]
        written = 0
        for seconds, volt, amp, ah, status in trace:
            sample = core.Sample(start + datetime.timedelta(seconds=seconds),
                                 volt, amp, ah, ah * 3.7, 48, status)
            written += run.add(sample)
        self.assertEqual(written, 6)
        run.finish("OK (Done)", end=start + datetime.timedelta(seconds=270))

        self.assertEqual([(s.kind, round(s.mah)) for s in run.stages],
                         [("Laden", 2100), ("Entladen", 1950),
                          ("Laden", 1980)])
        self.assertTrue(run.csv_path.endswith("20261209_100000_S2_A_17.csv"))
        with open(run.csv_path, encoding="utf-8-sig") as f:
            rows = list(csv.reader(f, delimiter=";"))
        self.assertEqual(rows[0], core.CSV_HEADER)
        self.assertEqual(rows[2][2:5], ["4,200", "0,500", "2100,0"])
        with open(os.path.join(self.dir, core.SUMMARY_NAME),
                  encoding="utf-8-sig") as f:
            summary = list(csv.DictReader(f, delimiter=";"))
        self.assertEqual(summary[0]["Zell-ID"], "A/17")
        self.assertEqual(summary[0]["Ladekapazitaet_mAh"], "1980")
        self.assertEqual(summary[0]["Entladekapazitaet_mAh"], "1950")
        self.assertEqual(summary[0]["Ri_mOhm"], "48")
        self.assertEqual(summary[0]["Dauer"], "0:04:30")
        with open(run.html_path, encoding="utf-8") as f:
            report = f.read()
        self.assertIn("<polyline", report)
        self.assertIn("Entladekapazit\u00e4t", report)

    def test_empty_cell_id_gets_automatic_name(self):
        start = datetime.datetime(2026, 12, 9, 10, 0, 0)
        run = core.CellRun(4, "", core.BUILTIN_PROFILES[0], self.dir,
                           start=start)
        self.assertEqual(run.cell_id, "Zelle_20261209_100000_S4")

    def test_resume_continues_csv_after_restart(self):
        start = datetime.datetime(2026, 12, 9, 10, 0, 0)
        run = core.CellRun(1, "Z1", core.BUILTIN_PROFILES[0], self.dir,
                           interval=1, start=start)
        for seconds, ah in ((0, 0.1), (5, 0.6)):
            run.add(core.Sample(start + datetime.timedelta(seconds=seconds),
                                3.9, 1.0, ah, ah * 3.8, 40, "CC_Charging"))
        state = run.to_state()

        state["events"] = [("2026-12-09 10:00:01", "Mitschrift gestartet")]
        state["origin"] = "device"
        resumed = core.CellRun.from_state(state)
        # 12.12.2026: a second from_state dropped notes and origin
        self.assertEqual(resumed.origin, "device")
        self.assertEqual([t for _, t in resumed.events],
                         ["Mitschrift gestartet"])
        self.assertEqual(resumed.csv_path, run.csv_path)
        self.assertEqual(len(resumed.samples), 2)
        self.assertEqual(round(resumed.stages[0].mah), 600)
        resumed.add(core.Sample(start + datetime.timedelta(seconds=9), 4.2,
                                0.1, 0.9, 3.4, 40, "Done"))
        resumed.finish("OK (Done)")
        with open(run.csv_path, encoding="utf-8-sig") as f:
            rows = list(csv.reader(f, delimiter=";"))
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0], core.CSV_HEADER)


class StatusTextTest(unittest.TestCase):
    def test_status_text_and_slot_hints(self):
        self.assertEqual(core.status_text("Charging"), "l\u00e4dt")
        self.assertIn("ErrMaxCap", core.status_text("ErrMaxCap"))
        self.assertEqual(core.status_text("Unbekannt"), "Unbekannt")
        # 12.12.2026: 1.5 V cell in slot with program 03 (Li-ion 4.2 V),
        # display "Check Batt Type", STATus? = "Ready"
        hint = core.slot_hint("Ready", "WHITE", 1.576, "Li",
                              "03 CHLI\u21911.00A")
        self.assertIn("03 CHLI", hint)
        self.assertIn("1,5-V-Li-Ion", hint)
        self.assertIn("Li-Ion oder LiFePO4",
                      core.slot_hint("Ready", "WHITE", 3.9, "LD", "04"))
        self.assertEqual(core.slot_hint("Ready", "WHITE", 1.55, "LD", "04"),
                         "")
        self.assertEqual(core.slot_hint("Charging", "RED", 4.85, "Li", "03"),
                         "")
        self.assertIn("Einstellmen\u00fc",
                      core.slot_hint("Default Setup", "YELLOW", 0.0, "Li",
                                     "03"))

    def test_program_info_caches_stored_programs(self):
        answers = {"PROGram:SERIalno? Ch3": "4", "PROGram:TYPE? 4": "6",
                   "PROGram:SHORtName? 4": "CHLD\x7f1.50V",
                   "PROGram:LONGName? 4": "CHLD\x7f1.50V",
                   "PROGram:SERIalno? Ch2": "255", "PROGram:TYPE? Ch2": "2"}
        dev, fake = device(answers)
        cache = {}
        self.assertEqual(dev.program_info(3, cache),
                         (4, "LD", "04 CHLD\u21911.50V"))
        fake.written = []
        dev.program_info(3, cache)
        self.assertEqual(fake.written, ["PROGram:SERIalno? Ch3"])
        self.assertEqual(dev.program_info(2, cache),
                         (255, "Li", "tempor\u00e4r"))


class FakeCharger(object):
    """Records the commands of a RepairFlow."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        def call(*args):
            self.calls.append((name,) + args[1:])
            return [] if name == "verify_program" else None
        return call


class RepairFlowTest(unittest.TestCase):
    """Replays the states measured on the S8000 (09.12.2026)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.start = datetime.datetime(2026, 12, 9, 18, 0, 0)

    def tearDown(self):
        shutil.rmtree(self.dir)

    def flow(self, task="RpT", **values):
        profile = core.make_profile("x", "LD", task, rest_charge_min=1,
                                    rest_discharge_min=1, **values)
        run = core.CellRun(3, "AA-1", profile, self.dir, interval=1,
                           start=self.start)
        return run, core.RepairFlow(run), FakeCharger()

    def replay(self, run, flow, dev, steps):
        result = None
        for seconds, status, volt, amp, wh, process in steps:
            sample = core.Sample(
                self.start + datetime.timedelta(seconds=seconds), volt, amp,
                0.0, wh, 0, status, "", "", 0, process)
            run.add(sample)
            result = flow.step(dev, sample)
            if result:
                break
        return result

    def test_zero_volt_cell_is_woken_charged_tested_and_rated(self):
        run, flow, dev = self.flow(nominal_mwh=3300)
        act = core.ACTIVATION_STATUS
        result = self.replay(run, flow, dev, [
            (0, "Empty", 0.0, 0.0, 0.0, ""),
            (10, act, 3.30, 0.2, 0.0, ""),
            (100, act, 3.33, 0.2, 0.0, ""),
            (125, "Empty", 0.0, 0.0, 0.0, ""),
            (132, "Empty", 0.0, 0.0, 0.0, ""),
            (142, act, 3.34, 0.2, 0.0, ""),
            (240, act, 3.37, 0.2, 0.0, ""),
            (256, "Accessed", 1.37, 0.0, 0.0, ""),
            (263, "Accessed", 1.37, 0.0, 0.0, ""),
            (275, "Charging", 4.85, 0.45, 0.5, "CH_3 status: 3"),
            (900, "Charging", 4.85, 0.3, 3.8, "CH_3 status: 3"),
            (910, "Done", 1.50, 0.0, 3.9, "Completed"),
            (975, "Ready", 1.50, 0.0, 3.9, ""),
            (990, "Discharging", 1.48, -0.5, -0.5, "CH_3 status: 5"),
            (2000, "Discharging", 1.45, -0.5, -2.9, "CH_3 status: 5"),
            (2010, "Empty", 0.0, 0.0, -2.9, "CH_3 status: 14"),
            (2030, "Empty", 0.0, 0.0, -2.9, "CH_3 status: 14"),
            (2100, "Accessed", 1.30, 0.0, 0.0, ""),
            (2110, "Charging", 4.85, 0.45, 0.4, "CH_3 status: 3"),
            (2900, "Done", 1.50, 0.0, 3.8, "Completed"),
        ])
        self.assertEqual(result,
                         "OK \u2013 repariert, Kapazit\u00e4t gut (88 %)")
        names = [c[0] for c in dev.calls]
        self.assertEqual(names.count("activate"), 2)
        starts = [c[1]["task"] for c in dev.calls if c[0] == "start_process"]
        self.assertEqual(starts, ["C", "D", "C"])
        self.assertEqual((run.activations, run.rating), (2, "gut"))
        self.assertTrue(any("3.300 \u2192 3.330 V" in text
                            for _, text in run.events))

    def test_unsafe_or_missing_cell_stops_activation(self):
        act = core.ACTIVATION_STATUS
        for volt, amp, expected in ((1.6, 0.2, "zu tief entladen"),
                                    (0.0, 0.0, "keine Zelle")):
            run, flow, dev = self.flow()
            result = self.replay(run, flow, dev, [
                (0, "Empty", 0.0, 0.0, 0.0, ""),
                (10, act, volt, amp, 0.0, ""),
                (42, act, volt, amp, 0.0, "")])
            self.assertIn(expected, result)
            self.assertEqual(dev.calls[-1][0], "exit_activation")

    def test_activation_without_reported_current(self):
        # night 11.12.2026 slot 3, FW 3.0.80: 0 A shown for the whole
        # round, inner voltage rises -> cell takes charge, no abort
        act = core.ACTIVATION_STATUS
        run, flow, dev = self.flow()
        result = self.replay(run, flow, dev, [
            (0, "Empty", 0.0, 0.0, 0.0, ""),
            (2, act, 3.097, 0.0, 0.0, ""),
            (12, act, 3.116, 0.0, 0.0, ""),
            (60, act, 3.131, 0.0, 0.0, ""),
            (122, act, 3.190, 0.0, 0.0, ""),
            (125, "Empty", 0.0, 0.0, 0.0, ""),
            (132, "Accessed", 1.37, 0.0, 0.0, "")])
        self.assertIsNone(result)
        self.assertEqual(flow.phase, "charge")
        self.assertTrue(any("nicht gemeldet" in text
                            for _, text in run.events))
        # no rise of the inner voltage -> takes no charge
        run, flow, dev = self.flow()
        result = self.replay(run, flow, dev, [
            (0, "Empty", 0.0, 0.0, 0.0, ""),
            (2, act, 3.100, 0.0, 0.0, ""),
            (122, act, 3.101, 0.0, 0.0, ""),
            (125, "Empty", 0.0, 0.0, 0.0, ""),
            (132, "Empty", 0.0, 0.0, 0.0, "")])
        self.assertIn("keine Ladung", result)

    def test_error_text_hints(self):
        self.assertIn("9999 mAh", core.error_text("ErrMaxCap"))
        self.assertEqual(core.error_text("ErrFoo"), "FEHLER (ErrFoo)")

    def test_activation_current_may_start_late(self):
        # night 10.12.2026, FW 3.0.80: 0 A for the first seconds
        run, flow, dev = self.flow()
        act = core.ACTIVATION_STATUS
        result = self.replay(run, flow, dev, [
            (0, "Empty", 0.0, 0.0, 0.0, ""),
            (2, act, 3.138, 0.0, 0.0, ""),
            (10, act, 3.140, 0.0, 0.0, ""),
            (20, act, 3.230, 0.2, 0.0, ""),
            (120, act, 3.300, 0.2, 0.0, ""),
            (125, "Empty", 0.0, 0.0, 0.0, ""),
            (132, "Accessed", 1.37, 0.0, 0.0, "")])
        self.assertIsNone(result)
        self.assertEqual(flow.phase, "charge")

    def test_full_cell_skips_rest_before_discharge(self):
        # night 09.12.2026 slot 4: "Charge Done" 8 s after the start
        run, flow, dev = self.flow()
        result = self.replay(run, flow, dev, [
            (0, "Ready", 1.548, 0.0, 0.0, ""),
            (10, "Charge Done", 1.549, 0.0, 0.0, "Completed")])
        self.assertIsNone(result)
        self.assertEqual(flow.phase, "discharge")
        starts = [c[1]["task"] for c in dev.calls if c[0] == "start_process"]
        self.assertEqual(starts, ["C", "D"])

    def test_charge_only_repair_of_cell_with_output(self):
        run, flow, dev = self.flow(task="Rp")
        result = self.replay(run, flow, dev, [
            (0, "Ready", 1.31, 0.0, 0.0, ""),
            (12, "Charging", 4.85, 0.45, 0.4, "CH_1 status: 3"),
            (600, "Done", 1.50, 0.0, 3.0, "Completed")])
        self.assertEqual(result, "OK \u2013 repariert und geladen")
        self.assertNotIn("activate", [c[0] for c in dev.calls])

    def test_repair_profiles_are_pc_flows(self):
        profile = core.BUILTIN_PROFILES[-3]
        self.assertEqual(core.validate_profile(profile), [])
        with self.assertRaises(ValueError):
            core.program_commands(1, profile)
        commands = core.program_commands(
            1, core.phase_profile(profile, "D"))
        self.assertIn("PROGram:CURRent:DISCharge Ch1,0.500A", commands)
        self.assertTrue(core.validate_profile(
            dict(profile, weak_pct=90)))


def write_log(path, rows):
    """Cell log CSV: rows = (seconds, V, A, mAh, mWh, status, phase)."""
    start = datetime.datetime(2026, 12, 10, 18, 0, 0)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f, delimiter=";")
        writer.writerow(core.CSV_HEADER)
        for sec, volt, amp, mah, mwh, status, phase in rows:
            writer.writerow([
                (start + datetime.timedelta(seconds=sec)).strftime(
                    "%Y-%m-%d %H:%M:%S"), "%d" % sec,
                core.format_number(volt, 3), core.format_number(amp, 3),
                core.format_number(mah, 1), core.format_number(mwh, 1),
                "30", status, "", "", "0", "", phase])


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_compare_cut_off_cell_ignores_activation_voltage(self):
        import s8000_reports as reports
        rows = [(0, 1.55, 0.0, 0, 0, "Charge Done", "rest1")]
        rows += [(60 + i * 60, 1.45 - i * 0.01, -0.5, -8.0 * (i + 1),
                  -11.0 * (i + 1), "CC_DISCharging", "discharge")
                 for i in range(30)]
        rows += [(1900, 0.0, 0.0, 0, 0, "Empty", "rest2"),
                 (2000, 0.0, 0.0, 0, 0, "Empty", "rest2"),
                 # 0 V activation: charger reports 0 A, inner 3.1 V
                 (2100, 3.13, 0.0, 0, 0, "0V Activation", "activate")]
        path = os.path.join(self.dir, "dregin.csv")
        write_log(path, rows)
        cell = reports.analyse(path, "Dregin", 3600)
        self.assertTrue(cell["cut_off"])
        self.assertEqual(cell["rest_v"], 0.0)
        self.assertEqual(round(cell["mwh"]), 330)
        self.assertEqual(cell["idle_v"], 1.55)
        other = dict(cell, name="Hixon", cut_off=False, mwh=400.0,
                     pct=None, nominal=None)
        page = reports.compare_html([cell, other], "Test")
        self.assertIn("Dregin schaltet am Ende selbst ab", page)
        self.assertIn("<polyline", page)
        with self.assertRaises(ValueError):
            write_log(path, rows[:1])
            reports.analyse(path, "leer")

    def test_history_lists_runs_of_one_cell(self):
        import s8000_reports as reports
        start = datetime.datetime(2026, 12, 9, 10, 0, 0)
        for day, mwh in ((0, 3100), (1, 2900)):
            run = core.CellRun(3, "AA-7", core.BUILTIN_PROFILES[-2],
                               self.dir, start=start + datetime.timedelta(
                                   days=day))
            run.add(core.Sample(run.start, 1.3, -0.5, -2.0, mwh / -1000.0,
                                30, "CC_DISCharging"))
            run.finish("OK")
        summary = reports.read_summary(self.dir)
        self.assertEqual(reports.cell_ids(summary)[0][:2], ("AA-7", 2))
        page = reports.history_html("AA-7", summary)
        self.assertIn("3100 / 2900 mWh", page)
        self.assertIn("Bericht</a>", page)


class FakeDevice(object):
    """Slot states for the Worker: led/status per slot can be changed."""

    def __init__(self):
        self.led_of = dict((s, "OFF") for s in core.SLOTS)
        self.status_of = dict((s, "Empty") for s in core.SLOTS)

    def measure_all(self):
        return [(1.5, 0.45, 0.1, 0.15)] * 4

    def status(self, slot):
        return self.status_of[slot]

    def led(self, slot):
        return self.led_of[slot]

    def program_info(self, slot, cache):
        return 4, "LD", "04 CHLD\u21911.50V"

    def read_profile(self, slot):
        return core.make_profile("x", "LD", "C")

    def is_transferred(self, slot):
        return False

    def internal_resistance(self, slot):
        return 30

    def stage_time(self, slot):
        return "00:00:05"

    def cycle_count(self, slot):
        return 0

    def process_state(self, slot):
        return "CH_%d status: 0" % slot


class AutoLogTest(unittest.TestCase):
    """Runs started at the charger are logged (LED red ... green)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.dir)

    def test_device_run_is_logged_until_finished(self):
        import queue
        import Gyrfalcon_S8000 as gui
        events = queue.Queue()
        settings = {"log_dir": self.dir, "interval": 10, "auto_log": True,
                    "cell_ids": {3: "AA-9"}}
        worker = gui.Worker("COM99", events, lambda: dict(settings))
        worker.dev = dev = FakeDevice()
        dev.led_of[3], dev.status_of[3] = "RED", "Charging"
        worker._poll()
        run = worker.runs[3]
        self.assertEqual((run.origin, run.cell_id), ("device", "AA-9"))
        self.assertIn("04 CHLD", run.profile["name"])
        run.start -= datetime.timedelta(seconds=60)
        dev.led_of[3], dev.status_of[3] = "GREEN", "Charge Done"
        worker._poll()
        self.assertNotIn(3, worker.runs)
        self.assertEqual(run.result, "OK (Charge Done)")
        # no new log while the finished cell stays in the slot
        worker._poll()
        self.assertNotIn(3, worker.runs)
        kinds = [events.get_nowait()[0] for _ in range(events.qsize())]
        self.assertIn("finished", kinds)
        settings["auto_log"] = False
        dev.led_of[3] = "RED"
        worker._poll()
        self.assertNotIn(3, worker.runs)


if __name__ == "__main__":
    unittest.main()
