"""Confirmed Weishaupt WEM-SG / WTC-GW CAPI parameter catalog."""
from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any, NoReturn


class _FrozenDict(dict[str, Any]):
    """Immutable dict subclass that remains natively JSON-serializable."""

    def _immutable(self, *args: Any, **kwargs: Any) -> NoReturn:
        raise TypeError("PLANT_MASTER_DATA is immutable")

    __setitem__ = _immutable
    __delitem__ = _immutable
    clear = _immutable
    pop = _immutable
    popitem = _immutable
    setdefault = _immutable
    update = _immutable

    def __ior__(self, other: Any) -> NoReturn:
        self._immutable()


def _freeze(obj: Any) -> Any:
    if isinstance(obj, dict):
        return _FrozenDict({k: _freeze(v) for k, v in obj.items()})
    if isinstance(obj, list):
        return tuple(_freeze(v) for v in obj)
    return obj


PLANT_MASTER_DATA: dict[str, Any] = _freeze(
    {
        "model": "Weishaupt WTC-GW 15-B (Ausführung W)",
        "serial_number": "00000000",
        "manufacture_year": "2022",
        "topology": (
            "Weishaupt WTC-GW 15-B • Hydraulische Weiche • HK1-Pumpe: Grundfos UPM3 AUTO "
            "(Stufe PP1 / Heizkörper+I, autark) • 4 Ebenen (Keller–DG, ~10m Wassersäule, Automatikentlüfter DG)"
        ),
        "last_maintenance": {
            "date": "01.01.2026",
            "operating_hours": "10.000 h",
            "starts": "12.000 Starts",
            "kit": "Weishaupt Wartungsset WTC-G 15-B (48301100422)",
            "kit_article": "48301100422",
            "work_performed": (
                "SCOT-Ionisationselektrode, Zündelektrode & Dichtungen neu, "
                "Wärmetauscher & Schlamm-/Luftabscheider gespült"
            ),
            "summary": (
                "01.01.2026 bei 10.000 h / 12.000 Starts "
                "(Weishaupt Wartungsset WTC-G 15-B 48301100422 verbaut: "
                "SCOT-Ionisationselektrode, Zündelektrode & Dichtungen neu, "
                "Wärmetauscher & Schlamm-/Luftabscheider gespült)"
            ),
        },
        "maintenance_protocol": {
            "date": "01.01.2026",
            "water_quality": {
                "label": "Heizwasserqualität (VDI 2035 / AlSi-Vorgabe <100 µS/cm)",
                "before": "180 µS/cm (pH 7.5)",
                "after": "10 µS/cm",
                "status": "salzarm, korrosionssicher",
                "summary": (
                    "Aufbereitet über VE-Patrone von 180 µS/cm (pH 7.5) "
                    "auf 10 µS/cm (salzarm, korrosionssicher)"
                ),
            },
            "gas_pressure": {
                "label": "Gaseingangsdruck",
                "value": "25.0 mbar",
                "status": "Gasarmatur dicht, i.O.",
                "summary": "25.0 mbar (Gasarmatur dicht, i.O.)",
            },
            "anode_test": {
                "label": "Warmwasserspeicher Anodentest",
                "value": "> 0.3 mA",
                "status": "Schutzanode i.O.",
                "summary": "> 0.3 mA (Schutzanode i.O.)",
            },
        },
    }
)


@dataclass(frozen=True)
class CapiParameter:
    """Metadata for a single Weishaupt CanApiJson parameter."""

    key: str
    name: str
    mi: int
    mx: int
    ox: int
    os: int
    vs: int
    signed: bool = False
    scale: float = 1.0
    unit: str = ""
    writable: bool = False
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None
    group: str = "sg"

    @property
    def address_tuple(self) -> tuple[int, int, int, int]:
        return (self.mi, self.mx, self.ox, self.os)

    @property
    def mi_hex(self) -> str:
        return f"{self.mi:02x}"

    @property
    def mx_hex(self) -> str:
        return f"{self.mx:02x}"

    @property
    def ox_hex(self) -> str:
        return f"{self.ox:04x}"

    @property
    def os_hex(self) -> str:
        return f"{self.os:02x}"

    @property
    def vs_hex(self) -> str:
        return f"{self.vs:04x}"


SYSTEMBETRIEBSART_MAP: dict[int, str] = {
    1: "Standby",
    2: "Sommer",
    3: "Automatik",
}

