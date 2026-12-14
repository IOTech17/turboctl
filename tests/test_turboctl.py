# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests for the hardware-independent logic of turboctl (no root, no MSR access)."""
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load(name, filename):
    loader = importlib.machinery.SourceFileLoader(name, os.path.join(ROOT, filename))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


turboctl = load("turboctl", "turboctl")

# An i7-5700HQ as detect_cpu() reports it, with its factory limits.
I7_5700HQ = {
    "name": "Intel(R) Core(TM) i7-5700HQ CPU @ 2.70GHz",
    "model": 0x47,
    "generation": "Broadwell",
    "tested": True,
    "cores": 4,
    "tjmax": 105,
    "base_ratio": 27,
    "ratio_writable": True,
    "tcc_writable": True,
    "power_unit": 8,
    "time_unit": 1 / 1024,
}
FACTORY = {"ratios": [35, 35, 35, 35], "tcc": 103, "pl1": 47.0, "pl2": 58.75, "tau": 28.0}


class Profiles(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(turboctl, "CUSTOM_FILE", "/nonexistent/custom.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_cool_matches_the_measured_profile(self):
        # Measured on an i7-5700HQ: 85 C max with 8 threads of AVX load for 8 minutes.
        cool = turboctl.build_profiles(I7_5700HQ, FACTORY)["cool"]
        self.assertEqual(
            cool, {"ratios": [35, 34, 33, 32], "pl1": 30, "pl2": 58.75, "tau": 28.0, "tcc": 90, "turbo": True}
        )

    def test_stock_and_off_keep_factory_limits(self):
        profiles = turboctl.build_profiles(I7_5700HQ, FACTORY)
        self.assertEqual(
            profiles["stock"], {"ratios": [35] * 4, "pl1": 47, "pl2": 58.75, "tau": 28.0, "tcc": 103, "turbo": True}
        )
        self.assertFalse(profiles["off"]["turbo"])
        self.assertNotIn("custom", profiles)

    def test_cool_never_goes_below_base_or_rises(self):
        cpu = dict(I7_5700HQ, cores=8, base_ratio=30)
        factory = {"ratios": [33, 33, 32, 32, 31, 31, 31, 31], "tcc": 100, "pl1": 15.0, "pl2": 25.0, "tau": 28.0}
        cool = turboctl.build_profiles(cpu, factory)["cool"]
        self.assertEqual(cool["ratios"], [33, 32, 30, 30, 30, 30, 30, 30])
        self.assertTrue(turboctl.valid_profile(cool, cpu, factory))

    def test_every_built_profile_is_valid(self):
        for name, profile in turboctl.build_profiles(I7_5700HQ, FACTORY).items():
            with self.subTest(name):
                self.assertTrue(turboctl.valid_profile(profile, I7_5700HQ, FACTORY))

    def test_bounds(self):
        self.assertEqual(
            turboctl.bounds(I7_5700HQ, FACTORY),
            {
                "ratio": [27, 35],
                "pl1": [14, 47],
                "pl2": [14, 58.75],
                "tau": [1, 28.0],
                "tcc": [70, 105],
                "undervolt": [-100, 0],
            },
        )

    def test_invalid_profiles(self):
        good = {"turbo": True, "ratios": [35, 34, 33, 32], "pl1": 30, "pl2": 35, "tau": 5, "tcc": 90}
        bad = {
            "rising ratios": dict(good, ratios=[32, 33, 34, 35]),
            "ratio above factory": dict(good, ratios=[36, 34, 33, 32]),
            "ratio below base": dict(good, ratios=[35, 34, 33, 26]),
            "wrong core count": dict(good, ratios=[35, 34]),
            "PL1 too high": dict(good, pl1=48),
            "PL1 as bool": dict(good, pl1=True),
            "PL2 below PL1": dict(good, pl2=29),
            "PL2 too high": dict(good, pl2=58.8),
            "PL2 as bool": dict(good, pl2=True),
            "window too long": dict(good, tau=29),
            "window of zero": dict(good, tau=0),
            "no PL2": {k: v for k, v in good.items() if k != "pl2"},
            "throttle too low": dict(good, tcc=69),
            "turbo not bool": dict(good, turbo=1),
            "not a dict": [good],
        }
        self.assertTrue(turboctl.valid_profile(good, I7_5700HQ, FACTORY))
        for name, profile in bad.items():
            with self.subTest(name):
                self.assertFalse(turboctl.valid_profile(profile, I7_5700HQ, FACTORY))


    def test_custom_saved_before_pl2_keeps_the_factory_pl2(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "custom.json")
            with open(path, "w") as f:
                json.dump({"turbo": True, "ratios": [35, 34, 33, 32], "pl1": 30, "tcc": 90}, f)
            with mock.patch.object(turboctl, "CUSTOM_FILE", path):
                custom = turboctl.build_profiles(I7_5700HQ, FACTORY)["custom"]
        self.assertEqual((custom["pl1"], custom["pl2"], custom["tau"]), (30, 58.75, 28.0))


class PowerRegister(unittest.TestCase):
    # MSR 0x610 as an i7-5700HQ laptop firmware sets it: PL1 47 W over 28 s, PL2 58.75 W, locked.
    FIRMWARE = 0x804281D600DD8178

    def test_decode(self):
        self.assertEqual(
            turboctl.decode_power(self.FIRMWARE, I7_5700HQ), {"pl1": 47.0, "pl2": 58.75, "tau": 28.0}
        )

    def test_encode_keeps_the_other_bits(self):
        value = turboctl.encode_power(self.FIRMWARE, I7_5700HQ, {"pl1": 30, "pl2": 35, "tau": 5})
        self.assertEqual(turboctl.decode_power(value, I7_5700HQ), {"pl1": 30.0, "pl2": 35.0, "tau": 5.0})
        mask = 0x7FFF | 0x7F << 17 | 0x7FFF << 32
        self.assertEqual(value & ~mask, self.FIRMWARE & ~mask)

    def test_window_rounds_to_the_nearest_step(self):
        for seconds, expected in ((1, 1.0), (7, 7.0), (9, 8.0), (28, 28.0)):
            with self.subTest(seconds):
                bits = turboctl.window_bits(seconds, I7_5700HQ)
                self.assertEqual(turboctl.window_seconds(bits, I7_5700HQ), expected)

    def test_window_steps_offered_in_the_window(self):
        self.assertEqual(
            turboctl.window_steps(I7_5700HQ, FACTORY), [1, 2, 3, 4, 5, 6, 7, 8, 10, 12, 14, 16, 20, 24, 28]
        )


class LimitPolls(unittest.TestCase):
    def supplies(self, files):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root)
        for path, text in files.items():
            os.makedirs(os.path.join(root, os.path.dirname(path)), exist_ok=True)
            with open(os.path.join(root, path), "w") as f:
                f.write(text + "\n")
        return mock.patch.object(turboctl.glob, "glob", lambda _pattern: sorted(
            os.path.join(root, name) for name in os.listdir(root)))

    def polls(self, files):
        reads = []
        with self.supplies(files), mock.patch.object(turboctl, "cpu_active_limits", lambda cpu: reads.append(1) or []):
            turboctl.limits_over_second(I7_5700HQ, stop=lambda timeout: False)
        return len(reads)

    def test_ten_reads_on_mains_one_on_battery(self):
        mains = {"AC/type": "Mains", "AC/online": "1", "BAT0/type": "Battery", "BAT0/status": "Charging"}
        battery = {"AC/type": "Mains", "AC/online": "0", "BAT0/type": "Battery", "BAT0/status": "Discharging"}
        self.assertEqual(self.polls(mains), turboctl.LIMIT_POLLS)
        self.assertEqual(self.polls(battery), 1)
        self.assertEqual(self.polls({}), turboctl.LIMIT_POLLS)  # a desktop


# A Ryzen 7 H 255 as detect_amd() reports it, with SMU access, and its factory limits.
RYZEN_H255 = {
    "vendor": "amd",
    "name": "AMD Ryzen 7 H 255 w/ Radeon 780M Graphics",
    "generation": "Hawk Point",
    "tested": True,
    "cores": 8,
    "max_freq": 4900,
    "min_freq": 1500,
    "smu": object(),
    "smu_note": None,
    "tctl": True,
}
AMD_FACTORY = {"max_freq": 4900, "power": 45.0, "slow": 54.0, "fast": 65.0, "temp": 100.0}


class AmdProfiles(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(turboctl, "CUSTOM_FILE", "/nonexistent/custom.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_profiles(self):
        profiles = turboctl.build_profiles(RYZEN_H255, AMD_FACTORY)
        self.assertEqual(profiles["stock"], {"max_freq": 4900, "power": 54, "temp": 100, "turbo": True})
        self.assertEqual(profiles["cool"], {"max_freq": 4900, "power": 35, "temp": 85, "turbo": True})
        self.assertFalse(profiles["off"]["turbo"])
        for name, profile in profiles.items():
            with self.subTest(name):
                self.assertTrue(turboctl.valid_profile(profile, RYZEN_H255, AMD_FACTORY))

    def test_bounds(self):
        self.assertEqual(
            turboctl.bounds(RYZEN_H255, AMD_FACTORY),
            {"max_freq": [1500, 4900], "power": [16, 54], "temp": [60, 100]},
        )

    def test_without_smu_only_frequency(self):
        cpu = dict(RYZEN_H255, smu=None, tctl=False, smu_note="smu_unsupported")
        factory = {"max_freq": 4900}
        profiles = turboctl.build_profiles(cpu, factory)
        self.assertEqual(profiles["cool"], {"max_freq": 4900, "turbo": True})
        self.assertEqual(turboctl.fields(cpu), ["max_freq"])
        self.assertTrue(turboctl.valid_profile(profiles["cool"], cpu, factory))
        self.assertFalse(turboctl.valid_profile(dict(profiles["cool"], power=30), cpu, factory))

    def test_invalid_profiles(self):
        good = {"turbo": True, "max_freq": 4000, "power": 30, "temp": 85}
        bad = {
            "frequency not a 100 MHz step": dict(good, max_freq=4050),
            "frequency above the hardware": dict(good, max_freq=5000),
            "power too low": dict(good, power=15),
            "power too high": dict(good, power=55),
            "temperature too low": dict(good, temp=59),
            "temperature above factory": dict(good, temp=101),
            "missing field": {"turbo": True, "max_freq": 4000, "power": 30},
            "Intel field": dict(good, pl1=30),
            "power as float": dict(good, power=30.0),
        }
        self.assertTrue(turboctl.valid_profile(good, RYZEN_H255, AMD_FACTORY))
        for name, profile in bad.items():
            with self.subTest(name):
                self.assertFalse(turboctl.valid_profile(profile, RYZEN_H255, AMD_FACTORY))

    def test_start_on_battery_keeps_the_mains_limits(self):
        state = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, state)
        run_file, mains_file = os.path.join(state, "run", "factory.json"), os.path.join(state, "factory-mains.json")
        battery = {"power": 35.0, "slow": 38.0, "fast": 45.0, "temp": 100.0}
        mains = {"power": 42.0, "slow": 42.0, "fast": 45.0, "temp": 100.0}

        def start(limits, plugged):
            if os.path.exists(run_file):
                os.remove(run_file)  # /run is emptied at each start
            with mock.patch.multiple(turboctl, STATE_DIR=state, FACTORY_FILE=run_file,
                                     AMD_MAINS_FACTORY_FILE=mains_file), \
                    mock.patch.object(turboctl, "amd_limits", lambda cpu, fresh=False: dict(limits)), \
                    mock.patch.object(turboctl, "on_mains", lambda: plugged):
                # As "turboctl apply" at boot: the profiles are built before the factory limits are recorded.
                def cool():
                    return turboctl.build_profiles(RYZEN_H255, turboctl.factory_limits(RYZEN_H255))["cool"]["power"]

                before = cool()
                turboctl.record_factory_limits(RYZEN_H255)
                self.assertEqual(cool(), before)
                return before

        self.assertEqual(start(battery, False), 24)  # never started on mains yet
        self.assertEqual(start(mains, True), 27)
        self.assertEqual(start(battery, False), 27)


class Smu(unittest.TestCase):
    """The SMU mailbox, with fake SMN registers and a fake clock."""

    MESSAGE, RESPONSE, ARGS = turboctl.SMU_MP1

    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        config = os.path.join(tmp, "config")
        open(config, "w").close()
        self.event_file = os.path.join(tmp, "power-event")
        self.hung_file = os.path.join(tmp, "smu-hung")
        patcher = mock.patch.multiple(
            turboctl, MCHBAR_PCI_CONFIG=config, SMU_LOCK=os.path.join(tmp, "smu.lock"),
            POWER_EVENT_FILE=self.event_file, SMU_HUNG_FILE=self.hung_file,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.now = 1_000_000.0
        clock = mock.patch.multiple(
            turboctl.time, time=lambda: self.now, monotonic=lambda: self.now, sleep=self.sleep,
        )
        clock.start()
        self.addCleanup(clock.stop)
        self.smu = turboctl.Smu()
        if self.smu.events:
            self.smu.events.close()
        self.smu.events = None
        self.addCleanup(os.close, self.smu.fd)
        self.addCleanup(os.close, self.smu.lock)
        self.regs = {self.RESPONSE: turboctl.SMU_OK}  # idle: the previous message was answered
        self.answer = turboctl.SMU_OK
        self.sent_at = []
        self.smu.read = lambda address: self.regs.get(address, 0)
        self.smu.write = self.write

    def sleep(self, seconds):
        self.now += seconds

    def write(self, address, value):
        self.regs[address] = value
        if address == self.MESSAGE:
            self.sent_at.append(self.now)
            self.regs[self.RESPONSE] = self.answer

    def power_event(self, seconds_ago):
        open(self.event_file, "w").close()
        os.utime(self.event_file, (self.now - seconds_ago, self.now - seconds_ago))

    def test_request(self):
        self.assertEqual(self.smu.request(turboctl.SMU_MP1, 0x14, 27000)[0], turboctl.SMU_OK)
        self.assertEqual(self.regs[self.ARGS], 27000)
        self.assertEqual(self.sent_at, [self.now])

    def test_waits_after_a_power_event(self):
        """The BIOS uses the same mailbox right after a charger or battery event."""
        self.power_event(seconds_ago=3)
        start = self.now
        self.smu.request(turboctl.SMU_MP1, 0x14, 27000)
        self.assertGreaterEqual(self.sent_at[0] - start, turboctl.SMU_QUIET_SECONDS - 3)

    def test_busy_mailbox_left_alone(self):
        self.regs[self.RESPONSE] = 0  # a message, maybe the BIOS's, still unanswered
        with self.assertRaises(OSError) as raised:
            self.smu.request(turboctl.SMU_MP1, 0x14, 27000)
        self.assertEqual(raised.exception.errno, turboctl.errno.EBUSY)
        self.assertEqual(self.sent_at, [])
        self.assertNotIn(self.ARGS, self.regs)
        self.assertFalse(os.path.exists(self.hung_file))

    def test_no_answer_stops_all_requests(self):
        self.answer = 0
        with self.assertRaises(OSError) as raised:
            self.smu.request(turboctl.SMU_MP1, 0x14, 27000)
        self.assertEqual(raised.exception.errno, turboctl.errno.ETIMEDOUT)
        self.assertTrue(os.path.exists(self.hung_file))
        self.regs[self.RESPONSE] = turboctl.SMU_OK
        with self.assertRaises(OSError):
            self.smu.request(turboctl.SMU_MP1, 0x14, 27000)
        self.assertEqual(len(self.sent_at), 1)

    def test_table_reused(self):
        cached = lambda at: 27.0  # noqa: E731
        self.smu.cached_table, self.smu.cached_at = cached, self.now - 0.5
        self.smu.request = mock.Mock(side_effect=AssertionError("SMU used"))
        self.assertIs(self.smu.table(), cached)  # read less than a second ago
        self.smu.cached_at = self.now - 5
        self.power_event(seconds_ago=2)
        self.assertIs(self.smu.table(), cached)  # older, but the BIOS may be using the SMU
        with self.assertRaises(AssertionError):
            self.smu.table(fresh=True)

    def test_power_events(self):
        class Events:
            def __init__(self, messages):
                self.messages = list(messages)

            def recv(self, size):
                if not self.messages:
                    raise BlockingIOError
                return self.messages.pop(0)

        usb = b"add@/devices/usb1\0ACTION=add\0SUBSYSTEM=usb\0"
        self.smu.events = Events([usb])
        self.assertEqual(self.smu.last_power_event(), 0.0)
        self.assertEqual(self.smu.quiet_in(), 0.0)
        battery = b"change@/devices/BAT0\0ACTION=change\0SUBSYSTEM=power_supply\0POWER_SUPPLY_NAME=BAT0\0"
        self.smu.events = Events([usb, battery])
        self.smu.last_power_event()
        self.assertTrue(os.path.exists(self.event_file))
        self.assertGreater(self.smu.quiet_in(), 0)


# A Core Ultra X7 358H laptop as detect_hybrid() reports it: ratios and TCC locked, OEM PL1 of 65 W.
ULTRA_358H = {
    "name": "Intel(R) Core(TM) Ultra X7 358H",
    "model": 0xCC,
    "generation": "Panther Lake",
    "tested": True,
    "hybrid": True,
    "cores": 16,
    "max_freq": 4800,
    "core_types": [
        {"type": "p", "cpus": [0, 1, 2, 3], "max_freq": 4800},
        {"type": "e", "cpus": [4, 5, 6, 7, 8, 9, 10, 11], "max_freq": 3500},
        {"type": "lpe", "cpus": [12, 13, 14, 15], "max_freq": 3300},
    ],
    "min_freq": 1500,
    "tjmax": 100,
    "base_ratio": 37,
    "ratio_writable": False,
    "tcc_writable": False,
    "power_unit": 8,
    "time_unit": 1 / 1024,
}
HYBRID_FACTORY = {"pl1": 65.0, "pl2": 95.0, "tau": 28.0, "max_freq": 4800, "tcc": 100}
ALL_CORES = {
    "max_freq_p": 4800, "max_freq_e": 3500, "max_freq_lpe": 3300, "cores_p": 4, "cores_e": 8, "cores_lpe": 4,
}


class HybridProfiles(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(turboctl, "CUSTOM_FILE", "/nonexistent/custom.json")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_fields_without_locked_settings(self):
        self.assertEqual(turboctl.fields(ULTRA_358H), [
            "max_freq_p", "max_freq_e", "max_freq_lpe", "cores_p", "cores_e", "cores_lpe", "pl1", "pl2", "tau",
        ])
        self.assertEqual(turboctl.bounds(ULTRA_358H, HYBRID_FACTORY), {
            "max_freq_p": [1500, 4800], "max_freq_e": [1500, 3500], "max_freq_lpe": [1500, 3300],
            "cores_p": [1, 4], "cores_e": [0, 8], "cores_lpe": [0, 4],  # CPU 0 cannot go offline
            "pl1": [20, 65], "pl2": [20, 95.0], "tau": [1, 28.0],
        })

    def test_profiles(self):
        profiles = turboctl.build_profiles(ULTRA_358H, HYBRID_FACTORY)
        # Measured on that laptop: 83 C under a sustained all-core load, 98 C in 17 s at the factory limits.
        self.assertEqual(profiles["cool"], dict(ALL_CORES, pl1=35, pl2=45, tau=8, turbo=True))
        self.assertEqual(profiles["stock"], dict(ALL_CORES, pl1=65, pl2=95.0, tau=28.0, turbo=True))
        self.assertFalse(profiles["off"]["turbo"])
        for name, profile in profiles.items():
            with self.subTest(name):
                self.assertTrue(turboctl.valid_profile(profile, ULTRA_358H, HYBRID_FACTORY))

    def test_unlocked_tcc_is_offered(self):
        cpu = dict(ULTRA_358H, tcc_writable=True)
        self.assertEqual(turboctl.fields(cpu)[-1], "tcc")
        profiles = turboctl.build_profiles(cpu, HYBRID_FACTORY)
        self.assertEqual(profiles["cool"]["tcc"], 85)
        self.assertTrue(turboctl.valid_profile(profiles["cool"], cpu, HYBRID_FACTORY))

    def test_invalid_profiles(self):
        good = dict(ALL_CORES, max_freq_e=2500, cores_e=0, cores_lpe=2, pl1=35, pl2=45, tau=8, turbo=True)
        self.assertTrue(turboctl.valid_profile(good, ULTRA_358H, HYBRID_FACTORY))
        for bad in (
            dict(good, max_freq_p=3050),
            dict(good, max_freq_e=3600),  # above the E-core maximum
            dict(good, cores_p=0),
            dict(good, cores_lpe=5),
            dict(good, cores_e=2.0),
            dict(good, max_freq=3000),  # one cap for all cores, before per-type caps
            dict(good, pl1=70),
            dict(good, pl2=30),  # below PL1
            dict(good, tau=60),
            dict(good, tcc=85),  # locked on this CPU
            dict(good, ratios=[48, 47, 45, 45]),
        ):
            with self.subTest(bad):
                self.assertFalse(turboctl.valid_profile(bad, ULTRA_358H, HYBRID_FACTORY))

class CoreTypes(unittest.TestCase):
    """Core types and core switching, on a fake sysfs laid out like the Core Ultra X7 358H."""

    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root)
        self.sys = os.path.join(self.root, "sys")
        for c in range(16):
            cpu = os.path.join(self.sys, f"cpu{c}")
            os.makedirs(os.path.join(cpu, "cpufreq"))
            if c < 12:  # the LP-E cores are outside the L3
                os.makedirs(os.path.join(cpu, "cache", "index3"))
            if c:
                self.write(f"cpu{c}/online", "1")
            hardware = 4800000 if c == 0 else 4700000 if c < 4 else 3500000 if c < 12 else 3300000
            self.write(f"cpu{c}/cpufreq/cpuinfo_max_freq", str(hardware))
            self.write(f"cpu{c}/cpufreq/scaling_max_freq", str(hardware))
        self.write("online", "0-15")
        self.write("present", "0-15")
        self.write("cpu_core", "0-3")
        self.write("cpu_atom", "4-15")
        real_read, real_write = turboctl.read_text, turboctl.write_text

        def path(name):
            name = name.replace("/sys/devices/system/cpu/", self.sys + "/")
            return name.replace("/sys/devices/cpu_core/cpus", self.sys + "/cpu_core").replace(
                "/sys/devices/cpu_atom/cpus", self.sys + "/cpu_atom")

        def write_text(name, text):
            if name.endswith("/online"):  # the kernel updates the online list
                c = int(name.rsplit("/cpu", 1)[1].split("/")[0])
                online = set(turboctl.cpu_list(self.read("online")))
                online = online | {c} if text == "1" else online - {c}
                self.write("online", ",".join(map(str, sorted(online))))
            real_write(path(name), text)

        patches = [
            mock.patch.object(turboctl, "read_text", lambda name: real_read(path(name))),
            mock.patch.object(turboctl, "write_text", write_text),
            mock.patch.object(turboctl, "CORE_TYPES_FILE", os.path.join(self.root, "core-types.json")),
            mock.patch.object(turboctl, "get_turbo", lambda: True),
            mock.patch.object(turboctl.os.path, "exists", lambda name, real=os.path.exists: real(path(name))),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def write(self, name, text):
        with open(os.path.join(self.sys, name), "w") as f:
            f.write(text)

    def read(self, name):
        with open(os.path.join(self.sys, name)) as f:
            return f.read().strip()

    def test_types_are_detected_and_kept_while_cores_are_offline(self):
        self.assertEqual(turboctl.core_types(4800), ULTRA_358H["core_types"])
        self.write("online", "0-11")  # the record keeps the LP-E cores, now invisible
        self.write("cpu_atom", "4-11")
        self.assertEqual(turboctl.core_types(4800), ULTRA_358H["core_types"])

    def test_set_cores_switches_the_last_cores_of_each_type(self):
        profile = dict(ALL_CORES, max_freq_e=2500, cores_p=3, cores_e=6, cores_lpe=0)
        turboctl.set_cores(ULTRA_358H, profile)
        self.assertEqual(self.read("online"), "0,1,2,4,5,6,7,8,9")
        self.assertEqual(self.read("cpu4/cpufreq/scaling_max_freq"), "2500000")
        self.assertEqual(self.read("cpu1/cpufreq/scaling_max_freq"), "4700000")  # capped to its hardware
        values = turboctl.core_values(ULTRA_358H)
        self.assertEqual(values, dict(profile, max_freq_p=4800, max_freq_lpe=None))
        turboctl.set_cores(ULTRA_358H, ALL_CORES)
        self.assertEqual(self.read("online"), "0,1,2,3,4,5,6,7,8,9,10,11,12,13,14,15")
        self.assertEqual(self.read("cpu4/cpufreq/scaling_max_freq"), "3500000")

    def test_without_turbo_the_cap_stops_at_the_base_frequency(self):
        # A core brought online while turbo is off keeps its turbo maximum in cpuinfo_max_freq,
        # while the kernel holds it at the base frequency.
        self.write("cpu3/cpufreq/base_frequency", "3700000")
        self.write("cpu3/cpufreq/scaling_max_freq", "3700000")
        with mock.patch.object(turboctl, "get_turbo", lambda: False):
            turboctl.write_max_freq(4800, ["/sys/devices/system/cpu/cpu3/cpufreq"])
        self.assertEqual(self.read("cpu3/cpufreq/scaling_max_freq"), "3700000")


class Undervolt(unittest.TestCase):
    def test_offset_encoding(self):
        self.assertEqual(turboctl.offset_units(0), 0)
        self.assertEqual(turboctl.offset_units(-60), 0x7C3)
        for mv in range(-100, 1):
            self.assertEqual(turboctl.offset_mv(turboctl.offset_units(mv)), mv)

    def test_undervolt_writes_the_ratios_again(self):
        # A 0 mV write brings back the factory ratios; writing the same 0x1AD value is ignored.
        writes = []
        msrs = {turboctl.MSR_PLATFORM_INFO: 1 << 28, turboctl.MSR_TURBO_RATIO_LIMIT: 0x20212223}
        with mock.patch.object(turboctl, "rdmsr", lambda reg, cpu=0: msrs[reg]), \
                mock.patch.object(turboctl, "wrmsr", lambda reg, value: writes.append((reg, value))), \
                mock.patch.object(turboctl, "read_voltage_offset", lambda fd, plane: 0), \
                mock.patch.object(turboctl, "UNDERVOLT_PENDING", "/nonexistent/pending"), \
                mock.patch("os.open", return_value=-1), mock.patch("os.pwrite"), mock.patch("os.close"):
            turboctl.write_undervolt(0)
        ratio = turboctl.MSR_TURBO_RATIO_LIMIT
        self.assertEqual(writes, [(ratio, 0x20212222), (ratio, 0x20212223)])

    def test_valid_undervolt(self):
        self.assertEqual([turboctl.valid_undervolt(v) for v in (0, -100, -50)], [True] * 3)
        self.assertEqual([turboctl.valid_undervolt(v) for v in (1, -101, -50.0, True, "-50")], [False] * 5)

    def test_crash_guard(self):
        state = tempfile.mkdtemp()
        paths = {
            "STATE_DIR": state,
            "UNDERVOLT_FILE": state + "/undervolt",
            "UNDERVOLT_PENDING": state + "/pending",
            "UNDERVOLT_CRASH": state + "/crash",
        }
        boot = ["first"]
        with mock.patch.multiple(turboctl, boot_id=lambda: boot[0], **paths):
            turboctl.set_saved_undervolt(-60)
            turboctl.write_text(paths["UNDERVOLT_PENDING"], "first -60\n")
            self.assertEqual(turboctl.checked_undervolt(), -60, "same boot (resume) keeps the undervolt")

            boot[0] = "second"  # the first boot never shut down cleanly
            self.assertEqual(turboctl.checked_undervolt(), 0)
            self.assertEqual(turboctl.undervolt_crash(), "-60")
            self.assertEqual(turboctl.saved_undervolt(), 0)
            self.assertFalse(os.path.exists(paths["UNDERVOLT_PENDING"]))

            turboctl.set_saved_undervolt(-40)
            os.remove(paths["UNDERVOLT_CRASH"])
            boot[0] = "third"  # no marker: the previous boot shut down cleanly
            self.assertEqual(turboctl.checked_undervolt(), -40)
            self.assertIsNone(turboctl.undervolt_crash())


class KernelErrors(unittest.TestCase):
    def test_failure_signatures(self):
        # Lines seen when an undervolt was too deep, then lines that must not count.
        failures = [
            'sched_ext: BPF scheduler "flash" disabled (runnable task stall)',
            "WARNING: security/commoncap.c:928 at cap_bprm_creds_from_file",
            "mce: [Hardware Error]: Machine check events logged",
            "watchdog: BUG: soft lockup - CPU#3 stuck for 22s!",
        ]
        normal = [
            "msr: Write to unrecognized MSR 0x150 by turboctl",
            'sched_ext: BPF scheduler "flash" enabled',
            "filter_write: 3 callbacks suppressed",
        ]
        for line in failures:
            self.assertTrue(turboctl.KERNEL_ERROR.search(line), line)
        for line in normal:
            self.assertFalse(turboctl.KERNEL_ERROR.search(line), line)


@unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen")
@unittest.skipIf(os.environ.get("TURBOCTL_UPDATING"), "run by turboctl update on the new release")
class Update(unittest.TestCase):
    """A fake GitHub release, signed with a test key; nothing is installed."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        key = os.path.join(self.tmp, "key")
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "test", "-f", key], check=True)
        with open(key + ".pub") as f:
            public = " ".join(f.read().split()[:2])
        self.signers = os.path.join(self.tmp, "allowed_signers")
        with open(self.signers, "w") as f:
            f.write(f'{turboctl.SIGNER} namespaces="{turboctl.SIGNER}" {public}\n')
        self.key = key
        self.settings = os.path.join(self.tmp, "install.env")
        with open(self.settings, "w") as f:
            f.write("PREFIX=/usr\nNOPASSWD=1\n")
        self.installs = []
        self.games, self.sleeps = [], []  # GameMode answers, then the waits between them
        self.hold = os.path.join(self.tmp, "update-hold.d")

    def release(self, version, tamper=False):
        """Build turboctl-VERSION.tar.gz from this tree with that version, and sign it."""
        top = f"turboctl-{version}"
        tree = os.path.join(self.tmp, top)
        shutil.copytree(os.path.join(ROOT, "tests"), os.path.join(tree, "tests"))
        with open(os.path.join(ROOT, "turboctl")) as f:
            source = f.read().replace(f'__version__ = "{turboctl.__version__}"', f'__version__ = "{version}"')
        with open(os.path.join(tree, "turboctl"), "w") as f:
            f.write(source)
        archive = os.path.join(self.tmp, top + ".tar.gz")
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(tree, top)
        subprocess.run(["ssh-keygen", "-Y", "sign", "-q", "-f", self.key, "-n", turboctl.SIGNER, archive], check=True)
        if tamper:
            with open(archive, "ab") as f:
                f.write(b"\0")
        files = {top + ".tar.gz": archive, top + ".tar.gz.sig": archive + ".sig"}
        return {
            "tag_name": f"v{version}",
            "assets": [{"name": name, "browser_download_url": path} for name, path in files.items()],
        }

    def run_update(self, release):
        def fetch(url):
            if url == turboctl.LATEST_RELEASE:
                return io.BytesIO(json.dumps(release).encode())
            with open(url, "rb") as f:
                return io.BytesIO(f.read())

        real_run = subprocess.run

        def run(args, **kwargs):
            if args[:2] == ["sh", "install.sh"]:
                self.installs.append((args, kwargs["env"]["PREFIX"]))
                return subprocess.CompletedProcess(args, 0)
            return real_run(args, **kwargs)

        with mock.patch.multiple(turboctl, fetch=fetch, ALLOWED_SIGNERS=self.signers, INSTALL_FILE=self.settings,
                                 gamemode_active=lambda: self.games.pop(0) if self.games else False,
                                 UPDATE_HOLD_DIR=self.hold), \
                mock.patch.object(turboctl.subprocess, "run", run), mock.patch("builtins.print"), \
                mock.patch.object(turboctl.time, "sleep", self.sleep):
            turboctl.update()

    def sleep(self, seconds, real_sleep=time.sleep):
        # subprocess also sleeps while it waits for a script with a timeout: only the update's waits are skipped.
        if seconds == turboctl.HOLD_RETRY:
            self.sleeps.append(seconds)
        else:
            real_sleep(seconds)

    def test_installs_a_newer_signed_release(self):
        self.run_update(self.release("99.0.0"))
        self.assertEqual(self.installs, [(["sh", "install.sh", "--update"], "/usr")])

    def test_waits_for_the_game_to_end(self):
        self.games = [True, True, True]
        self.run_update(self.release("99.0.0"))
        self.assertEqual(self.sleeps, [turboctl.HOLD_RETRY] * 2)
        self.assertEqual(len(self.installs), 1)

    def hold_script(self, name, body, mode=0o755):
        os.makedirs(self.hold, exist_ok=True)
        path = os.path.join(self.hold, name)
        with open(path, "w") as f:
            f.write("#!/bin/sh\n" + body + "\n")
        os.chmod(path, mode)
        return path

    def test_waits_while_a_hold_script_says_busy(self):
        # Busy on the first two checks, then free: the count is kept in a file.
        count = os.path.join(self.tmp, "count")
        self.hold_script("10-free", "exit 0")
        self.hold_script("20-busy", f'n=$(cat {count} 2>/dev/null || echo 0)\n'
                                    f'echo $((n + 1)) > {count}\n[ "$n" -ge 2 ]')
        self.run_update(self.release("99.0.0"))
        self.assertEqual(self.sleeps, [turboctl.HOLD_RETRY])
        self.assertEqual(len(self.installs), 1)

    def test_hold_scripts_others_can_write_are_ignored(self):
        self.hold_script("busy", "exit 1", mode=0o777)
        self.hold_script("notes.txt", "exit 1", mode=0o644)  # not executable
        with mock.patch.object(turboctl, "UPDATE_HOLD_DIR", self.hold), mock.patch("builtins.print"), \
                mock.patch.object(turboctl, "gamemode_active", lambda: False):
            self.assertIsNone(turboctl.update_hold())

    def test_hold_script_timeout_is_busy(self):
        self.hold_script("slow", "sleep 5")
        with mock.patch.multiple(turboctl, UPDATE_HOLD_DIR=self.hold, HOLD_TIMEOUT=0.2,
                                 gamemode_active=lambda: False):
            self.assertIn("did not answer", turboctl.update_hold())

    def test_refuses_a_modified_archive(self):
        with self.assertRaises(SystemExit) as caught:
            self.run_update(self.release("99.0.0", tamper=True))
        self.assertIn("bad signature", str(caught.exception))
        self.assertEqual(self.installs, [])

    def test_ignores_an_older_release(self):
        self.run_update(self.release("1.0.0"))
        self.assertEqual(self.installs, [])

    def test_package_installs_are_left_to_the_package_manager(self):
        os.remove(self.settings)
        with self.assertRaises(SystemExit):
            self.run_update(self.release("99.0.0"))
        self.assertEqual(self.installs, [])


class GameMode(unittest.TestCase):
    def active(self, answers):
        """answers: the busctl output for each logged-in user, or None for an error."""
        users = "\n".join(f"{1000 + i} user{i} no active" for i in range(len(answers)))

        def run(args, **kwargs):
            if args[0] == "loginctl":
                return subprocess.CompletedProcess(args, 0, users + "\n", "")
            answer = answers[int(args[1].split("@")[0][len("--machine=user"):])]
            return subprocess.CompletedProcess(args, 1 if answer is None else 0, answer or "", "")

        with mock.patch.object(turboctl.subprocess, "run", run):
            return turboctl.gamemode_active()

    def test_client_count(self):
        self.assertFalse(self.active([]))
        self.assertFalse(self.active(["i 0\n"]))
        self.assertFalse(self.active([None]))  # GameMode not running for that user
        self.assertTrue(self.active([None, "i 1\n"]))

    def test_without_systemd(self):
        with mock.patch.object(turboctl.subprocess, "run", side_effect=FileNotFoundError):
            self.assertFalse(turboctl.gamemode_active())


class UpdateInterval(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        self.paths = {
            "STATE_DIR": tmp,
            "INSTALL_FILE": tmp + "/install.env",
            "UPDATE_INTERVAL_FILE": tmp + "/update-interval",
            "UPDATE_TIMER_DROPIN": tmp + "/timer.d/interval.conf",
            "UPDATE_PRESET": tmp + "/preset/80-turboctl-update.preset",
        }
        with open(self.paths["INSTALL_FILE"], "w") as f:
            f.write("PREFIX=/usr\n")
        self.calls = []
        run = lambda args, **kwargs: self.calls.append(args[2:])  # noqa: E731
        patchers = (mock.patch.multiple(turboctl, **self.paths), mock.patch.object(turboctl.subprocess, "run", run))
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def read(self, key):
        with open(self.paths[key]) as f:
            return f.read()

    def test_weekly_12h_then_never(self):
        self.assertEqual(turboctl.saved_update_interval(), "daily")
        turboctl.set_update_interval("weekly")
        self.assertEqual(turboctl.saved_update_interval(), "weekly")
        self.assertIn("OnCalendar=weekly", self.read("UPDATE_TIMER_DROPIN"))
        # The empty OnCalendar= also clears OnBootSec, which must come back after it.
        dropin = self.read("UPDATE_TIMER_DROPIN").splitlines()
        self.assertGreater(dropin.index("OnBootSec=5min"), dropin.index("OnCalendar="))
        self.assertEqual(self.read("UPDATE_PRESET"), "enable turboctl-update.timer\n")
        self.assertEqual(self.calls[-1], ["restart", "turboctl-update.timer"])

        turboctl.set_update_interval("12h")
        self.assertIn("OnCalendar=*-*-* 00,12:00:00", self.read("UPDATE_TIMER_DROPIN"))

        turboctl.set_update_interval("never")
        self.assertFalse(os.path.exists(self.paths["UPDATE_TIMER_DROPIN"]))
        self.assertEqual(self.read("UPDATE_PRESET"), "disable turboctl-update.timer\n")
        self.assertEqual(self.calls[-1], ["disable", "--now", "turboctl-update.timer"])

    def test_package_installs_have_no_interval(self):
        os.remove(self.paths["INSTALL_FILE"])
        self.assertIsNone(turboctl.saved_update_interval())
        with self.assertRaises(turboctl.Unsupported):
            turboctl.set_update_interval("weekly")

    def test_request_from_the_window(self):
        self.assertEqual(turboctl.handle_request(None, None, '{"update_interval": "yearly"}'),
                         "unknown update interval")
        self.assertIsNone(turboctl.handle_request(None, None, '{"update_interval": "monthly"}'))
        self.assertEqual(turboctl.saved_update_interval(), "monthly")


if __name__ == "__main__":
    unittest.main()
