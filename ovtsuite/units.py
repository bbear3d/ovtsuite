# SPDX-License-Identifier: MPL-2.0
# Copyright (c) 2026 Blair Campbell
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Display units: metric or imperial, chosen per quantity (Tools > Options >
Units).

Every definition states its values in its own unit text -- ``deg C``,
``km/h``, ``hPa``, ``Nm``, ``Kg/h air`` -- and every value inside the app
stays in that unit: entities, patches, the AI tools and every tool that
reads a table work in it. Only what is shown and what is typed in pass
through here. :func:`conv_for` recognises a unit text and gives the
conversion to the unit chosen for its quantity, or None to leave it as it
is (a unit not recognised here, or one whose quantity is left "as stored").

Every conversion is ``shown = stored * scale + offset`` (only temperature
has an offset), so a difference converts by ``scale`` alone: 10 degC is
18 degF, not 50 degF.
"""
import re
from dataclasses import dataclass
from typing import Dict, Optional, Tuple


@dataclass(frozen=True)
class Unit:
    key: str
    label: str
    #: ``base = value * factor + offset`` (base: the quantity's first unit)
    factor: float
    offset: float = 0.0


@dataclass(frozen=True)
class Quantity:
    key: str
    label: str
    units: Tuple[Unit, ...]

    def unit(self, key: str) -> Optional[Unit]:
        return next((u for u in self.units if u.key == key), None)


_F = 5.0 / 9.0
QUANTITIES: Tuple[Quantity, ...] = (
    Quantity("speed", "Speed", (
        Unit("kmh", "km/h", 1.0), Unit("mph", "mph", 1.609344))),
    Quantity("temperature", "Temperature", (
        Unit("degC", "°C", 1.0), Unit("degF", "°F", _F, -32.0 * _F))),
    Quantity("pressure", "Pressure", (
        Unit("hPa", "hPa", 1.0), Unit("mbar", "mbar", 1.0),
        Unit("kPa", "kPa", 10.0), Unit("bar", "bar", 1000.0),
        Unit("psi", "psi", 68.94757293168))),
    Quantity("torque", "Torque", (
        Unit("Nm", "Nm", 1.0), Unit("lbft", "lb·ft", 1.3558179483314))),
    Quantity("power", "Power", (
        Unit("kW", "kW", 1.0), Unit("PS", "PS", 0.73549875),
        Unit("hp", "hp", 0.745699872))),
    Quantity("volume", "Volume (and flow per hour)", (
        Unit("l", "l", 1.0), Unit("galus", "US gal", 3.785411784),
        Unit("galuk", "UK gal", 4.54609))),
    Quantity("distance", "Distance", (
        Unit("km", "km", 1.0), Unit("mi", "mi", 1.609344))),
    Quantity("massflow", "Air mass flow", (
        Unit("kgh", "kg/h", 1.0), Unit("lbmin", "lb/min", 27.2155422))),
)
BY_QUANTITY: Dict[str, Quantity] = {q.key: q for q in QUANTITIES}

#: the settings key of a quantity's choice ("" -- as the definition states it)
def key_of(quantity: str) -> str:
    return "units/" + quantity


AS_STORED = ""
PRESET_KEY = "units/preset"
#: (key, label, {quantity: unit}); a quantity left out is "as stored"
PRESETS = (
    ("metric", "Metric (as each definition states it)", {}),
    ("uk", "UK (mph and miles, the rest metric)",
     {"speed": "mph", "distance": "mi"}),
    ("us", "US (mph, °F, psi, lb·ft, hp, US gallons)",
     {"speed": "mph", "distance": "mi", "temperature": "degF",
      "pressure": "psi", "torque": "lbft", "power": "hp",
      "volume": "galus", "massflow": "lbmin"}),
)
CUSTOM = "custom"


def preset_choices(key: str) -> Dict[str, str]:
    """Every quantity's choice under preset ``key``."""
    want = next((p[2] for p in PRESETS if p[0] == key), {})
    return {q.key: want.get(q.key, AS_STORED) for q in QUANTITIES}


def preset_of(choices: Dict[str, str]) -> str:
    """The preset ``choices`` (quantity -> unit) matches, else ``custom``."""
    for key, _label, _want in PRESETS:
        if preset_choices(key) == {q.key: choices.get(q.key, AS_STORED)
                                   for q in QUANTITIES}:
            return key
    return CUSTOM


# -- recognising a definition's unit text ---------------------------------
#: normalised text (lower case, no spaces, "°" as "deg") -> (quantity, unit)
_NAMES = {
    "degc": ("temperature", "degC"), "gradc": ("temperature", "degC"),
    "celsius": ("temperature", "degC"),
    "degf": ("temperature", "degF"), "fahrenheit": ("temperature", "degF"),
    "km/h": ("speed", "kmh"), "kmh": ("speed", "kmh"),
    "kph": ("speed", "kmh"), "mph": ("speed", "mph"),
    "hpa": ("pressure", "hPa"), "mbar": ("pressure", "mbar"),
    "kpa": ("pressure", "kPa"), "bar": ("pressure", "bar"),
    "psi": ("pressure", "psi"),
    "nm": ("torque", "Nm"), "lbft": ("torque", "lbft"),
    "lb·ft": ("torque", "lbft"), "lb-ft": ("torque", "lbft"),
    "ftlb": ("torque", "lbft"), "ft-lb": ("torque", "lbft"),
    "kw": ("power", "kW"), "ps": ("power", "PS"), "hp": ("power", "hp"),
    "bhp": ("power", "hp"),
    "l": ("volume", "l"), "ltr": ("volume", "l"), "liter": ("volume", "l"),
    "litre": ("volume", "l"), "liters": ("volume", "l"),
    "litres": ("volume", "l"), "usgal": ("volume", "galus"),
    "ukgal": ("volume", "galuk"),
    "km": ("distance", "km"), "mi": ("distance", "mi"),
    "miles": ("distance", "mi"),
    "kg/h": ("massflow", "kgh"), "lb/min": ("massflow", "lbmin"),
}
_ABS = re.compile(r"(\(abs\)|abs)$")
#: a mass flow names what flows: kept on the label ("kg/h air" -> "lb/min air")
_MEDIUM = re.compile(r"^(kg/h)(air|luft)$")


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", (text or "").lower().replace("°", "deg"))


