"""Device catalog: bundled definitions, user files, the CDN with its cache."""
import asyncio
import json
import os
import time

import pytest

from aioebus import catalog as cat
from aioebus.catalog import (
    Catalog,
    bundled_file,
    bundled_index,
    match_cdn_file,
    resolve_bundled,
)
from aioebus.cdn import CACHE_MAX_AGE
from aioebus.scan import Identification, ScanResult


def _scan(ident, hw="0000", sw="0000", mf=0xB5):
    return ScanResult(mf, "Vaillant", ident, sw, hw, int(sw) if sw.isdigit() else None,
                      int(hw) if hw.isdigit() else None)


def run(coro):
    return asyncio.run(coro)


def test_bundled_by_ident_and_hw():
    assert resolve_bundled(_scan("V32", "9802")).file == "eloblock.json"
    hp2 = resolve_bundled(_scan("V32", "6004"))  # the heat pump behind a coupler
    assert (hp2.file, hp2.profile, hp2.model) == ("hmu.json", "V32/6004", "aroTHERM plus")
    assert resolve_bundled(_scan("HMU00", "5103")).profile is None
    assert resolve_bundled(_scan("CTLV3", "8004")).model == "VRC 720"
    assert resolve_bundled(_scan("CTLV3")).text_paths == ("vaillant/15.ctlv3.csv",)
    assert resolve_bundled(_scan("V32", "1111")) is None  # unknown HW variant
    assert resolve_bundled(_scan("UNKNOWN")) is None


def test_both_heat_pumps_share_the_full_definition():
    c = Catalog()
    run(c.load({0x08: _scan("HMU00", "5103", "0902"), 0x18: _scan("V32", "6004", "0902")}))
    reads = c.device_messages("r")
    by_zz = {zz: {m.name for m in reads if m.zz == zz} for zz in ("08", "18")}
    assert by_zz["08"] == by_zz["18"]
    assert {"EnergyGeneratedHc", "PowerConsumptionHmu", "Status01"} <= by_zz["18"]


def test_broadcasts_are_reads_of_the_broadcast_circuit():
    c = Catalog()
    run(c.load({}))
    reads, writes = c.device_messages("r"), c.device_messages("w")
    assert "Outsidetemp" in {m.name for m in reads} and all(m.zz == "fe" for m in reads)
    # setting the bus date/time shares its command with the broadcast update:
    # both are kept (a read and a write are two messages)
    assert [m.name for m in writes] == ["Vdatetime"]
    assert c.definition(0xFE).file == "broadcast.json"


def test_conditions_choose_the_variant_per_device(tmp_path):
    defs = [
        {"direction": "r1", "name": "Foo", "pbsb": "b509", "id": "0d0500",
         "conditions": ["id_sw>=200"], "fields": [{"name": "value", "type": "UCH"}]},
        {"direction": "r", "name": "Foo", "pbsb": "b509", "id": "0d0500",
         "fields": [{"name": "value", "type": "D2C"}]},
        {"direction": "r", "name": "New", "pbsb": "b509", "id": "0d0600",
         "conditions": ["id_sw>=999"], "fields": [{"name": "value", "type": "UCH"}]},
    ]
    (tmp_path / "15.test.json").write_text(json.dumps(defs), encoding="utf-8")
    c = Catalog(user_dir=tmp_path)
    run(c.load({0x15: _scan("TEST", sw="808"), 0x16: _scan("TEST", sw="100")}))
    hi = {m.name: m for m in c.messages(0x15)}
    assert hi["Foo"].fields[0].type == "UCH" and "New" not in hi and hi["Foo"].zz == "15"
    assert {m.name: m for m in c.messages(0x16)}["Foo"].fields[0].type == "D2C"
    assert c.definition(0x15).source == "user"


def test_user_file_by_ident_prefix_and_variant(tmp_path):
    for name in ("15.ctlv3.json", "08.hmu.json", "08.hmu.HW5103.json", "26.vr70.csv"):
        (tmp_path / name).write_text("[]", encoding="utf-8")
    assert cat.resolve_user_file(_scan("HMU00", "5103"), tmp_path).name == "08.hmu.HW5103.json"
    assert cat.resolve_user_file(_scan("HMU00", "9999"), tmp_path).name == "08.hmu.json"
    assert cat.resolve_user_file(_scan("VR70"), tmp_path).name == "26.vr70.csv"
    assert cat.resolve_user_file(_scan("NOPE"), tmp_path) is None


def test_user_csv_and_broken_user_file(tmp_path, caplog):
    (tmp_path / "26.vr70.csv").write_text(
        "type,circuit,level,name,comment,qq,zz,pbsb,id\n"
        "r,,,MixerTemp,,,,b509,0d0100,value,,D2C,,°C,\n", encoding="utf-8")
    (tmp_path / "27.broken.json").write_text("{not json", encoding="utf-8")
    c = Catalog(user_dir=tmp_path)
    run(c.load({0x26: _scan("VR70"), 0x27: _scan("BROKEN")}))
    assert [m.name for m in c.messages(0x26)] == ["MixerTemp"]
    assert c.messages(0x27) == [] and "27.broken.json" in caplog.text


def test_cdn_file_matches_like_ebusd():
    names = ["08.hmu.csv", "08.hmu.HW5103.csv", "15.ctlv3.csv", "15.ctlv2.csv",
             "0a.pmw.hwc.csv", "15.350.HW7102.csv", "26.vr_71.csv", "scan.csv"]
    assert match_cdn_file(names, 0x08, _scan("HMU00", "5103")) == "08.hmu.HW5103.csv"
    assert match_cdn_file(names, 0x08, _scan("HMU00", "9999")) == "08.hmu.csv"
    assert match_cdn_file(names, 0x15, _scan("CTLV3")) == "15.ctlv3.csv"
    assert match_cdn_file(names, 0x0A, _scan("PMW01")) == "0a.pmw.hwc.csv"
    assert match_cdn_file(names, 0x15, _scan("35000", "0000")) is None  # HW7102 only
    assert match_cdn_file(names, 0x18, _scan("HMU00", "5103")) is None  # other address


HDR = "type,circuit,level,name,comment,qq,zz,pbsb,id,*name,part,type,divisor/values,unit,comment\n"
VR70_CSV = HDR + "r,,,MixerTemp,,,,b509,0d0100,value,,D2C,,°C,\n!load,vr70.inc,,,\n"
VR70_INC = HDR + "r,,,PumpState,,,,b509,0d0200,value,,UCH,0=off;1=on,,\n"