BETRIEBSART_VORGABE_MAP: dict[int, str] = {
    1: "Standby",
    2: "Zeitprogramm 1",
    3: "Zeitprogramm 2",
    4: "Zeitprogramm 3",
    5: "Sommer",
    6: "Komfort",
    7: "Normal",
    8: "Absenk",
}

MODE_NAME_TO_CODE: dict[str, int] = {
    "standby": 1,
    "auto": 2,
    "zeitprogramm_1": 2,
    "zeitprogramm_2": 3,
    "zeitprogramm_3": 4,
    "sommer": 5,
    "summer": 5,
    "komfort": 6,
    "comfort": 6,
    "normal": 7,
    "absenk": 8,
    "eco": 8,
}

CODE_TO_MODE_SLUG: dict[int, str] = {
    1: "standby",
    2: "auto",
    3: "auto",
    4: "auto",
    5: "sommer",
    6: "komfort",
    7: "normal",
    8: "eco",
}

BETRIEBSART_AKTUELL_MAP: dict[int, str] = {
    1: "System Standby",
    2: "System Sommer",
    3: "Estrich: Funktionsheizen",
    4: "Estrich: Belegreifheizen",
    5: "Urlaub",
    6: "Zeitprogramm 1",
    7: "Zeitprogramm 2",
    8: "Zeitprogramm 3",
    9: "Sommer",
    10: "Absenk",
    11: "Normal",
    12: "Komfort",
    13: "Standby",
}

VORGABE_TO_AKTUELL: dict[int, int] = {
    1: 13,  # Standby
    2: 6,   # Zeitprogramm 1
    3: 7,   # Zeitprogramm 2
    4: 8,   # Zeitprogramm 3
    5: 9,   # Sommer
    6: 12,  # Komfort
    7: 11,  # Normal
    8: 10,  # Absenk
}

STATUS_HK_MAP: dict[int, str] = {
    1: "Raumfrostschutz",
    2: "Anlagenfrostschutz",
    16: "Eingang H1: Sonder",
    17: "Eingang H1: Komfort",
    18: "Eingang H1: Normal",
    19: "Eingang H1: Absenk",
    20: "Eingang H1: Standby",
    21: "Eingang H1: Not-Aus",
    24: "Party",
    32: "Optimierung",
    33: "Niveauanhebung Außentemperatur",
    48: "ext. Notabnahme",
    49: "ext. Überangebot",
    50: "ext. Heizvorgabe",
    51: "Warmwasservorrang",
    64: "Sommerbetrieb witterungsgeführt",
    65: "Heizgrenze Raum",
    66: "Heizgrenze VL",
    67: "Raumthermostat",
    80: "Komfort",
    81: "Normal",
    82: "Absenken",
    83: "Frost",
    84: "Frostschutz aktiv",
}

STATUS_WW_MAP: dict[int, str] = {
    0: "Standby: inaktiv",
    1: "Zeitprogramm – Normal",
    2: "Zeitprogramm – Absenk",
    3: "Warmwasserladung aktiv",
    4: "Service",
    5: "Übertemperatur Alternativenergie",
    6: "Überschuss Alternativenergie",
    7: "Akzeptanz WW Alternativenergie",
    8: "Frostschutz",
    9: "Standby durch Systemprogrammschalter",
}

BETRIEBSPHASE_WTC_MAP: dict[int, str] = {
    0: "Normalbetrieb",
    10: "Pumpennachlauf",
    15: "Brennertaktsperre Heizen",
    20: "Sperre Mindestheizleistung",
    24: "Adaption Gasstellglied läuft",
    25: "Verzögerter Heizbetrieb",
    30: "Softstart Warmwasser",
    35: "Abregelfunktion Fernsteuerung",
    40: "Spreizung Vorlauf/Abgas",
    45: "Spreizung Vorlauf/Rücklauf",
    50: "Abregelfunktion Abgastemperatur",
    55: "Abschaltung Fernsteuerung",
    60: "Abschaltung Mindestumlauf",
    70: "SCOT Kalibration läuft",
}

BETRIEBSPHASE_BRENNER_MAP: dict[int, str] = {
    0: "Brenner aus",
    1: "Vorbelüftung",
    2: "Brenner ein: Steuerbetrieb",
    3: "Brenner ein: Regelbetrieb",
    4: "Nachbelüftung",
}