def recognise(text: str) -> Optional[Tuple[str, str, str]]:
    """``(quantity, unit key, suffix)`` of a definition's unit text, or None.

    The suffix is what the shown unit keeps: ``"/h"`` of a volume flow,
    ``" abs"`` of an absolute pressure, ``" air"`` of an air mass flow.
    ``deg CrS`` (crank degrees), ``mg/stroke``, ``ml`` and the like are not
    recognised: they are not one of these quantities, or never converted."""
    n = _norm(text)
    if not n:
        return None
    if n in _NAMES:
        return _NAMES[n] + ("",)
    m = _ABS.search(n)
    if m and n[:m.start()] in _NAMES:
        q, u = _NAMES[n[:m.start()]]
        if q == "pressure":
            return q, u, " abs"
    if n.endswith("/h") and n[:-2] in _NAMES:
        q, u = _NAMES[n[:-2]]
        if q == "volume":
            return q, u, "/h"
    m = _MEDIUM.match(n)
    if m:
        return "massflow", "kgh", " air"
    return None


# -- the conversion ------------------------------------------------------------
@dataclass(frozen=True)
class Conv:
    """From a definition's unit to the one chosen for its quantity."""
    quantity: str
    label: str
    scale: float
    offset: float

    def shown(self, v: float) -> float:
        return v * self.scale + self.offset

    def stored(self, v: float) -> float:
        return (v - self.offset) / self.scale

    def interval(self, d: float) -> float:
        """A difference, as shown (no offset)."""
        return d * self.scale


def conversion(text: str, choice: str) -> Optional[Conv]:
    """The conversion of unit ``text`` to unit ``choice`` of its quantity
    (None: not recognised, as stored, or already that unit)."""
    rec = recognise(text)
    if rec is None or not choice:
        return None
    q, src_key, suffix = rec
    quantity = BY_QUANTITY[q]
    src, dst = quantity.unit(src_key), quantity.unit(choice)
    if dst is None or src.key == dst.key:
        return None
    # stored -> base -> shown
    scale = src.factor / dst.factor
    offset = (src.offset - dst.offset) / dst.factor
    return Conv(q, dst.label + suffix, scale, offset)


_CACHE: Dict[str, Optional[Conv]] = {}
_CHOICES: Optional[Dict[str, str]] = None


def choices() -> Dict[str, str]:
    """quantity -> chosen unit key ("" as stored), from the options."""
    global _CHOICES
    if _CHOICES is None:
        from . import options as _opt
        out = {}
        for q in QUANTITIES:
            try:
                v = str(_opt.get(key_of(q.key)) or "")
            except KeyError:
                v = ""
            out[q.key] = v if q.unit(v) is not None else AS_STORED
        _CHOICES = out
    return _CHOICES


def reset() -> None:
    """Forget the cached choices (an option changed)."""
    global _CHOICES
    _CHOICES = None
    _CACHE.clear()


def conv_for(text: str) -> Optional[Conv]:
    """The conversion for unit ``text`` under the current options."""
    if not text:
        return None
    if text not in _CACHE:
        rec = recognise(text)
        _CACHE[text] = (conversion(text, choices().get(rec[0], AS_STORED))
                        if rec else None)
    return _CACHE[text]


def label(text: str) -> str:
    """Unit ``text`` as it is shown (the chosen unit's, or ``text``)."""
    c = conv_for(text)
    return c.label if c is not None else text


def shown(v, text: str):
    """``v`` (in unit ``text``) as shown; None stays None."""
    c = conv_for(text)
    return v if (v is None or c is None) else c.shown(v)


def stored(v, text: str):
    """A value typed in the shown unit, back in unit ``text``."""
    c = conv_for(text)
    return v if (v is None or c is None) else c.stored(v)


_VALUE_TEXT = re.compile(r"^\s*([-+]?\d+(?:[.,](\d+))?)\s*(\S.*?)\s*$")


def convert_text(text: str) -> str:
    """A reading written as ``"<number> <unit>"`` (``"88 km/h"``) in the
    unit chosen for it (``"54.7 mph"``); anything else unchanged."""
    m = _VALUE_TEXT.match(text or "")
    if not m:
        return text
    c = conv_for(m.group(3))
    if c is None:
        return text
    try:
        v = float(m.group(1).replace(",", "."))
    except ValueError:
        return text
    dec = len(m.group(2) or "")
    if abs(c.scale - round(c.scale)) > 1e-9 or c.offset:
        dec = max(dec, 1)
    return "%.*f %s" % (dec, c.shown(v), c.label)


def decimals(step: float, cap: int = 6) -> int:
    """Decimal places for values ``step`` apart (as shown)."""
    import math
    step = abs(step or 0.0)
    if step <= 0 or step >= 1:
        return 0
    return min(cap, max(1, math.ceil(-math.log10(step) - 1e-9)))


__all__ = ["QUANTITIES", "PRESETS", "Conv", "recognise", "conversion",
           "conv_for", "label", "shown", "stored", "reset", "choices",
           "convert_text",
           "preset_choices", "preset_of", "key_of", "decimals"]