class FakeCdn:
    def __init__(self, files):
        self.files, self.calls = files, []

    async def __call__(self, url):
        self.calls.append(url)
        return self.files.get(url)


def _cdn(**extra):
    base = "https://ebus.github.io/en/vaillant/"
    return FakeCdn({base: json.dumps("26.vr_70.csv\n52.vr_70.csv\nscan.csv"),
                    base + "52.vr_70.csv": VR70_CSV, base + "vr70.inc": VR70_INC, **extra})


def test_unknown_device_comes_from_the_cdn_and_is_cached(tmp_path):
    fetch = _cdn()
    c = Catalog(cache_dir=tmp_path, fetch=fetch)
    run(c.load({0x52: _scan("VR_70")}))
    assert {m.name for m in c.messages(0x52)} == {"MixerTemp", "PumpState"}  # with the include
    d = c.definition(0x52)
    # the texts of the include count too
    assert (d.source, d.file, d.text_paths) == (
        "cdn", "vaillant/52.vr_70.csv", ("vaillant/52.vr_70.csv", "vaillant/vr70.inc"))
    assert (tmp_path / "en" / "vaillant" / "52.vr_70.csv").read_text(encoding="utf-8") == VR70_CSV
    fetched = len(fetch.calls)
    c2 = Catalog(cache_dir=tmp_path, fetch=fetch)  # the next start: from the cache
    run(c2.load({0x52: _scan("VR_70")}))
    assert len(fetch.calls) == fetched
    assert {m.name for m in c2.messages(0x52)} == {"MixerTemp", "PumpState"}


def test_stale_cache_is_refreshed_and_stands_in_offline(tmp_path):
    run(Catalog(cache_dir=tmp_path, fetch=_cdn()).load({0x52: _scan("VR_70")}))
    old = time.time() - CACHE_MAX_AGE - 10
    for p in (tmp_path / "en" / "vaillant").iterdir():
        os.utime(p, (old, old))
    offline = FakeCdn({})
    c = Catalog(cache_dir=tmp_path, fetch=offline)
    run(c.load({0x52: _scan("VR_70")}))
    assert offline.calls  # tried to refresh
    assert {m.name for m in c.messages(0x52)} == {"MixerTemp", "PumpState"}  # stale copy


def test_bundled_wins_and_no_definition_means_no_messages(tmp_path):
    fetch = _cdn()
    c = Catalog(cache_dir=tmp_path, fetch=fetch)
    run(c.load({0x15: _scan("CTLV3", "8004"), 0x99: _scan("XYZ", mf=0x77)}))
    assert c.definition(0x15).source == "bundled"
    assert c.definition(0x99) is None and c.messages(0x99) == []
    assert not [u for u in fetch.calls if "ctlv3" in u]  # never fetched for a bundled one


def test_zones_and_bounds_from_the_bundled_catalog():
    c = Catalog()
    run(c.load({0x15: _scan("CTLV3", "8004", "808"), 0x08: _scan("HMU00", "5103")}))
    zones = {z.n: z for z in c.zones()}
    assert set(zones) == {1, 2, 3}
    z1 = zones[1]
    assert (z1.zz, z1.target_write.name, z1.current.name, z1.mode_read.name) == (
        "15", "Z1DayTemp", "Z1RoomTemp", "Z1OpMode")
    assert z1.mode_write.direction == "w"
    assert z1.modes == {"off": "off", "auto": "auto", "heat": "manual"}  # as the controller
    assert z1.target_bounds == (5.0, 30.0, 0.5)
    assert z1.setpoint.name == "Z1ActualRoomTempDesired" and z1.setpoint.is_polled_read
    assert (z1.veto_temp.name, z1.veto_duration.name) == ("Z1QuickVetoTemp", "Z1QuickVetoDuration")
    assert z1.veto_temp.direction == z1.veto_duration.direction == "w"
    # what the thermostat shows is polled every base interval
    assert {z1.mode_read.poll_priority, z1.target_read.poll_priority,
            z1.setpoint.poll_priority, z1.current.poll_priority,
            z1.special_read.poll_priority} == {1}
    assert z1.veto_temp is not None and c.read_twin(z1.veto_temp).poll_priority != 1  # plain r
    # what applies now: special function, away period, time program, setback mode
    assert (z1.special_read.name, z1.special_write.direction) == ("Z1SFMode", "w")
    assert z1.special_values == {"veto": "veto", "none": "auto", "ventilation": "ventilation"}
    assert (z1.holiday_start.name, z1.holiday_end.name, z1.holiday_temp.name) == (
        "Z1HolidayStartPeriod", "Z1HolidayEndPeriod", "Z1HolidayTemp")
    assert z1.timer_frames.name == "Z1Timer_Timeframes"
    assert [m.name for m in z1.timer_days] == [
        f"Z1Timer_{d}0" for d in ("Monday", "Tuesday", "Wednesday", "Thursday",
                                  "Friday", "Saturday", "Sunday")]
    assert all(m.is_read for m in (z1.holiday_start, z1.timer_frames, *z1.timer_days))
    assert (z1.holiday_start_write.name, z1.holiday_end_write.name) == (
        "Z1HolidayStartPeriod", "Z1HolidayEndPeriod")
    assert z1.holiday_start_write.is_write and z1.holiday_end_write.is_write
    assert z1.holiday_start_write.encode({"value": "04.11.2026"}).hex() == "020103000300040b1a"
    assert z1.setback_mode.name == "Hc1AutoOffMode" and z1.setback_mode.is_read
    assert zones[2].setback_mode.name == "Hc2AutoOffMode"  # zone N on circuit N
    assert z1.setback_values == {"eco": "eco", "normal": "normal"}  # Eco/Normal (manual)
    assert c.bounds(0x15, "HwcLockTime") == (0.0, 120.0, 10.0)
    assert c.bounds(0x08, "Z1DayTemp") is None


def test_answers_come_from_memory_after_load(tmp_path, monkeypatch):
    (tmp_path / "26.vr71x.json").write_text("[]", encoding="utf-8")
    c = Catalog(user_dir=tmp_path)
    run(c.load({0x15: _scan("CTLV3", "8004", "808"), 0x26: _scan("VR71X")}))

    def no_io(*_a, **_k):
        raise AssertionError("file I/O after load")

    from pathlib import Path
    monkeypatch.setattr(Path, "read_text", no_io)
    monkeypatch.setattr(Path, "glob", no_io)
    c.all_messages()
    c.device_messages("w")
    c.zones()


