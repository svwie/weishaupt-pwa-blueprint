/* Contextual In-App Help Catalog & Light-Dismiss Dialog (ADR 0003). */

import { bindDialogLightDismiss, escapeHtml } from "./state.js?v=37";

export const HELP_TOPICS = Object.freeze({
  modulation: {
    category: "Brenner & Brennwert",
    title: "Brenner-Modulation & Brennwert-Effizienz",
    summary:
      "Zeigt an, mit wie viel Prozent seiner Nennleistung (2,0 bis 15,0 kW) der Weishaupt WTC-GW Gasbrenner aktuell feuert. Die selbstkalibrierende SCOT-Regelung passt die Flamme stufenlos dem Wärmebedarf an.",
    ranges: [
      {
        badge: "Optimal",
        tone: "emerald",
        label: "15–45 % Modulation & Rücklauf < 55 °C",
        detail: "Maximaler Brennwerteffekt durch Abgaskondensation; lange, ruhige Brennerläufe.",
      },
      {
        badge: "Normal",
        tone: "blue",
        label: "50–100 % Modulation",
        detail: "Tritt bei starkem Frost oder während der Warmwasser-Ladung auf.",
      },
      {
        badge: "Hinweis",
        tone: "amber",
        label: "Rücklauf ≥ 55 °C (Kein Brennwert)",
        detail: "Abgas kondensiert kaum noch; bis zu 10 % Wirkungsgradverlust.",
      },
    ],
    tip:
      "Ein möglichst niedriger Modulationsgrad im Heizbetrieb schont das Material und hält die Abgastemperatur niedrig.",
  },
  hk1_control: {
    category: "Raumregelung • HK1",
    title: "Heizkreis 1 (HK1) & Betriebsmodi",
    summary:
      "Über den Drehregler stellst du die gewünschte Raum-Solltemperatur (16,0–25,0 °C in 0,5-°C-Schritten) ein. Die Heizung berechnet daraus anhand der Außentemperatur automatisch die nötige Vorlauftemperatur (VL-Soll).",
    ranges: [
      {
        badge: "Auto",
        tone: "blue",
        label: "Zeitprogramm 1 aktiv",
        detail: "Wechselt automatisch nach hinterlegtem Wochenplan zwischen Normal- und Absenkbetrieb.",
      },
      {
        badge: "Komfort / Normal",
        tone: "emerald",
        detail: "Dauerhafter Heizbetrieb auf dem Komfort- (z. B. 22,5 °C) bzw. Normal-Sollwert (z. B. 21,0 °C).",
        label: "Manuelle Heizphase",
      },
      {
        badge: "Absenk",
        tone: "amber",
        label: "Spar- / Nachtbetrieb (z. B. 18,5 °C)",
        detail: "Reduziert die Vorlauftemperatur bei Abwesenheit oder in der Nacht.",
      },
    ],
    tip:
      "Im Auto-Modus passt der Regler automatisch das gerade aktive Zeitprogramm-Preset (Normal, Komfort oder Absenk) an.",
  },
  warmwasser: {
    category: "Trinkwassererwärmung",
    title: "Warmwasserspeicher & 1x WW-Push",
    summary:
      "Überwacht die aktuelle Speichertemperatur (Ist) im Vergleich zum Sollwert. Mit „1x WW-Push“ startest du sofort eine einmalige Aufheizung außerhalb des Zeitprogramms (z. B. vor dem Baden oder Duschen).",
    ranges: [
      {
        badge: "Optimal",
        tone: "emerald",
        label: "50–55 °C Solltemperatur",
        detail: "Guter Kompromiss aus Duschkomfort, Kalkschutz und geringen Speicherverlusten.",
      },
      {
        badge: "WW-Push",
        tone: "blue",
        label: "Einmalladung aktiv",
        detail: "Kessel heizt den Speicher einmalig auf den Normal-Sollwert auf und kehrt danach ins Programm zurück.",
      },
      {
        badge: "Hinweis",
        tone: "amber",
        label: "> 60 °C Speichertemperatur",
        detail: "Führt zu verstärkter Kalkausfällung und reduziert den Brennwertnutzen während der Ladung.",
      },
    ],
    tip:
      "Nutze „1x WW-Push“ bei spontanem Bedarf, statt die dauerhafte Solltemperatur unnötig hoch einzustellen.",
  },
  hydraulik_spreizung: {
    category: "Hydraulik & Weiche",
    title: "Hydraulische Spreizung (ΔT) & Weichen-Versatz",
    summary:
      "Die Spreizung (ΔT = Kessel-Vorlauf minus Kessel-Rücklauf) zeigt, wie viel Wärme die Heizkörper abnehmen. Das Badge „Weiche“ vergleicht die Kesseltemperatur mit dem HK1-Vorlauf nach der hydraulischen Weiche.",
    ranges: [
      {
        badge: "Optimal",
        tone: "emerald",
        label: "ΔT: 5–12 K • Weiche: 0,0 bis +2,0 K",
        detail: "Primär- und Sekundärkreis laufen im Gleichgewicht; Rücklauf bleibt deutlich unter 55 °C Taupunkt.",
      },
      {
        badge: "Warnung",
        tone: "amber",
        label: "Weiche > +2,0 K (Mischung)",
        detail: "Kesselpumpe fördert schneller als die HK1-Pumpe: heißes Kesselwasser drückt in den Rücklauf und hebt die Rücklauftemperatur an.",
      },
      {
        badge: "Ruhe",
        tone: "neutral",
        label: "Brenner aus (Ruhezustand)",
        detail: "Ohne aktive Flamme gleichen sich Kessel- und Heizkreistemperatur langsam an.",
      },
    ],
    tip:
      "Je kühler der Kessel-Rücklauf (ideal < 45 °C), desto mehr Wasserdampf kondensiert im Wärmetauscher und desto weniger Gas wird verbraucht.",
  },
  anlagendruck: {
    category: "Anlagensicherheit",
    title: "Anlagendruck (Wasserdruck im Heizkreis)",
    summary:
      "Misst den statischen und dynamischen Wasserdruck im geschlossenen Heizsystem. Der kalibrierte Optimalbereich richtet sich nach dem Betriebsmodus: 1,50–1,85 bar im Heizbetrieb und 1,30–1,85 bar bei Warmwasser-Ladung & Cooldown.",
    ranges: [
      {
        badge: "Optimal",
        tone: "emerald",
        label: "1,50–1,85 bar (Heizbetrieb)",
        detail: "Idealer Betriebsdruck für 4 Gebäude-Ebenen (Keller bis DG), volle Entlüftung und stabiles Ausdehnungsgefäß-Polster.",
      },
      {
        badge: "Optimal (WW)",
        tone: "emerald",
        label: "1,30–1,85 bar (WW-Betrieb & Cooldown)",
        detail: "Während Warmwasser-Ladung und 5 Min. Nachlauf arbeitet der Kessel ohne Heizkreis-Säule; ein kurzzeitiger 3-Wege-Ventil Schalt-Impuls bis 0,85 bar (≤ 2 Min.) ist normal.",
      },
      {
        badge: "Toleranz",
        tone: "neutral",
        label: "1,86–2,10 bar",
        detail: "Toleranzbereich bei erwärmtem Systemwasser: Anlage läuft sicher und voll funktionsfähig.",
      },
      {
        badge: "Warnung",
        tone: "amber",
        label: "1,20–1,49 bar / 2,11–2,35 bar",
        detail: "Nachfüllbereich (1,20–1,49 bar): Im Heizbetrieb demnächst auf ~1,65 bar nachfüllen; bei 2,11–2,35 bar thermische Ausdehnung bzw. MAG prüfen.",
      },
      {
        badge: "Kritisch",
        tone: "rose",
        label: "< 1,20 bar (≥ 3 Min.) / > 2,35 bar",
        detail: "Dauerhaft unter 1,20 bar (≥ 3 Samples) droht Luftziehen am Automatikentlüfter im DG; über 2,35 bar Gefahr von Überdruck am Sicherheitsventil (3 bar).",
      },
    ],
    tip:
      "Warmes Wasser dehnt sich aus: Bei heißem Vorlauf liegt der Druck ca. 0,1–0,2 bar höher als im abgekühlten Zustand.",
  },
  umwaelzpumpe: {
    category: "Hydraulik • Förderung",
    title: "Umwälzpumpe & Volumenstrom",
    summary:
      "Zeigt die aktuelle Drehzahlleistung der Kessel-Umwälzpumpe in Prozent (%) sowie den gemessenen Wasserdurchfluss in Litern pro Stunde (l/h).",
    ranges: [
      {
        badge: "Optimal",
        tone: "emerald",
        label: "20–60 % Pumpenleistung (ca. 200–450 l/h)",
        detail: "Stromsparender Betrieb mit sauberer Wärmeübergabe an der hydraulischen Weiche.",
      },
      {
        badge: "WW-Ladung",
        tone: "blue",
        label: "65–100 % Pumpenleistung",
        detail: "Während der Speicherladung erhöht der Kessel den Durchfluss gezielt für schnelle Wärmeübertragung.",
      },
    ],
    tip:
      "Ein zu hoher Durchfluss im Heizbetrieb verkleinert die Spreizung (ΔT) und kann in der Weiche zu Rücklaufbeimischung führen.",
  },
  heizkennlinie: {
    category: "Vorlaufregelung • Admin",
    title: "Heizkennlinie HK1 (Steilheit & Verschiebung)",
    summary:
      "Die Heizkennlinie legt fest, welche Vorlauftemperatur (Tv) der Kessel bei einer bestimmten Außentemperatur (Ta) erzeugt. Änderungen sind Admin-geschützt.",
    ranges: [
      {
        badge: "Steilheit",
        tone: "blue",
        label: "0,20–3,50 (Typisch: 0,85–1,25)",
        detail: "Bestimmt die Neigung bei Frost: Höhere Werte heben den Vorlauf nur bei kalten Außentemperaturen stark an.",
      },
      {
        badge: "Verschiebung",
        tone: "emerald",
        label: "-10,0 bis +10,0 K (Parallelverschiebung)",
        detail: "Verschiebt die gesamte Kurve gleichmäßig nach oben oder unten – wirksam vor allem in der Übergangszeit (+5 bis +15 °C).",
      },
    ],
    tip:
      "Wird es nur im tiefen Winter zu kalt → Steilheit leicht erhöhen (+0,05). Ist es im Herbst/Frühling zu kühl, im Winter aber passend → Parallelverschiebung anheben (+1,0 K).",
  },
  hk1_baseline: {
    category: "Sicherheits-Backup",
    title: "HK1 Sollwert-Register & Baseline Rollback",
    summary:
      "Listet die im WEM-Heizkreismodul (MI=02) gespeicherten Raum- und Auslegungs-Vorlaufsollwerte für Komfort, Normal und Absenk auf.",
    ranges: [
      {
        badge: "Register",
        tone: "blue",
        label: "Raum-Soll °C / Auslegungs-Vorlauf °C",
        detail: "Zeigt pro Betriebsart das Paar aus Raumwunschwert und zugehöriger maximaler Vorlauf-Auslegungstemperatur.",
      },
      {
        badge: "Rollback",
        tone: "rose",
        label: "Baseline Rollback (parameter_baseline)",
        detail: "Stellt mit einem Klick alle jemals geänderten Parameter exakt auf die beim Erststart ausgelesenen Originalwerte des Kessels zurück.",
      },
    ],
    tip:
      "Wenn ein Experiment an der Heizkurve nicht den gewünschten Effekt bringt, setzt „Baseline Rollback“ alle Register sicher auf den Ursprungszustand zurück.",
  },
  uplot_verlauf: {
    category: "Zeitreihen-Analyse",
    title: "Temperaturverlauf & Touch-Scrubber (uPlot)",
    summary:
      "Hochperformantes Canvas-Diagramm der 60-Sekunden-Messwerte aus der lokalen SQLite-Datenbank für Vorlauf, Rücklauf, Warmwasser und Außentemperatur.",
    ranges: [
      {
        badge: "Bedienung",
        tone: "blue",
        label: "Tippen, Halten & Streichen (Slide-Scrubber)",
        detail: "Fahre mit dem Finger über das Diagramm, um exakte Messwerte und Uhrzeiten im oberen Readout abzulesen.",
      },
      {
        badge: "Diagnose",
        tone: "amber",
        label: "Sägezahn-Muster („Kuhschwanz-Heizung“)",
        detail: "Häufige steile Temperaturspitzen im 10–15-Minuten-Takt deuten auf überhöhte Vorlauftemperatur oder geschlossene Heizkörperthermostate hin.",
      },
    ],
    tip:
      "Wechsle oben zwischen 24h, 7 Tagen, 30 Tagen und 365 Tagen – Langzeitzeiträume werden automatisch per SQL-Bucketing flüssig komprimiert.",
  },
  taktung_kpis: {
    category: "Brenner-Lebensdauer",
    title: "Tageswärme, Brennerstarts & Laufzeit pro Start",
    summary:
      "Setzt die kumulierten Brennerstarts ins Verhältnis zu den Brennerbetriebsstunden. Jeder Zündvorgang belastet Zündelektrode, Gebläse und Feuerungsautomat.",
    ranges: [
      {
        badge: "Optimal",
        tone: "emerald",
        label: "Ø > 30 min/Start (bzw. < 15 Starts / 24h)",
        detail: "Brenner moduliert sauber durch und gibt die Wärme gleichmäßig an das Haus ab.",
      },
      {
        badge: "Warnung",
        tone: "amber",
        label: "Ø < 15 min/Start (Häufiges Takten)",
        detail: "Kessel wird seine Mindestleistung (2,0 kW) nicht los und schaltet ständig an und aus.",
      },
    ],
    tip:
      "Gegen häufiges Takten hilft: Heizkörperthermostate in den Hauptwohnräumen voll öffnen und dafür die Heizkennlinie leicht absenken.",
  },
  heiz_effizienz_index: {
    category: "Witterungsbereinigt • SSOT",
    title: "Heiz-Effizienz-Index (kWh/K)",
    summary:
      "Normiert die tägliche Heizwärme (kWh aus waermemenge_tag) auf die Temperaturdifferenz zwischen Raum-Sollwert und mittlerer Außentemperatur: Index = kWh / max(2,0 K, T_Raum_Soll − Ø_Außen). Dadurch werden milde Herbsttage und kalte Frostwochen direkt vergleichbar.",
    ranges: [
      {
        badge: "Normalbereich",
        tone: "emerald",
        label: "7-Tage-Schnitt innerhalb ±10 % zum 30-Tage-Schnitt",
        detail: "Konstanter, witterungsbereinigter Wärmebedarf des Gebäudes ohne ungewöhnliche Drift.",
      },
      {
        badge: "Sparsamer",
        tone: "emerald",
        label: "7-Tage-Schnitt < −10 % unter 30-Tage-Referenz",
        detail: "Geringerer spezifischer Wärmeverbrauch pro Kelvin (z. B. nach Heizkurven-Optimierung, W1-Wartung oder solaren Gewinnen).",
      },
      {
        badge: "Erhöht",
        tone: "amber",
        label: "7-Tage-Schnitt > +10 % über 30-Tage-Referenz",
        detail: "Höherer Wärmebedarf pro Kelvin (z. B. durch starken Wind, häufiges Lüften, verstellte Heizkurve oder erhöhte Rücklauftemperatur).",
      },
      {
        badge: "Aufbau",
        tone: "neutral",
        label: "< 8 abgeschlossene Heiztage im 30-Tage-Fenster",
        detail: "Zu Saisonbeginn wird die 30-Tage-Referenzbasis aufgebaut; laufender Kalendertag und heizfreie 0-kWh-Tage fließen nicht ein.",
      },
    ],
    tip:
      "Die vertikale Markierung W1 (z. B. 01.01.2026) zeigt die dokumentierte W1-Wartung im Tagesdiagramm, sodass du den Effizienzverlauf vor und nach Eingriffen direkt vergleichen kannst.",
  },
  waermemengen_archiv: {
    category: "Energie-Bilanz",
    title: "Wärmemengen-Auswertung (Tag • Monat • Jahr)",
    summary:
      "Kombiniert die aus dem ehemaligen WEM-Portal geretteten Langzeitdaten (ab 2022) nahtlos mit den live über CAPI gezählten Tageserträgen für Heizung und Warmwasser.",
    ranges: [
      {
        badge: "Split",
        tone: "blue",
        label: "Heizung (Blau) vs. Warmwasser (Grün)",
        detail: "Im Sommer liegt der WW-Anteil bei ~100 %, im Jahresmittel eines gedämmten Hauses typischerweise bei 15–25 %.",
      },
      {
        badge: "Export",
        tone: "emerald",
        label: "CSV & JSON Direkt-Download",
        detail: "Über die Buttons am Ende der Karte lassen sich sämtliche Rohdaten für eigene Auswertungen exportieren.",
      },
    ],
    tip:
      "Auch im Balkendiagramm kannst du durch Tippen, Halten und Streichen schnell durch einzelne Tage, Monate oder Jahre navigieren.",
  },
  diagnose_system: {
    category: "System & CAPI-Bus",
    title: "CAPI Bus, Aktoren & Steuerungs-Audit-Log",
    summary:
      "Technische Systemdiagnose für die lokale HTTP/1.0 CanApiJson-Verbindung zum Weishaupt WEM-SG (<boiler-ip>:80), die SQLite-WAL-Datenbank und das Sicherheits-Audit-Log.",
    ranges: [
      {
        badge: "CAPI Bus",
        tone: "emerald",
        label: "Latenz 120–450 ms • 0 Fehlversuche",
        detail: "Ein prioritätsgesteuertes asyncio.Lock schützt den Single-Threaded-Webserver des Kessels vor Überlastung.",
      },
      {
        badge: "Audit-Log",
        tone: "blue",
        label: "CM=04 ACK + CM=02 Read-Back",
        detail: "Jeder Schreibbefehl wird erst als „ok“ protokolliert, wenn der Kessel das Schreiben quittiert und beim Zurücklesen den neuen Wert bestätigt.",
      },
    ],
    tip:
      "Meldet der Bus dauerhaft „Connection Refused“, prüfe am Kessel-Display unter Fachmann (PIN 11), ob „WEM-Portal = Aus“ und Parameter „10.8.1 = Ein“ gesetzt sind.",
  },
});

