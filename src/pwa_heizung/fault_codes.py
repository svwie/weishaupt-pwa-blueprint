"""Weishaupt fault and warning codes catalog (WTC / WEM-SG CAPI)."""
from __future__ import annotations

# CANopen Module IDs (Node MI)
MODULE_NAMES: dict[int, str] = {
    0x01: "Systemgerät",
    0x02: "Heizkreis 1 (HK1)",
    0x03: "Warmwasser",
    0x07: "WTC Feuerungsmanager",
    0x09: "Gateway / VPT",
}

# Weishaupt F-Codes (Störungen / Error)
F_CODES: dict[int, str] = {
    11: "Flammenausfall im Betrieb (Ionisationsstrom abgebrochen)",
    12: "Keine Flammenbildung beim Sicherheitszeitablauf (Zündfehler / Gaszufuhr prüfen)",
    13: "Fremdlichtfehler / Ionisationsstrom unplausibel",
    15: "Gebläsedrehzahl außerhalb Toleranz",
    21: "Übertemperatur Kesselvorlauf (STB ausgelöst, Durchfluss prüfen)",
    22: "Übertemperatur Abgas (Wärmetauscher / Abgasweg prüfen)",
    24: "Temperaturanstieg Vorlauf zu schnell (Wassermangel / Pumpe blockiert)",
    25: "Spreizung Vorlauf/Rücklauf zu groß (Durchfluss zu gering)",
    30: "Sensorfehler Kesseltemperatur (e1)",
    31: "Sensorfehler Abgastemperatur",
    32: "Sensorfehler Rücklauftemperatur (e2)",
    33: "Sensorfehler Außentemperatur",
    34: "Sensorfehler Warmwasser (B3)",
    36: "Sensorfehler Vorlauf Heizkreis / Weiche",
    38: "Wasserdruck zu niedrig (< Minimum, Sicherheitsabschaltung)",
    41: "Fehler Gas-Luft-Verbund / SCOT-Kalibrierung",
    42: "Fehler Gas-Luft-Verbund / SCOT-Kalibrierung",
    51: "Interner Elektronik-/Parameterfehler WTC",
    54: "Interner Elektronik-/Parameterfehler WTC",
    61: "CAN-Bus Kommunikationsfehler",
    64: "CAN-Bus Kommunikationsfehler",
}

# Weishaupt W-Codes (Warnungen / Warning)
W_CODES: dict[int, str] = {
    1: "Wartung fällig (Wartungsintervall überschritten)",
    14: "Ionisationsstrom im Grenzbereich (SCOT-Drift / Elektrode prüfen)",
    15: "Gebläsedrehzahl-Warnung",
    25: "Hohe Spreizung Vorlauf/Rücklauf (Durchfluss niedrig)",
    33: "Fühlerwarnung Außentemperatur (Notbetrieb)",
    34: "Fühlerwarnung Warmwasser",
    38: "Anlagendruck niedrig (Weishaupt-Warnschwelle unterschritten)",
    39: "Anlagendruck zu hoch (MAG / Überfüllung prüfen)",
    40: "Volumenstrom zu gering (VPT-Sensor meldet niedrigen Durchfluss)",
}


def get_module_name(mi: int) -> str:
    """Return friendly name of CAN module, fallback to hex identifier."""
    if mi in MODULE_NAMES:
        return MODULE_NAMES[mi]
    return f"CAN-Node 0x{mi:02x}"


def format_fault_code(severity: str, raw_code: int) -> str:
    """Format numeric code into W/F label (e.g. W1, F21, OK)."""
    if raw_code <= 0 or severity == "ok":
        return "OK"
    if severity == "error":
        return f"F{raw_code}"
    if severity == "warning":
        return f"W{raw_code}"
    return f"Code {raw_code}"


def resolve_fault_details(severity: str, raw_code: int) -> tuple[str, str]:
    """Resolve fault code into (title, description) tuple without KeyError."""
    if raw_code <= 0 or severity == "ok":
        return ("Keine Störung", "Normalbetrieb (Keine Meldung)")

    if severity == "error":
        if raw_code in F_CODES:
            full_desc = F_CODES[raw_code]
            # Extract first sentence/clause for title
            short_title = full_desc.split("(")[0].strip()
            return (f"F{raw_code} {short_title}", f"F{raw_code} {full_desc}")
        return (f"F?? (Code {raw_code})", f"F?? (Code {raw_code}) Unbekannte Kessel-Störung")

    if severity == "warning":
        if raw_code in W_CODES:
            full_desc = W_CODES[raw_code]
            short_title = full_desc.split("(")[0].strip()
            return (f"W{raw_code} {short_title}", f"W{raw_code} {full_desc}")
        return (f"W?? (Code {raw_code})", f"W?? (Code {raw_code}) Unbekannte Warnung")

    return (f"Meldung {raw_code}", f"Meldung {raw_code}")