def test_hmu_energy_counters_decode_kwh():
    defs = {m.name: m for m in bundled_file("hmu.json")}
    energy = {n for n, m in defs.items() if n.startswith("Energy") and m.pbsb == "b516"}
    assert energy == {f"Energy{s}{u}" for s in ("Environment", "Generated", "Electric")
                      for u in ("Hc", "Hwc", "Cool")}
    assert defs["EnergyEnvironmentHc"].decode_labeled(
        "1000ffff42030000", "00000142035e35372f9f4b") == {"EnergyEnvironmentHc": 20864.622}
    reg = [(m.pbsb, m.msgid, m.direction, tuple(m.conditions or ())) for m in defs.values()]
    assert len(reg) == len(set(reg))  # no register defined twice under other names


@pytest.mark.parametrize("name", cat.bundled_files())
def test_every_bundled_file_loads(name):
    assert isinstance(bundled_file(name), tuple)


def test_user_files_are_read_again_on_each_load(tmp_path):
    dev = {0x26: _scan("VR71X")}
    c = Catalog(user_dir=tmp_path)
    run(c.load(dev))
    assert c.messages(0x26) == [] and c.definition(0x26) is None
    (tmp_path / "26.vr71x.json").write_text(
        '[{"direction": "r", "name": "Foo", "pbsb": "b509", "id": "0d0100",'
        ' "fields": [{"name": "value", "type": "UCH"}]}]', encoding="utf-8")
    run(c.load(dev))  # the next setup (e.g. after a reload)
    assert [m.name for m in c.messages(0x26)] == ["Foo"]


def test_names_from_the_cdn_never_leave_the_cache(tmp_path):
    base = "https://ebus.github.io/en/vaillant/"
    evil_csv = VR70_CSV.replace("!load,vr70.inc", "!load,../../../outside.inc")
    fetch = FakeCdn({base: json.dumps("52.vr_70.csv\n52.a/../../x.csv"),
                     base + "52.vr_70.csv": evil_csv})
    c = Catalog(cache_dir=tmp_path / "cache", fetch=fetch)
    run(c.load({0x52: _scan("VR_70")}))
    assert {m.name for m in c.messages(0x52)} == {"MixerTemp"}  # the include was refused
    assert not any(".." in u for u in fetch.calls)
    assert match_cdn_file(["52.a/b.csv"], 0x52, _scan("A/B")) is None
    assert sorted(p.name for p in tmp_path.rglob("*") if p.is_file()) == [".listing",
                                                                           "52.vr_70.csv"]


BAI = HDR + "r,,,Base,,,,b509,0d0100,value,,UCH,,,\n" \
    "[Scan_id_product='0010043897']!load,bai.a.inc,,,\n" \
    "[id_hw=7603]!load,bai.a.inc,,,\n" \
    "[id_hw=7401]!load,bai.b.inc,,,\n" \
    "!load,bai.b.inc,,,\n"
INC_A = HDR + "r,,,OnlyA,,,,b509,0d0200,value,,UCH,,,\n!load,common.inc,,,\n"
INC_B = HDR + "r,,,OnlyB,,,,b509,0d0300,value,,UCH,,,\n"
COMMON = HDR + "r,,,Common,,,,b509,0d0400,value,,UCH,,,\n"


def _bai_cdn():
    base = "https://ebus.github.io/en/vaillant/"
    return FakeCdn({base: json.dumps("08.bai.csv"), base + "08.bai.csv": BAI,
                    base + "bai.a.inc": INC_A, base + "bai.b.inc": INC_B,
                    base + "common.inc": COMMON})


def test_conditional_includes_pick_the_product_part(tmp_path):
    from aioebus.scan import Identification
    c = Catalog(cache_dir=tmp_path, fetch=_bai_cdn())
    run(c.load({0x08: _scan("BAI00", "7603")}))  # by HW, and the include's own include
    assert {m.name for m in c.messages(0x08)} == {"Base", "OnlyA", "Common"}
    c = Catalog(cache_dir=tmp_path / "b", fetch=_bai_cdn())
    ident = Identification("0010043897", "x", 2020, 1)
    run(c.load({0x08: _scan("BAI00", "1111")}, {0x08: ident}))  # by product number
    assert {m.name for m in c.messages(0x08)} == {"Base", "OnlyA", "Common"}
    c = Catalog(cache_dir=tmp_path / "c", fetch=_bai_cdn())
    run(c.load({0x08: _scan("BAI00", "1111")}))  # nothing matches: the default
    assert {m.name for m in c.messages(0x08)} == {"Base", "OnlyB"}


def test_user_csv_follows_its_includes(tmp_path):
    (tmp_path / "08.bai.csv").write_text(BAI, encoding="utf-8")
    (tmp_path / "bai.a.inc").write_text(INC_A, encoding="utf-8")
    c = Catalog(user_dir=tmp_path)
    run(c.load({0x08: _scan("BAI00", "7603")}))
    assert {m.name for m in c.messages(0x08)} == {"Base", "OnlyA"}  # common.inc absent


def test_user_file_variant_rules(tmp_path):
    for name in ("08.bai.csv", "08.bai.SW0500.HW7603.csv", "08.bai.SW0400.csv"):
        (tmp_path / name).write_text(HDR, encoding="utf-8")
    assert cat.resolve_user_file(_scan("BAI00", "7603", "0500"), tmp_path).name == (
        "08.bai.SW0500.HW7603.csv")
    assert cat.resolve_user_file(_scan("BAI00", "7603", "0600"), tmp_path).name == "08.bai.csv"


class Broken(FakeCdn):
    async def __call__(self, url):
        self.calls.append(url)
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")


def test_a_broken_cdn_answer_costs_only_its_device(tmp_path, caplog):
    c = Catalog(cache_dir=tmp_path, fetch=Broken({}))
    run(c.load({0x52: _scan("VR_70"), 0x15: _scan("CTLV3", "8004")}))
    assert c.definition(0x15).source == "bundled" and c.messages(0x15)
    assert c.definition(0x52) is None