const TONE_PILL_CLASSES = Object.freeze({
  emerald: "pill pill-ok",
  amber: "pill pill-warn",
  rose: "pill pill-crit",
  blue: "pill pill-accent",
  neutral: "pill pill-neutral",
});

export function initHelpDialog() {
  const helpDialog = document.getElementById("help-topic-dialog");
  bindDialogLightDismiss(helpDialog);
}

export function openHelpTopic(topicKey) {
  const helpDialog = document.getElementById("help-topic-dialog");
  const topic = Object.hasOwn(HELP_TOPICS, topicKey) ? HELP_TOPICS[topicKey] : null;
  if (!topic || !helpDialog) {
    console.warn("Unknown help topic:", topicKey);
    return;
  }
  const catEl = document.getElementById("helpDialogCategory");
  const titleEl = document.getElementById("helpDialogTitle");
  const sumEl = document.getElementById("helpDialogSummary");
  const rangesEl = document.getElementById("helpDialogRanges");
  const tipEl = document.getElementById("helpDialogTip");

  if (catEl) catEl.textContent = topic.category;
  if (titleEl) titleEl.textContent = topic.title;
  if (sumEl) sumEl.textContent = topic.summary;
  if (tipEl) tipEl.textContent = topic.tip;

  if (rangesEl) {
    const ranges = Array.isArray(topic.ranges) ? topic.ranges : [];
    rangesEl.className = "inset-list help-ranges";
    rangesEl.hidden = ranges.length === 0;
    rangesEl.innerHTML = ranges
      .map((r) => {
        const tone = r && typeof r.tone === "string" ? r.tone : "neutral";
        const badgeCls = Object.hasOwn(TONE_PILL_CLASSES, tone)
          ? TONE_PILL_CLASSES[tone]
          : TONE_PILL_CLASSES.neutral;
        return `
          <div class="inset-row help-range-row">
            <div class="help-range-head">
              <span class="help-range-label">${escapeHtml(r?.label)}</span>
              <span class="${badgeCls}">${escapeHtml(r?.badge)}</span>
            </div>
            <p class="help-range-detail">${escapeHtml(r?.detail)}</p>
          </div>
        `;
      })
      .join("");
  }

  if (!helpDialog.open) {
    helpDialog.showModal();
  }
}