PARAMETERS: tuple[CapiParameter, ...] = (
    # --- Systemgerät (MI=0x01, MX=0x00) ---
    CapiParameter(
        key="sg_systembetriebsart",
        name="Systembetriebsart",
        mi=0x01,
        mx=0x00,
        ox=0x261E,
        os=0x00,
        vs=1,
        writable=True,
        min_value=1,
        max_value=3,
        step=1,
        group="sg",
    ),
    CapiParameter(
        key="sg_aussentemperatur",
        name="Außentemperatur",
        mi=0x01,
        mx=0x00,
        ox=0x26B1,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="sg",
    ),
    CapiParameter(
        key="sg_waermeanforderung_hz",
        name="Wärmeanforderung Heizung",
        mi=0x01,
        mx=0x00,
        ox=0x259C,
        os=0x01,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="sg",
    ),
    CapiParameter(
        key="sg_waermeanforderung_ww",
        name="Wärmeanforderung Warmwasser",
        mi=0x01,
        mx=0x00,
        ox=0x259D,
        os=0x01,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="sg",
    ),
    CapiParameter(
        key="sg_fehlerblock",
        name="CANopen Fehlerblock",
        mi=0x01,
        mx=0x00,
        ox=0x263F,
        os=0x00,
        vs=8,
        group="sg",
    ),
    # --- Heizkreis 1 (MI=0x02, MX=0x00) ---
    CapiParameter(
        key="hk1_betriebsart_vorgabe",
        name="Betriebsart HK1 Vorgabe",
        mi=0x02,
        mx=0x00,
        ox=0x2533,
        os=0x02,
        vs=1,
        writable=True,
        min_value=1,
        max_value=8,
        step=1,
        group="hk1",
    ),
    CapiParameter(
        key="hk1_betriebsart_aktuell",
        name="Betriebsart HK1 aktuell",
        mi=0x02,
        mx=0x00,
        ox=0x257E,
        os=0x04,
        vs=1,
        group="hk1",
    ),
    CapiParameter(
        key="hk1_status",
        name="Status HK1",
        mi=0x02,
        mx=0x00,
        ox=0x257E,
        os=0x05,
        vs=1,
        group="hk1",
    ),
    CapiParameter(
        key="hk1_sowi_umschaltung",
        name="So/Wi Umschaltung HK1",
        mi=0x02,
        mx=0x00,
        ox=0x2582,
        os=0x02,
        vs=1,
        group="hk1",
    ),
    CapiParameter(
        key="hk1_raumsoll_komfort",
        name="Raumsolltemperatur Komfort HK1",
        mi=0x02,
        mx=0x00,
        ox=0x253B,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        writable=True,
        min_value=16.0,
        max_value=25.0,
        step=0.5,
        group="hk1",
    ),
    CapiParameter(
        key="hk1_raumsoll_normal",
        name="Raumsolltemperatur Normal HK1",
        mi=0x02,
        mx=0x00,
        ox=0x253A,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        writable=True,
        min_value=16.0,
        max_value=25.0,
        step=0.5,
        group="hk1",
    ),
    CapiParameter(
        key="hk1_raumsoll_absenk",
        name="Raumsolltemperatur Absenk HK1",
        mi=0x02,
        mx=0x00,
        ox=0x2539,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        writable=True,
        min_value=16.0,
        max_value=25.0,
        step=0.5,
        group="hk1",
    ),
    CapiParameter(
        key="hk1_raumsoll_aktuell",
        name="Raumsolltemperatur aktuell HK1",
        mi=0x02,
        mx=0x00,
        ox=0x2558,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="hk1",
    ),
    CapiParameter(
        key="hk1_vorlaufsoll_komfort",
        name="Auslegungsvorlauf Komfort HK1",
        mi=0x02,
        mx=0x00,
        ox=0x256B,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        writable=True,
        min_value=25.0,
        max_value=75.0,
        step=0.5,
        group="hk1",
    ),
    CapiParameter(
        key="hk1_vorlaufsoll_normal",
        name="Auslegungsvorlauf Normal HK1",
        mi=0x02,
        mx=0x00,
        ox=0x256A,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        writable=True,
        min_value=25.0,
        max_value=75.0,
        step=0.5,
        group="hk1",
    ),
    CapiParameter(
        key="hk1_vorlaufsoll_absenk",
        name="Auslegungsvorlauf Absenk HK1",
        mi=0x02,
        mx=0x00,
        ox=0x2569,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        writable=True,
        min_value=25.0,
        max_value=75.0,
        step=0.5,
        group="hk1",
    ),
    CapiParameter(
        key="hk1_vorlaufsoll_aktuell",
        name="Vorlaufsolltemperatur aktuell HK1",
        mi=0x02,
        mx=0x00,
        ox=0x2559,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="hk1",
    ),
    CapiParameter(
        key="hk1_vorlaufisttemperatur",
        name="Vorlaufisttemperatur HK1",
        mi=0x02,
        mx=0x00,
        ox=0x2507,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="hk1",
    ),
    # --- Warmwasser (MI=0x03, MX=0x00) ---
    CapiParameter(
        key="ww_status",
        name="Status Warmwasser",
        mi=0x03,
        mx=0x00,
        ox=0x2569,
        os=0x02,
        vs=1,
        group="ww",
    ),
    CapiParameter(
        key="ww_push",
        name="Warmwasser-Push (1x Ladung)",
        mi=0x03,
        mx=0x00,
        ox=0x2549,
        os=0x02,
        vs=1,
        writable=True,
        min_value=0,
        max_value=1,
        step=1,
        group="ww",
    ),
    CapiParameter(
        key="ww_betriebsart",
        name="Warmwasser Betriebsart",
        mi=0x03,
        mx=0x00,
        ox=0x2520,
        os=0x02,
        vs=1,
        writable=True,
        min_value=1,
        max_value=2,
        step=1,
        group="ww",
    ),
    CapiParameter(
        key="ww_soll_normal",
        name="WW-Solltemperatur Normal",
        mi=0x03,
        mx=0x00,
        ox=0x2539,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        writable=True,
        min_value=40.0,
        max_value=60.0,
        step=1.0,
        group="ww",
    ),
    CapiParameter(
        key="ww_soll_absenk",
        name="WW-Solltemperatur Absenk",
        mi=0x03,
        mx=0x00,
        ox=0x2538,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        writable=True,
        min_value=8.0,
        max_value=60.0,
        step=1.0,
        group="ww",
    ),
    CapiParameter(
        key="ww_soll_aktuell",
        name="WW-Solltemperatur aktuell",
        mi=0x03,
        mx=0x00,
        ox=0x252C,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="ww",
    ),
    CapiParameter(
        key="ww_isttemperatur",
        name="Warmwasser Isttemperatur",
        mi=0x03,
        mx=0x00,
        ox=0x2529,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="ww",
    ),
    CapiParameter(
        key="ww_pumpe",
        name="Pumpe Warmwasser",
        mi=0x03,
        mx=0x00,
        ox=0x2551,
        os=0x02,
        vs=1,
        group="ww",
    ),
    # --- WTC Kessel (MI=0x07, MX=0x00) ---
    CapiParameter(
        key="wtc_brennerphase",
        name="Betriebsphase Brenner",
        mi=0x07,
        mx=0x00,
        ox=0x2541,
        os=0x00,
        vs=1,
        group="wtc",
    ),
    CapiParameter(
        key="wtc_istleistung",
        name="Brenner Istleistung (Modulation)",
        mi=0x07,
        mx=0x00,
        ox=0x2534,
        os=0x00,
        vs=2,
        scale=0.01,
        unit="%",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_vorlaufsoll",
        name="WTC Vorlaufsolltemperatur",
        mi=0x07,
        mx=0x00,
        ox=0x2545,
        os=0x00,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_kesseltemperatur",
        name="Kessel Vorlauftemperatur",
        mi=0x07,
        mx=0x00,
        ox=0x2532,
        os=0x00,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_abgastemperatur",
        name="Abgastemperatur",
        mi=0x07,
        mx=0x00,
        ox=0x2533,
        os=0x02,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_ruecklauftemperatur",
        name="Rücklauftemperatur",
        mi=0x07,
        mx=0x00,
        ox=0x2537,
        os=0x00,
        vs=2,
        signed=True,
        scale=0.1,
        unit="°C",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_geblaese_rpm",
        name="Gebläsedrehzahl",
        mi=0x07,
        mx=0x00,
        ox=0x2540,
        os=0x00,
        vs=2,
        scale=1.0,
        unit="RPM",
        group="wtc",
    ),
    # --- WTC / Gateway (MI=0x09, MX=0x01) ---
    CapiParameter(
        key="wtc_betriebsphase",
        name="Betriebsphase WTC",
        mi=0x09,
        mx=0x01,
        ox=0x2639,
        os=0x00,
        vs=1,
        group="wtc",
    ),
    CapiParameter(
        key="wtc_volumenstrom_vpt",
        name="Volumenstrom VPT",
        mi=0x09,
        mx=0x01,
        ox=0x2613,
        os=0x02,
        vs=2,
        scale=1.0,
        unit="l/h",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_anlagendruck",
        name="Anlagendruck",
        mi=0x09,
        mx=0x01,
        ox=0x2614,
        os=0x02,
        vs=2,
        scale=0.01,
        unit="bar",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_pumpe_modulation",
        name="Umwälzpumpe Modulation",
        mi=0x09,
        mx=0x01,
        ox=0x2619,
        os=0x02,
        vs=1,
        scale=1.0,
        unit="%",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_waermeleistung",
        name="Wärmeleistung VPT",
        mi=0x09,
        mx=0x01,
        ox=0x2631,
        os=0x02,
        vs=4,
        scale=0.01,
        unit="kW",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_tageswaerme_gesamt",
        name="Tageswärmemenge Vortag Gesamt",
        mi=0x09,
        mx=0x01,
        ox=0x2628,
        os=0x02,
        vs=4,
        scale=0.01,
        unit="kWh",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_tageswaerme_heizen",
        name="Tageswärmemenge Vortag Heizen",
        mi=0x09,
        mx=0x01,
        ox=0x2626,
        os=0x02,
        vs=4,
        scale=0.01,
        unit="kWh",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_tageswaerme_ww",
        name="Tageswärmemenge Vortag Warmwasser",
        mi=0x09,
        mx=0x01,
        ox=0x2627,
        os=0x02,
        vs=4,
        scale=0.01,
        unit="kWh",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_brennerstarts",
        name="Brennerstarts Gesamt",
        mi=0x09,
        mx=0x01,
        ox=0x2920,
        os=0x00,
        vs=2,
        scale=1.0,
        unit="",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_betriebsstunden",
        name="Brenner Betriebsstunden",
        mi=0x09,
        mx=0x01,
        ox=0x2921,
        os=0x00,
        vs=2,
        scale=1.0,
        unit="h",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_zeit_bis_wartung",
        name="Zeit bis Wartung",
        mi=0x09,
        mx=0x01,
        ox=0x2641,
        os=0x00,
        vs=2,
        scale=1.0,
        unit="h",
        group="wtc",
    ),
    CapiParameter(
        key="wtc_wartungsintervall",
        name="Wartungsintervall",
        mi=0x09,
        mx=0x01,
        ox=0x2642,
        os=0x00,
        vs=2,
        scale=1.0,
        unit="h",
        group="wtc",
    ),
)