def test_no_html_in_the_cache_and_one_listing_per_load(tmp_path):
    base = "https://ebus.github.io/en/vaillant/"
    fetch = FakeCdn({base: json.dumps("52.vr_70.csv\n53.vr_70.csv"),
                     base + "52.vr_70.csv": "<html>login</html>",
                     base + "53.vr_70.csv": VR70_CSV})
    c = Catalog(cache_dir=tmp_path, fetch=fetch)
    run(c.load({0x52: _scan("VR_70"), 0x53: _scan("VR_70")}))
    assert c.definition(0x52) is None  # a portal page is no definition
    assert not (tmp_path / "en" / "vaillant" / "52.vr_70.csv").exists()
    assert fetch.calls.count(base) == 1  # the listing once, not per device


def test_listing_is_fetched_once_per_load_without_a_cache():
    base = "https://ebus.github.io/en/vaillant/"
    fetch = FakeCdn({base: json.dumps("52.vr_70.csv\n53.vr_70.csv"),
                     base + "52.vr_70.csv": VR70_CSV, base + "53.vr_70.csv": VR70_CSV})
    run(Catalog(fetch=fetch).load({0x52: _scan("VR_70"), 0x53: _scan("VR_70")}))
    assert fetch.calls.count(base) == 1


CTL_EN = HDR + "r,,,Hc1HeatCurve,heat curve,,,b524,020002000f00,ign,,IGN:4,,,,value,,EXP,,,\n"
CTL_DE = HDR + "r,,,Hc1HeatCurve,Heizkurve,,,b524,020002000f00,ign,,IGN:4,,,,value,,EXP,,,\n"


class TextCdn(FakeCdn):
    """Serves the controller's text files; '' (not there) for French."""

    async def __call__(self, url):
        self.calls.append(url)
        if "/fr/" in url:
            return ""
        return self.files.get(url)


def test_display_texts_per_language_are_cached(tmp_path):
    files = {"https://ebus.github.io/en/vaillant/15.ctlv3.csv": CTL_EN,
             "https://ebus.github.io/de/vaillant/15.ctlv3.csv": CTL_DE}
    fetch = TextCdn(files)
    c = Catalog(cache_dir=tmp_path, fetch=fetch)
    run(c.load({0x15: _scan("CTLV3", "8004", "808")}))
    assert "vaillant/15.ctlv3.csv" in c.text_paths
    texts = run(c.load_texts(["en", "de", "fr"]))
    curve = next(m for m in texts.messages if m.name == "Hc1HeatCurve" and m.is_read)
    assert curve.tr == {"en": "heat curve", "de": "Heizkurve"}
    assert texts.languages == {"en", "de"}
    assert not texts.complete  # the broadcast texts were not reachable here
    assert all(m.tr is None for m in c.all_messages())  # the catalog's own stay clean
    before = len(fetch.calls)
    run(c.load_texts(["de"]))  # from the cache now
    assert not [u for u in fetch.calls[before:] if "15.ctlv3" in u]


def test_a_language_the_cdn_lacks_is_final():
    c = Catalog(fetch=TextCdn({}))
    run(c.load({}))
    texts = run(c.load_texts(["fr"]))
    assert texts.complete and texts.languages == frozenset()


def test_stale_texts_offline_are_not_complete(tmp_path):
    files = {"https://ebus.github.io/en/vaillant/15.ctlv3.csv": CTL_EN,
             "https://ebus.github.io/en/broadcast.csv": HDR,
             "https://ebus.github.io/en/vaillant/broadcast.csv": HDR}
    c = Catalog(cache_dir=tmp_path, fetch=TextCdn(files))
    run(c.load({0x15: _scan("CTLV3", "8004", "808")}))
    assert run(c.load_texts(["en"])).complete
    old = time.time() - CACHE_MAX_AGE - 10
    for p in (tmp_path / "en").rglob("*.csv"):
        os.utime(p, (old, old))
    c2 = Catalog(cache_dir=tmp_path, fetch=FakeCdn({}))  # offline now
    run(c2.load({0x15: _scan("CTLV3", "8004", "808")}))
    texts = run(c2.load_texts(["en"]))
    curve = next(m for m in texts.messages if m.name == "Hc1HeatCurve" and m.is_read)
    assert curve.tr == {"en": "heat curve"}  # the stale copy still names it
    assert not texts.complete  # but the next start tries again


class SlowFirst(FakeCdn):
    async def __call__(self, url):
        self.calls.append(url)
        await asyncio.sleep(0.15)  # every text file is slow
        return self.files.get(url)


def test_texts_of_one_language_are_fetched_together():
    files = {"https://ebus.github.io/en/vaillant/15.ctlv3.csv": CTL_EN}
    fetch = SlowFirst(files)
    c = Catalog(fetch=fetch)
    run(c.load({0x15: _scan("CTLV3", "8004", "808")}))

    async def timed():
        start = asyncio.get_running_loop().time()
        await c.load_texts(["en"])
        return asyncio.get_running_loop().time() - start, len(fetch.calls)

    elapsed, calls = run(timed())
    assert len(c.text_paths) >= 3 and calls == len(c.text_paths)
    assert elapsed < 0.3  # together, not 3 x 0.15 s one after another


def test_a_read_and_a_write_of_one_register_are_both_kept():
    # ebusd keys a message by its command AND its kind: the bundled heat pump has
    # a passive SetMode update and an active SetMode write with one command
    c = Catalog()
    run(c.load({0x08: _scan("HMU00", "5103")}))
    setmode = sorted(m.direction for m in c.messages(0x08) if m.name == "SetMode")
    assert setmode == ["uw", "w"]
    assert "SetMode" in {m.name for m in c.device_messages("w")}
    rows = HDR + ("r,,,Temp,,,,b509,0d0100,value,,D2C,,,\n"
                  "w,,,Temp,,,,b509,0d0100,value,,D2C,,,\n"
                  "u,,,Temp,,,,b509,0d0100,value,,D2C,,,\n")
    kinds = sorted(m.direction for m in cat.addressed(0x08, _scan("X"), cat.parse_csv(rows)))
    assert kinds == ["r", "u", "w"]


