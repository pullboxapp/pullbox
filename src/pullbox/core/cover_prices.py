"""Offline ISO 4217 data and the narrower market rules used for comic cover prices."""

# SIX ISO 4217 List One (2026-09-17, numeric minor units only), List Three
# (2026-01-01). Historical codes have no published precision in List Three.
# https://www.six-group.com/en/products-services/financial-information/market-reference-data/data-standards.html
_CURRENT = (
    "AED AFN ALL AMD AOA ARS AUD AWG AZN BAM BBD BDT BHD BIF BMD BND BOB BOV BRL "
    "BSD BTN BWP BYN BZD CAD CDF CHE CHF CHW CLF CLP CNY COP COU CRC CUP CVE CZK "
    "DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD "
    "HNL HTG HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD "
    "KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA MKD MMK MNT MOP MRU MUR MVR MWK "
    "MXN MXV MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR "
    "RON RSD RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL "
    "THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX USD USN UYI UYU UYW UZS VED VES "
    "VND VUV WST XAD XAF XCD XCG XOF XPF YER ZAR ZMW ZWG"
)
_HISTORIC_CODES = (
    "ADP AFA ALK ANG AOK AON AOR ARA ARP ARY ATS AYM AZM BAD BEC BEF BEL BGJ BGK "
    "BGL BGN BOP BRB BRC BRE BRN BRR BUK BYB BYR CHC CSD CSJ CSK CUC CYP DDM DEM "
    "ECS ECV EEK ESA ESB ESP FIM FRF GEK GHC GHP GNE GNS GQE GRD GWE GWP HRD HRK "
    "IEP ILP ILR ISJ ITL LAJ LSM LTL LTT LUC LUF LUL LVL LVR MGF MLF MRO MTL MTP "
    "MVQ MXP MZE MZM NIC NLG PEH PEI PES PLZ PTE RHD ROK ROL RUR SDD SDP SIT SKK "
    "SLL SRG STD SUR TJR TMM TPE TRL UAK UGS UGW USS UYN UYP VEB VEF VNC XEU XFO "
    "XFU XRE YDD YUD YUM YUN ZAL ZMK ZRN ZRZ ZWC ZWD ZWL ZWN ZWR"
)
_HISTORIC = frozenset(_HISTORIC_CODES.split())
_ZERO_DIGITS = "BIF CLP DJF GNF ISK JPY KMF KRW PYG RWF UGX UYI VND VUV XAF XOF XPF"
_DIGITS = dict.fromkeys(_CURRENT.split(), 2)
_DIGITS.update(dict.fromkeys(_ZERO_DIGITS.split(), 0))
_DIGITS.update(dict.fromkeys(("BHD", "IQD", "JOD", "KWD", "LYD", "OMR", "TND"), 3))
_DIGITS.update(dict.fromkeys(("CLF", "UYW"), 4))

# These are explicit market defaults, not a rule to truncate arbitrary codes.
# Never choose a country for shared currencies such as EUR.
_MARKET_CODES = (
    "USD CAD GBP AUD NZD JPY INR HKD SGD KRW TWD CNY MXN BRL ARS CLP COP PEN "
    "DKK NOK SEK ISK PLN CZK HUF RON TRY ILS ZAR PHP THB MYR IDR VND "
    "AED SAR KWD BHD OMR JOD TND IQD EGP PKR BDT"
)
DEFAULT_MARKET = {code: code[:2] for code in _MARKET_CODES.split()}
MARKET_CURRENCY = {market: code for code, market in DEFAULT_MARKET.items()}
_EURO_CODES = "AD AT BE BG CY DE EE ES FI FR GR HR IE IT LT LU LV MC ME MT NL PT SI SK SM VA"
EURO_MARKETS = frozenset(_EURO_CODES.split())


def currency_amount(amount: str, currency: str) -> str:
    """Format a validated decimal string without rounding or float conversion."""
    if currency in _HISTORIC:
        return amount
    if currency not in _DIGITS:
        raise ValueError("Unknown cover price currency.")
    whole, _, fraction = amount.lstrip("+-").partition(".")
    whole = whole.lstrip("0") or "0"
    fraction = fraction.rstrip("0").ljust(_DIGITS[currency], "0")
    sign = "-" if amount.startswith("-") and (whole != "0" or fraction.strip("0")) else ""
    return sign + whole + ("." + fraction if fraction else "")
