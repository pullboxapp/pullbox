"""Offline ISO 3166-1 codes for the Series country, independent of language and currency."""

from unicodedata import normalize

# Alpha-2 (IANA tzdata iso3166.tab) and alpha-3 (UN M49 crosswalk):
# https://unstats.un.org/unsd/methodology/m49/overview/
# Short English display names, then accepted aliases. No historical successors.
_COUNTRIES = """\
AD AND|Andorra
AE ARE|United Arab Emirates
AF AFG|Afghanistan
AG ATG|Antigua and Barbuda
AI AIA|Anguilla
AL ALB|Albania
AM ARM|Armenia
AO AGO|Angola
AQ ATA|Antarctica
AR ARG|Argentina
AS ASM|American Samoa
AT AUT|Austria
AU AUS|Australia
AW ABW|Aruba
AX ALA|Åland Islands
AZ AZE|Azerbaijan
BA BIH|Bosnia and Herzegovina
BB BRB|Barbados
BD BGD|Bangladesh
BE BEL|Belgium
BF BFA|Burkina Faso
BG BGR|Bulgaria
BH BHR|Bahrain
BI BDI|Burundi
BJ BEN|Benin
BL BLM|Saint Barthélemy
BM BMU|Bermuda
BN BRN|Brunei|Brunei Darussalam
BO BOL|Bolivia|Bolivia (Plurinational State of)
BQ BES|Caribbean Netherlands|Bonaire, Sint Eustatius and Saba
BR BRA|Brazil
BS BHS|Bahamas
BT BTN|Bhutan
BV BVT|Bouvet Island
BW BWA|Botswana
BY BLR|Belarus
BZ BLZ|Belize
CA CAN|Canada
CC CCK|Cocos (Keeling) Islands
CD COD|Congo - Kinshasa|DR Congo|Democratic Republic of the Congo
CF CAF|Central African Republic
CG COG|Congo - Brazzaville|Republic of the Congo
CH CHE|Switzerland
CI CIV|Côte d'Ivoire|Ivory Coast
CK COK|Cook Islands
CL CHL|Chile
CM CMR|Cameroon
CN CHN|China
CO COL|Colombia
CR CRI|Costa Rica
CU CUB|Cuba
CV CPV|Cape Verde|Cabo Verde
CW CUW|Curaçao
CX CXR|Christmas Island
CY CYP|Cyprus
CZ CZE|Czechia|Czech Republic
DE DEU|Germany|Deutschland
DJ DJI|Djibouti
DK DNK|Denmark
DM DMA|Dominica
DO DOM|Dominican Republic
DZ DZA|Algeria
EC ECU|Ecuador
EE EST|Estonia
EG EGY|Egypt
EH ESH|Western Sahara
ER ERI|Eritrea
ES ESP|Spain
ET ETH|Ethiopia
FI FIN|Finland
FJ FJI|Fiji
FK FLK|Falkland Islands|Falkland Islands (Malvinas)
FM FSM|Micronesia|Micronesia (Federated States of)
FO FRO|Faroe Islands
FR FRA|France
GA GAB|Gabon
GB GBR|United Kingdom|UK|U.K.|United Kingdom of Great Britain and Northern Ireland
GD GRD|Grenada
GE GEO|Georgia
GF GUF|French Guiana
GG GGY|Guernsey
GH GHA|Ghana
GI GIB|Gibraltar
GL GRL|Greenland
GM GMB|Gambia
GN GIN|Guinea
GP GLP|Guadeloupe
GQ GNQ|Equatorial Guinea
GR GRC|Greece
GS SGS|South Georgia and South Sandwich Islands|South Georgia and the South Sandwich Islands
GT GTM|Guatemala
GU GUM|Guam
GW GNB|Guinea-Bissau
GY GUY|Guyana
HK HKG|Hong Kong SAR China|Hong Kong
HM HMD|Heard and McDonald Islands|Heard Island and McDonald Islands
HN HND|Honduras
HR HRV|Croatia
HT HTI|Haiti
HU HUN|Hungary
ID IDN|Indonesia
IE IRL|Ireland
IL ISR|Israel
IM IMN|Isle of Man
IN IND|India
IO IOT|British Indian Ocean Territory
IQ IRQ|Iraq
IR IRN|Iran|Iran (Islamic Republic of)
IS ISL|Iceland
IT ITA|Italy
JE JEY|Jersey
JM JAM|Jamaica
JO JOR|Jordan
JP JPN|Japan
KE KEN|Kenya
KG KGZ|Kyrgyzstan
KH KHM|Cambodia
KI KIR|Kiribati
KM COM|Comoros
KN KNA|Saint Kitts and Nevis
KP PRK|North Korea|Democratic People's Republic of Korea
KR KOR|South Korea|Republic of Korea|Korea, Republic of
KW KWT|Kuwait
KY CYM|Cayman Islands
KZ KAZ|Kazakhstan
LA LAO|Laos|Lao People's Democratic Republic
LB LBN|Lebanon
LC LCA|Saint Lucia
LI LIE|Liechtenstein
LK LKA|Sri Lanka
LR LBR|Liberia
LS LSO|Lesotho
LT LTU|Lithuania
LU LUX|Luxembourg
LV LVA|Latvia
LY LBY|Libya
MA MAR|Morocco
MC MCO|Monaco
MD MDA|Moldova|Republic of Moldova
ME MNE|Montenegro
MF MAF|Saint Martin|Saint Martin (French part)
MG MDG|Madagascar
MH MHL|Marshall Islands
MK MKD|North Macedonia
ML MLI|Mali
MM MMR|Myanmar (Burma)|Myanmar
MN MNG|Mongolia
MO MAC|Macao SAR China|Macao|Macau
MP MNP|Northern Mariana Islands
MQ MTQ|Martinique
MR MRT|Mauritania
MS MSR|Montserrat
MT MLT|Malta
MU MUS|Mauritius
MV MDV|Maldives
MW MWI|Malawi
MX MEX|Mexico
MY MYS|Malaysia
MZ MOZ|Mozambique
NA NAM|Namibia
NC NCL|New Caledonia
NE NER|Niger
NF NFK|Norfolk Island
NG NGA|Nigeria
NI NIC|Nicaragua
NL NLD|Netherlands|Netherlands (Kingdom of the)
NO NOR|Norway
NP NPL|Nepal
NR NRU|Nauru
NU NIU|Niue
NZ NZL|New Zealand
OM OMN|Oman
PA PAN|Panama
PE PER|Peru
PF PYF|French Polynesia
PG PNG|Papua New Guinea
PH PHL|Philippines
PK PAK|Pakistan
PL POL|Poland
PM SPM|Saint Pierre and Miquelon
PN PCN|Pitcairn Islands
PR PRI|Puerto Rico
PS PSE|Palestinian Territories|State of Palestine
PT PRT|Portugal
PW PLW|Palau
PY PRY|Paraguay
QA QAT|Qatar
RE REU|Réunion
RO ROU|Romania
RS SRB|Serbia
RU RUS|Russia|Russian Federation
RW RWA|Rwanda
SA SAU|Saudi Arabia
SB SLB|Solomon Islands
SC SYC|Seychelles
SD SDN|Sudan
SE SWE|Sweden
SG SGP|Singapore
SH SHN|Saint Helena|Saint Helena, Ascension and Tristan da Cunha
SI SVN|Slovenia
SJ SJM|Svalbard and Jan Mayen
SK SVK|Slovakia
SL SLE|Sierra Leone
SM SMR|San Marino
SN SEN|Senegal
SO SOM|Somalia
SR SUR|Suriname
SS SSD|South Sudan
ST STP|São Tomé and Príncipe
SV SLV|El Salvador
SX SXM|Sint Maarten|Sint Maarten (Dutch part)
SY SYR|Syria|Syrian Arab Republic
SZ SWZ|Eswatini
TC TCA|Turks and Caicos Islands
TD TCD|Chad
TF ATF|French Southern Territories
TG TGO|Togo
TH THA|Thailand
TJ TJK|Tajikistan
TK TKL|Tokelau
TL TLS|Timor-Leste
TM TKM|Turkmenistan
TN TUN|Tunisia
TO TON|Tonga
TR TUR|Türkiye|Turkey
TT TTO|Trinidad and Tobago
TV TUV|Tuvalu
TW TWN|Taiwan
TZ TZA|Tanzania|United Republic of Tanzania
UA UKR|Ukraine
UG UGA|Uganda
UM UMI|U.S. Outlying Islands|United States Minor Outlying Islands
US USA|United States|U.S.|U.S.A.|United States of America
UY URY|Uruguay
UZ UZB|Uzbekistan
VA VAT|Vatican City|Holy See
VC VCT|Saint Vincent and Grenadines|Saint Vincent and the Grenadines
VE VEN|Venezuela|Venezuela (Bolivarian Republic of)
VG VGB|British Virgin Islands
VI VIR|U.S. Virgin Islands|United States Virgin Islands
VN VNM|Vietnam|Viet Nam
VU VUT|Vanuatu
WF WLF|Wallis and Futuna
WS WSM|Samoa
YE YEM|Yemen
YT MYT|Mayotte
ZA ZAF|South Africa
ZM ZMB|Zambia
ZW ZWE|Zimbabwe
"""


def _key(text: str) -> str:
    return " ".join(normalize("NFC", text).casefold().replace("\u2019", "'").split()).replace(
        " & ", " and "
    )


_CODES: dict[str, str] = {}
_NAMES: dict[str, str] = {}
COUNTRY_ALIASES: dict[str, tuple[str, ...]] = {}
for _row in _COUNTRIES.splitlines():
    _codes, _name, *_aliases = _row.split("|")
    _code, _alpha3 = _codes.split()
    _NAMES[_code] = _name
    COUNTRY_ALIASES[_code] = (_alpha3, *_aliases)
    for _alias in (_code, _name, _alpha3, *_aliases):
        _CODES[_key(_alias)] = _code

COUNTRY_OPTIONS = tuple(
    (code, f"{code} - {name}") for code, name in sorted(_NAMES.items(), key=lambda entry: entry[1])
)


def country_code(value: object) -> str | None:
    """Accept a single exact code or name. Never infer a country from a locale."""
    if not isinstance(value, str) or len(value) > 255 or not value.isprintable():
        return None
    return _CODES.get(_key(value))