def test_the_controllers_relay_command_to_the_vr71_is_read_off_the_bus():
    # real frames from the reference bus: the controller (10) sets the VR71 relays;
    # R6 (here the diverter valve) on, unused relays FF; the write stays a write
    from aioebus.passive import MessageRegistry, decode_raw
    c = Catalog()
    run(c.load({0x26: _scan("VR_71", "5904", "0203")}))
    kinds = sorted(m.direction for m in c.messages(0x26) if m.name == "SetActorState")
    assert kinds == ["uw", "w"]
    assert "SetActorState" in {m.name for m in c.device_messages("r")}
    reg = MessageRegistry(c.messages(0x26))
    on = decode_raw(reg, "1026b5230f05ffff00000014ffffffff00000000eb0001019a00")
    off = decode_raw(reg, "1026b5230f05ffff00000000ffffffff00000000600001019a00")
    assert on is not None and off is not None and on[0].direction == "uw"
    assert on[1]["SetActorState r6"] == "on" and off[1]["SetActorState r6"] == "off"
    assert on[1]["SetActorState r3"] == "off" and on[1]["SetActorState r1"] is None
    assert "SetActorState rx" not in on[1]


def test_the_controllers_mixer_circuit_command_and_the_vr71_answer_are_read():
    # real frames: the controller sends status and flow setpoint, the VR71 answers
    # with its pump and mixer
    from aioebus.passive import MessageRegistry, decode_raw
    c = Catalog()
    run(c.load({0x26: _scan("VR_71", "5904", "0203")}))
    for name in ("Mc1Operation", "Mc2Operation"):
        assert sorted(m.direction for m in c.messages(0x26) if m.name == name) == ["uw", "w"]
    reg = MessageRegistry(c.messages(0x26))
    mc1 = decode_raw(reg, "1026b5230402000145560002011ea90000")
    mc2 = decode_raw(reg, "1026b523040201013d3800020100b700")
    assert mc1 is not None and mc1[0].direction == "uw"
    assert mc1[1] == {"Mc1Operation status": "on", "Mc1Operation flowtempdesired": 34.5,
                      "Mc1Operation pump": "on", "Mc1Operation mixer": 30}
    assert mc2 is not None and mc2[1]["Mc2Operation mixer"] == 0
    assert mc2[1]["Mc2Operation flowtempdesired"] == 30.5
    # the mixer value is a signed movement (closing below 0), no position in %
    mixer = next(f for f in mc1[0].fields if f.name == "mixer")
    assert not mixer.unit and mixer.type == "SCH"


def test_a_row_with_its_own_destination_keeps_it(tmp_path):
    # an ebusd CSV row may address a module elsewhere (08.ehp: PowerCutPreloading
    # to 25): writing it to the device's own address would set another register
    rows = HDR + ("r,,,Own,,,,b509,0d0100,value,,UCH,,,\n"
                  "w,,,PowerCutPreloading,,,25,b509,0ef400,value,,UCH,0=off;1=on,,\n")
    base = "https://ebus.github.io/en/vaillant/"
    c = Catalog(cache_dir=tmp_path, fetch=FakeCdn({base: json.dumps("08.ehp.csv"),
                                                   base + "08.ehp.csv": rows}))
    run(c.load({0x08: _scan("EHP00")}))
    by_name = {m.name: m for m in c.messages(0x08)}
    assert (by_name["Own"].zz, by_name["PowerCutPreloading"].zz) == ("08", "25")
    assert c.owner(by_name["PowerCutPreloading"]) == 0x08  # still the heat pump's
    # our own JSON files carry the address they were made from: the device's wins
    c = Catalog()
    run(c.load({0x18: _scan("V32", "6004")}))
    assert {m.zz for m in c.messages(0x18)} == {"18"}


def test_the_first_load_that_applies_wins():
    ctx = cat.context_for(_scan("BAI00", "7401"), Identification("0010043897", "x", 2020, 1))
    # product and HW both match: ebusd loads only the first, in file order
    assert cat.includes(BAI, ctx) == ["bai.a.inc"]
    # an unconditional load before the conditional ones ends the search
    first = HDR + "!load,dflt.inc,,,\n[id_hw=7401]!load,bai.b.inc,,,\n"
    assert cat.includes(first, ctx) == ["dflt.inc"]
    # every !include that applies is read, besides the one !load
    inc = HDR + "!include,x.inc,,,\n[id_hw=1]!include,y.inc,,,\n!load,z.inc,,,\n"
    assert cat.includes(inc, ctx) == ["x.inc", "z.inc"]


def test_ident_matches_like_ebusd():
    names = ["15.ui.csv", "08.bai.csv", "08.hmu.csv", "08.hmu0.csv", "52.vr_70.csv"]
    # only trailing digits are given up: UIX00 is no "ui", BAIX0 no "bai"
    assert match_cdn_file(names, 0x15, _scan("UIX00")) is None
    assert match_cdn_file(names, 0x08, _scan("BAIX0")) is None
    assert match_cdn_file(names, 0x08, _scan("BAI00")) == "08.bai.csv"
    assert match_cdn_file(names, 0x08, _scan("HMU00")) == "08.hmu0.csv"  # the longer match
    assert match_cdn_file(names, 0x52, _scan("VR_70")) == "52.vr_70.csv"
    assert match_cdn_file(["52.vr70.csv"], 0x52, _scan("VR-70")) == "52.vr70.csv"  # '-' dropped


def test_text_paths_cover_the_includes(tmp_path):
    c = Catalog(cache_dir=tmp_path, fetch=_bai_cdn())
    run(c.load({0x08: _scan("BAI00", "7603")}))
    assert c.definition(0x08).text_paths == (
        "vaillant/08.bai.csv", "vaillant/bai.a.inc", "vaillant/common.inc")


class Raising(FakeCdn):
    async def __call__(self, url):
        self.calls.append(url)
        raise RuntimeError("session closed")


def test_a_raising_fetch_counts_as_unreachable(tmp_path):
    run(Catalog(cache_dir=tmp_path, fetch=_cdn()).load({0x52: _scan("VR_70")}))
    old = time.time() - CACHE_MAX_AGE - 10
    for p in (tmp_path / "en" / "vaillant").iterdir():
        os.utime(p, (old, old))
    c = Catalog(cache_dir=tmp_path, fetch=Raising({}))
    run(c.load({0x52: _scan("VR_70")}))  # the stale copy stands in
    assert {m.name for m in c.messages(0x52)} == {"MixerTemp", "PumpState"}
    texts = run(c.load_texts(["en", "de"]))  # no language aborts the others
    assert not texts.complete and texts.messages