PARAMETER_MAP: dict[str, CapiParameter] = {p.key: p for p in PARAMETERS}
WRITABLE_PARAMETERS: tuple[CapiParameter, ...] = tuple(p for p in PARAMETERS if p.writable)


def get_param(key: str) -> CapiParameter:
    if key not in PARAMETER_MAP:
        raise KeyError(f"Unknown CAPI parameter: {key}")
    return PARAMETER_MAP[key]


def compute_curve_from_flow_setpoints(
    vorlauf_normal: float | None,
    raum_normal: float | None,
    norm_outdoor_temp: float = -14.0,
) -> tuple[float, float]:
    """Derive effective Steilheit and Parallelverschiebung from WEM HK1 setpoints."""
    v_norm = vorlauf_normal if vorlauf_normal is not None else 60.0
    r_norm = raum_normal if raum_normal is not None else 21.0
    delta_t_outdoor = max(10.0, r_norm - norm_outdoor_temp)
    # Standard WEM non-linear exponent (0.8) scaling across delta_t_outdoor
    denom = math.pow(delta_t_outdoor, 0.8) * 2.5
    steilheit = round(max(0.2, min(3.5, (v_norm - r_norm) / denom)), 2)
    verschiebung = round(r_norm - 21.0, 1)
    return steilheit, verschiebung


def compute_flow_setpoint_from_curve(
    steilheit: float,
    verschiebung: float = 0.0,
    raum_normal: float = 21.0,
    norm_outdoor_temp: float = -14.0,
) -> float:
    """Convert Steilheit (0.2-3.5) and Parallelverschiebung (-10..+10 K) to HK1 Auslegungsvorlauf (°C)."""
    effective_room = 21.0 + verschiebung if verschiebung != 0.0 else raum_normal
    delta = max(0.0, effective_room - norm_outdoor_temp)
    flow = effective_room + (steilheit * math.pow(delta, 0.8) * 2.5)
    # Round to nearest 0.5 °C within [25.0, 75.0]
    clamped = max(25.0, min(75.0, flow))
    return round(clamped * 2.0) / 2.0