def test_read_twin_and_unknown_manufacturer_folder():
    c = Catalog()
    run(c.load({0x15: _scan("CTLV3", "8004", "808")}))
    write = next(m for m in c.device_messages("w") if m.name == "Z1DayTemp")
    twin = c.read_twin(write)
    assert twin is not None and twin.is_polled_read and twin.zz == "15"
    assert cat.config_folder(0x50) == "kromschroeder" and cat.config_folder(0x77) is None


def test_bundled_file_of_a_definition_key():
    index = cat.bundled_index()
    ident, entry = next((i, e) for i, e in index["devices"].items()
                        if isinstance(e, dict) and e.get("hw"))
    hw = next(iter(entry["hw"]))
    key = f"{ident}/{hw}"
    assert cat.bundled_file_of(key) == resolve_bundled(_scan(ident, hw)).file
    assert cat.bundled_file_of("hmu.json") == "hmu.json"
    assert cat.bundled_file_of("nope.json") is None
    assert cat.bundled_file_of(f"{ident}/0000") is None  # no such HW profile
    plain = next(i for i, e in index["devices"].items() if isinstance(e, str))
    assert cat.bundled_file_of(f"{plain}/1234") is None  # a device without profiles
    assert cat.bundled_file_of("NOPE/1234") is None


def test_bundled_file_of_reads_the_folder_once(monkeypatch):
    cat.bundled_file_of("hmu.json")  # warm, e.g. in an executor

    def no_scan(*_a, **_k):
        raise AssertionError("folder scanned again")

    monkeypatch.setattr(type(cat.BUNDLED_DIR), "glob", no_scan)
    assert cat.bundled_file_of("hmu.json") == "hmu.json"
    assert cat.bundled_file_of("nope.json") is None


def test_hot_water_from_the_bundled_catalog():
    c = Catalog()
    run(c.load({0x15: _scan("CTLV3", "8004", "808"), 0x08: _scan("HMU00", "5103")}))
    [water] = c.hot_water()
    assert water.zz == "15"
    assert (water.target_read.name, water.current.name, water.mode_read.name) == (
        "HwcTempDesired", "HwcStorageTemp", "HwcOpMode")
    assert water.target_write.is_write and water.mode_write.is_write
    assert water.special_write.is_write and water.special_read.is_read
    assert water.modes == {"off": "off", "auto": "auto", "manual": "day"}
    assert water.special_values == {"none": "auto", "boost": "load"}
    assert water.target_bounds == c.bounds(0x15, "HwcTempDesired")
    assert water.target_bounds is not None


def test_no_hot_water_without_a_declaration(tmp_path):
    c = Catalog()
    run(c.load({0x08: _scan("HMU00", "5103")}))
    assert c.hot_water() == []


@pytest.mark.parametrize(("ident", "same_as"), [
    ("HMUX0", "HMU00"), ("BASV3", "CTLV3"), ("BASS3", "CTLV3")])
def test_other_generations_share_the_definition(ident, same_as):
    assert resolve_bundled(_scan(ident)).file == resolve_bundled(_scan(same_as)).file


# answers on the reference bus (telegram log 21.-23.10.2026)
@pytest.mark.parametrize(("file", "name", "request_id", "answer", "value"), [
    ("hmu.json", "RunDataHeatOutput", "5402005e0d", "02015e0d1dbea545", 5.303764),
    ("hmu.json", "RunDataCondenserOutTemp", "540200b608", "0201b608ebd0e341", 28.477),
    ("hmu.json", "RunStatsDeiceHours", "540200e30b", "0201e30b6d000000", 109),
    ("hmu.json", "RunStatsDeiceStarts", "540200e40b", "0201e40b5c020000", 604),
    ("hmu.json", "RunStatsCompressorStarts", "540200c30b", "0201c30b69150100", 71017),  # no wrap
    ("hmu.json", "Currenterror", "0001", "1e01ffffffffffffffff", 286),
    ("hmu.json", "Currenterror", "0001", "ffffffffffffffffffff", None),
    ("vwzio.json", "Currenterror", "0001", "ffffffffffffffffffff", None),
    ("ctlv3.json", "SystemOperatingState", "020000004800", "010048000300", "hwc"),
    ("ctlv3.json", "GlobalSystemOff", "020000000700", "0300070000", "no"),
    ("ctlv3.json", "BivalencePointHc", "020000002300", "03002300000000c1", -8.0),
    ("ctlv3.json", "BivalencePointHwc", "020000000100", "03000100000020c1", -10.0),
    ("ctlv3.json", "AlternativePoint", "020000002200", "030022000000a8c1", -21.0),
    ("ctlv3.json", "BufferChargeOffset", "02000000a200", "0300a20000002041", 10.0),
])
def test_registers_decode_as_on_the_reference_bus(file, name, request_id, answer, value):
    msg = next(m for m in bundled_file(file) if m.name == name and m.is_read)
    assert msg.msgid == request_id
    decoded = [v for k, v in msg.decode(b"", answer).items()]
    assert len(decoded) == 1
    assert decoded[0] == (pytest.approx(value, abs=0.001) if isinstance(value, float) else value)


def test_a_heat_pump_reads_heat_and_power_together():
    defs = {m.name: m for m in bundled_file("hmu.json") if m.is_read}
    assert defs["RunDataHeatOutput"].poll_priority == defs["PowerConsumptionHmu"].poll_priority == 1
    assert defs["RunDataHeatOutput"].fields[-1].unit == defs["PowerConsumptionHmu"].fields[-1].unit


def test_the_buffer_charge_offset_is_written_like_the_other_b524_settings():
    # every b524 setting of the controller reads with 02 00 and writes with
    # 02 01 before the same register (the cylinder's offset, the zones' day
    # temperature, ...): the buffer's offset follows that, value as EXP
    msgs = [m for m in bundled_file("ctlv3.json") if m.name == "BufferChargeOffset"]
    read = next(m for m in msgs if m.is_read)
    write = next(m for m in msgs if not m.is_read)
    assert (read.msgid, write.msgid) == ("02000000a200", "02010000a200")
    assert write.encode({"value": 5.0}).hex() == "02010000a2000000a040"
    pairs = {}
    for m in bundled_file("ctlv3.json"):
        if m.pbsb == "b524":
            pairs.setdefault(m.name, {})["r" if m.is_read else "w"] = m.msgid
    for name, ids in pairs.items():
        if "w" in ids and "r" in ids:
            assert ids["w"] == "0201" + ids["r"][4:], name


def test_undecided_variants_of_different_layout_are_not_guessed(tmp_path):
    # two variants hang on a register value not known at load: a wrong pick
    # would decode wrong values
    defs = [
        {"direction": "r", "name": "Foo", "pbsb": "b509", "id": "0d0500",
         "conditions": ["Mode=1"], "fields": [{"name": "value", "type": "UCH"}]},
        {"direction": "r", "name": "Foo", "pbsb": "b509", "id": "0d0500",
         "conditions": ["Mode=2"], "fields": [{"name": "value", "type": "D2C"}]},
        {"direction": "r", "name": "Bar", "pbsb": "b509", "id": "0d0600",
         "conditions": ["Mode=1"], "fields": [{"name": "value", "type": "UCH"}]},
        {"direction": "r", "name": "Bar", "pbsb": "b509", "id": "0d0600",
         "conditions": ["Mode=2"], "fields": [{"name": "value", "type": "UCH"}]},
        {"direction": "r", "name": "Baz", "pbsb": "b509", "id": "0d0700",
         "conditions": ["Mode=1"], "fields": [{"name": "value", "type": "UCH"}]},
        {"direction": "r", "name": "Baz", "pbsb": "b509", "id": "0d0700",
         "fields": [{"name": "value", "type": "D2C"}]},
    ]
    (tmp_path / "15.test.json").write_text(json.dumps(defs), encoding="utf-8")
    c = Catalog(user_dir=tmp_path)
    run(c.load({0x15: _scan("TEST", sw="808")}))
    got = {m.name: m.fields[0].type for m in c.messages(0x15)}
    assert "Foo" not in got  # different layouts: no guess
    assert got["Bar"] == "UCH"  # same layout either way
    assert got["Baz"] == "D2C"  # the unconditional base


def test_a_file_gone_from_the_cdn_leaves_the_old_copy_as_no_current_state(tmp_path):
    from aioebus.cdn import CdnFiles
    rel = "vaillant/52.vr_70.csv"
    run(CdnFiles(cache_dir=tmp_path, fetch=FakeCdn({f"https://ebus.github.io/en/{rel}": VR70_CSV}),
                 lang="en").text(rel))
    old = time.time() - CACHE_MAX_AGE - 10
    path = tmp_path / "en" / rel
    os.utime(path, (old, old))

    class Gone(FakeCdn):
        async def __call__(self, url):
            return ""

    text, current = run(CdnFiles(cache_dir=tmp_path, fetch=Gone({}), lang="en").text_state(rel))
    assert text == VR70_CSV and current is False


# register names and value tables as the CDN files carry them (own minimal rows)
VRC700_CSV = HDR + (
    "r,,,HwcOpMode,,,,b524,02000300,,,UCH,0=off;1=auto;2=day,,\n"
    "w,,,HwcOpMode,,,,b524,02010300,,,UCH,0=off;1=auto;2=day,,\n"
    "r,,,HwcTempDesired,,,,b524,02000400,,,EXP,,°C,\n"
    "w,,,HwcTempDesired,,,,b524,02010400,,,EXP,,°C,\n"
    "r,,,HwcStorageTemp,,,,b524,02000f00,,,EXP,,°C,\n"
    "r,,,Z1OpMode,,,,b524,02000301,,,UIN,0=off;1=auto;2=manual,,\n"
    "w,,,Z1OpMode,,,,b524,02010301,,,UIN,0=off;1=auto;2=manual,,\n"
    "r,,,Z1DayTemp,,,,b524,02001401,,,EXP,,°C,\n"
    "w,,,Z1DayTemp,,,,b524,02011401,,,EXP,,°C,\n"
    "r,,,Z1RoomTemp,,,,b524,02002801,,,EXP,,°C,\n")
VRC470_CSV = HDR + (
    "r,,,HwcOPMode,,,,b509,0d4200,value,,UCH,0=off;1=on;2=auto;5=load,,\n"
    "r,,,HwcTempDesired,,,,b509,0d4100,value,,D1C,,°C,\n"
    "w,,,HwcTempDesired,,,,b509,0e4100,value,,D1C,,°C,\n"
    "r,,,DisplayedHwcStorageTemp,,,,b509,0d9e00,value,,D1C,,°C,\n")
EHP_HWC_CSV = HDR + (
    "r,,,OperatingMode,,,,b509,0d0100,value,,UCH,0=disabled;1=on;2=off;3=auto,,\n"
    "w,,,OperatingMode,,,,b509,0e0100,value,,UCH,0=disabled;1=on;2=off;3=auto,,\n"
    "r,,,StorageTempDesiredStart,,,,b509,0d0200,value,,D2C,,°C,\n"
    "w,,install,StorageTempDesiredStart,,,,b509,0e0200,value,,D2C,,°C,\n")
EHP_CSV = HDR + (
    "r,,,HwcTemp,,,,b509,0d1600,temp,,D2C,,°C,\n"
    "u,,,HwcTemp,,,,b509,0d1600,ign,,IGN:2,,,\n")


VRC470_HC_CSV = HDR + (
    "r,,,Hc1OPMode,,,,b509,0d2f00,value,,UCH,2=auto;3=on;4=night;5=summer,,\n"
    "w,,,Hc1OPMode,,,,b509,0e2f00,value,,UCH,2=auto;3=on;4=night;5=summer,,\n"
    "r,,,Hc1DayTemp,,,,b509,0d2700,value,,D1C,,°C,\n"
    "w,,,Hc1DayTemp,,,,b509,0e2700,value,,D1C,,°C,\n"
    "r,,,DisplayedRoomTemp,,,,b509,0d8000,value,,D2C,,°C,\n"
    "r,,,DisplayedHc1RoomTempDesired,,,,b509,0d9600,value,,D1C,,°C,\n"
    "r,,,Hc1SFMode,,,,b509,0d5d00,value,,UCH,0=none;6=quickveto;7=onetimeventilation,,\n"
    "r,,,Hc1HolidayStartPeriod,,,,b509,0d1100,value,,HDA:3,,,\n"
    "w,,,Hc1HolidayStartPeriod,,,,b509,0e1100,value,,HDA:3,,,\n"
    "r,,,Hc1HolidayEndPeriod,,,,b509,0d1200,value,,HDA:3,,,\n"
    "w,,,Hc1HolidayEndPeriod,,,,b509,0e1200,value,,HDA:3,,,\n"
    "r,,,Hc1HolidayRoomTemp,,,,b509,0d4000,value,,D1C,,°C,\n"
    "r,,,Hc2OPMode,,,,b509,0d1b00,value,,UCH,2=auto;3=on;4=night;5=summer,,\n")
VRC430_CSV = HDR + (
    "r,,,Hc1OPMode,,,,b509,0d2f00,value,,UCH,0=off;1=manual;2=auto,,\n"
    "w,,,Hc1OPMode,,,,b509,0e2f00,value,,UCH,0=off;1=manual;2=auto,,\n"
    "r,,,Hc1ManualOPRoomTempDesired,,,,b509,0d3200,value,,D1C,,°C,\n"
    "w,,,Hc1ManualOPRoomTempDesired,,,,b509,0e3200,value,,D1C,,°C,\n"
    "r,,,DisplayedRoomTemp,,,,b509,0d8000,value,,D2C,,°C,\n"
    "r,,,DisplayedHc1RoomTempDesired,,,,b509,0d9600,value,,D1C,,°C,\n")


def _controller_cdn(**files):
    base = "https://ebus.github.io/en/vaillant/"
    return FakeCdn({base: json.dumps("\n".join(files)),
                    **{base + name: text for name, text in files.items()}})


def test_hot_water_and_zones_of_a_vrc700_from_the_cdn(tmp_path):
    c = Catalog(cache_dir=tmp_path, fetch=_controller_cdn(**{"15.700.csv": VRC700_CSV}))
    run(c.load({0x15: _scan("70000")}))
    assert c.definition(0x15).file == "vaillant/15.700.csv"
    [water] = c.hot_water()  # shares the VRC 720's declaration
    assert (water.target_read.name, water.current.name, water.mode_read.name) == (
        "HwcTempDesired", "HwcStorageTemp", "HwcOpMode")
    assert water.target_write.is_write and water.mode_write.is_write
    assert water.modes == {"off": "off", "auto": "auto", "manual": "day"}
    assert water.target_bounds == (35.0, 70.0, 1.0)  # no number_bounds for CDN files
    [zone] = c.zones()
    assert (zone.n, zone.target_write.name, zone.current.name) == (1, "Z1DayTemp", "Z1RoomTemp")


def test_hot_water_of_a_vrc470_has_a_read_only_mode(tmp_path):
    c = Catalog(cache_dir=tmp_path, fetch=_controller_cdn(**{"15.470.csv": VRC470_CSV}))
    run(c.load({0x15: _scan("47000")}))
    [water] = c.hot_water()
    assert water.current.name == "DisplayedHwcStorageTemp"
    assert water.target_write.is_write
    assert water.mode_read.name == "HwcOPMode" and water.mode_write is None
    assert water.modes == {"off": "off", "auto": "auto", "manual": "on"}
    assert water.special_read is None and water.target_bounds is None


def test_hot_water_of_a_geotherm_reads_the_cylinder_on_the_heat_pump(tmp_path):
    fetch = _controller_cdn(**{"08.ehp.csv": EHP_CSV, "25.ehp.hwc.csv": EHP_HWC_CSV})
    c = Catalog(cache_dir=tmp_path, fetch=fetch)
    run(c.load({0x08: _scan("EHP00"), 0x25: _scan("EHP00")}))
    [water] = c.hot_water()
    assert water.zz == "25"
    assert water.current.name == "HwcTemp" and water.current.zz.lower() == "08"
    assert not water.current.is_passive
    assert water.target_read.name == "StorageTempDesiredStart"
    assert water.target_write is None  # installer level, shown only
    assert water.mode_write.is_write
    assert water.modes == {"off": "off", "auto": "auto", "manual": "on"}


def test_geotherm_hot_water_without_the_heat_pump_has_no_temperature(tmp_path):
    c = Catalog(cache_dir=tmp_path, fetch=_controller_cdn(**{"25.ehp.hwc.csv": EHP_HWC_CSV}))
    run(c.load({0x25: _scan("EHP00")}))
    [water] = c.hot_water()
    assert water.current is None and water.mode_read is not None


def test_shared_declarations_name_an_existing_entry():
    index = bundled_index()
    for section in ("climate", "hot_water"):
        for key, entry in index[section].items():
            if isinstance(entry, str) and not key.startswith("_"):
                assert isinstance(index[section].get(entry), dict), (section, key)


def test_zone_of_a_vrc470(tmp_path):
    c = Catalog(cache_dir=tmp_path, fetch=_controller_cdn(**{"15.470.csv": VRC470_HC_CSV}))
    run(c.load({0x15: _scan("47000")}))
    [zone] = c.zones()  # the second circuit has no setpoint of its own: no zone
    assert (zone.zz, zone.n) == ("15", 1)
    assert zone.target_write.name == "Hc1DayTemp" and zone.target_write.is_write
    assert zone.current.name == "DisplayedRoomTemp"  # the controller's own sensor
    assert zone.setpoint.name == "DisplayedHc1RoomTempDesired"
    assert zone.mode_write.name == "Hc1OPMode"
    assert zone.modes == {"off": "summer", "auto": "auto", "heat": "on"}
    assert zone.special_read.name == "Hc1SFMode" and zone.special_write is None
    assert zone.special_values == {"none": "none", "ventilation": "onetimeventilation",
                                   "veto": "quickveto"}
    assert zone.veto_temp is None and zone.veto_duration is None
    assert zone.holiday_start_write.is_write and zone.holiday_end_write.is_write
    assert zone.holiday_temp.name == "Hc1HolidayRoomTemp"
    assert not zone.target_manual_only


def test_zone_of_a_vrc430_sets_manual_heating_only(tmp_path):
    c = Catalog(cache_dir=tmp_path, fetch=_controller_cdn(**{"15.430.csv": VRC430_CSV}))
    run(c.load({0x15: _scan("43000")}))
    [zone] = c.zones()
    assert zone.target_write.name == "Hc1ManualOPRoomTempDesired"
    assert zone.target_manual_only
    assert zone.modes == {"off": "off", "auto": "auto", "heat": "manual"}
    assert zone.current.name == "DisplayedRoomTemp"
    assert zone.special_read is None and zone.holiday_start is None
