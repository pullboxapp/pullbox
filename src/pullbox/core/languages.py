"""Shared, offline Series language registry. Not a country or title-language inference."""

# Library of Congress ISO 639-2 crosswalk (active alpha-2 entries, both alpha-3
# forms). First name is the UI label; subsequent names are exact input aliases.
# https://www.loc.gov/standards/iso639-2/ISO-639-2_utf-8.txt
_LANGUAGES = """\
aa aar|Afar
ab abk|Abkhazian
ae ave|Avestan
af afr|Afrikaans
ak aka|Akan
am amh|Amharic
an arg|Aragonese
ar ara|Arabic
as asm|Assamese
av ava|Avaric
ay aym|Aymara
az aze|Azerbaijani
ba bak|Bashkir
be bel|Belarusian
bg bul|Bulgarian
bi bis|Bislama
bm bam|Bambara
bn ben|Bengali
bo tib bod|Tibetan
br bre|Breton
bs bos|Bosnian
ca cat|Catalan|Valencian
ce che|Chechen
ch cha|Chamorro
co cos|Corsican
cr cre|Cree
cs cze ces|Czech
cu chu|Church Slavic|Old Slavonic|Church Slavonic|Old Bulgarian|Old Church Slavonic
cv chv|Chuvash
cy wel cym|Welsh
da dan|Danish
de ger deu|German|Deutsch
dv div|Divehi|Dhivehi|Maldivian
dz dzo|Dzongkha
ee ewe|Ewe
el gre ell|Greek|Modern Greek (1453-)
en eng|English
eo epo|Esperanto
es spa|Spanish|Castilian|Español
et est|Estonian
eu baq eus|Basque
fa per fas|Persian|Farsi
ff ful|Fulah
fi fin|Finnish
fj fij|Fijian
fo fao|Faroese
fr fre fra|French|Français
fy fry|Western Frisian
ga gle|Irish
gd gla|Scottish Gaelic|Gaelic
gl glg|Galician
gn grn|Guarani
gu guj|Gujarati
gv glv|Manx
ha hau|Hausa
he heb|Hebrew
hi hin|Hindi
ho hmo|Hiri Motu
hr hrv|Croatian
ht hat|Haitian|Haitian Creole
hu hun|Hungarian
hy arm hye|Armenian
hz her|Herero
ia ina|Interlingua|Interlingua (International Auxiliary Language Association)
id ind|Indonesian
ie ile|Interlingue|Occidental
ig ibo|Igbo
ii iii|Sichuan Yi|Nuosu
ik ipk|Inupiaq
io ido|Ido
is ice isl|Icelandic
it ita|Italian|Italiano
iu iku|Inuktitut
ja jpn|Japanese
jv jav|Javanese
ka geo kat|Georgian
kg kon|Kongo
ki kik|Kikuyu|Gikuyu
kj kua|Kuanyama|Kwanyama
kk kaz|Kazakh
kl kal|Kalaallisut|Greenlandic
km khm|Khmer|Central Khmer
kn kan|Kannada
ko kor|Korean
kr kau|Kanuri
ks kas|Kashmiri
ku kur|Kurdish
kv kom|Komi
kw cor|Cornish
ky kir|Kyrgyz|Kirghiz
la lat|Latin
lb ltz|Luxembourgish|Letzeburgesch
lg lug|Ganda
li lim|Limburgan|Limburger|Limburgish
ln lin|Lingala
lo lao|Lao
lt lit|Lithuanian
lu lub|Luba-Katanga
lv lav|Latvian
mg mlg|Malagasy
mh mah|Marshallese
mi mao mri|Maori
mk mac mkd|Macedonian
ml mal|Malayalam
mn mon|Mongolian
mr mar|Marathi
ms may msa|Malay
mt mlt|Maltese
my bur mya|Burmese
na nau|Nauru
nb nob|Norwegian Bokmål|Norwegian Bokmal
nd nde|North Ndebele
ne nep|Nepali
ng ndo|Ndonga
nl dut nld|Dutch|Flemish|Nederlands
nn nno|Norwegian Nynorsk
no nor|Norwegian
nr nbl|South Ndebele
nv nav|Navajo|Navaho
ny nya|Chichewa|Chewa|Nyanja
oc oci|Occitan|Occitan (post 1500)
oj oji|Ojibwa
om orm|Oromo
or ori|Odia|Oriya
os oss|Ossetian|Ossetic
pa pan|Punjabi|Panjabi
pi pli|Pali
pl pol|Polish
ps pus|Pashto|Pushto
pt por|Portuguese|Português
qu que|Quechua
rm roh|Romansh
rn run|Rundi
ro rum ron|Romanian|Moldavian|Moldovan
ru rus|Russian
rw kin|Kinyarwanda
sa san|Sanskrit
sc srd|Sardinian
sd snd|Sindhi
se sme|Northern Sami
sg sag|Sango
si sin|Sinhala|Sinhalese
sk slo slk|Slovak
sl slv|Slovenian
sm smo|Samoan
sn sna|Shona
so som|Somali
sq alb sqi|Albanian
sr srp|Serbian
ss ssw|Swati
st sot|Southern Sotho|Sotho, Southern
su sun|Sundanese
sv swe|Swedish
sw swa|Swahili
ta tam|Tamil
te tel|Telugu
tg tgk|Tajik
th tha|Thai
ti tir|Tigrinya
tk tuk|Turkmen
tl tgl|Tagalog
tn tsn|Tswana
to ton|Tongan|Tonga (Tonga Islands)
tr tur|Turkish
ts tso|Tsonga
tt tat|Tatar
tw twi|Twi
ty tah|Tahitian
ug uig|Uyghur|Uighur
uk ukr|Ukrainian
ur urd|Urdu
uz uzb|Uzbek
ve ven|Venda
vi vie|Vietnamese
vo vol|Volapük
wa wln|Walloon
wo wol|Wolof
xh xho|Xhosa
yi yid|Yiddish
yo yor|Yoruba
za zha|Zhuang|Chuang
zh chi zho|Chinese
zu zul|Zulu
"""

# Registered script and region subtags, excluding private-use ranges.
# https://www.iana.org/assignments/language-subtag-registry/language-subtag-registry
_REGIONS = (
    "AA AC AD AE AF AG AI AL AM AN AO AQ AR AS AT AU AW AX AZ BA BB BD BE BF BG BH BI "
    "BJ BL BM BN BO BQ BR BS BT BU BV BW BY BZ CA CC CD CF CG CH CI CK CL CM CN CO CP "
    "CQ CR CS CU CV CW CX CY CZ DD DE DG DJ DK DM DO DZ EA EC EE EG EH ER ES ET EU EZ "
    "FI FJ FK FM FO FR FX GA GB GD GE GF GG GH GI GL GM GN GP GQ GR GS GT GU GW GY HK "
    "HM HN HR HT HU IC ID IE IL IM IN IO IQ IR IS IT JE JM JO JP KE KG KH KI KM KN KP "
    "KR KW KY KZ LA LB LC LI LK LR LS LT LU LV LY MA MC MD ME MF MG MH MK ML MM MN MO "
    "MP MQ MR MS MT MU MV MW MX MY MZ NA NC NE NF NG NI NL NO NP NR NT NU NZ OM PA PE "
    "PF PG PH PK PL PM PN PR PS PT PW PY QA RE RO RS RU RW SA SB SC SD SE SG SH SI SJ "
    "SK SL SM SN SO SR SS ST SU SV SX SY SZ TA TC TD TF TG TH TJ TK TL TM TN TO TP TR "
    "TT TV TW TZ UA UG UM UN US UY UZ VA VC VE VG VI VN VU WF WS YD YE YT YU ZA ZM ZR "
    "ZW ZZ 001 002 003 005 009 011 013 014 015 017 018 019 021 029 030 034 035 039 053 "
    "054 057 061 142 143 145 150 151 154 155 202 419 "
)
_SCRIPTS = (
    "Adlm Afak Aghb Ahom Arab Aran Armi Armn Avst Bali Bamu Bass Batk Beng Berf Bhks "
    "Blis Bopo Brah Brai Bugi Buhd Cakm Cans Cari Cham Cher Chis Chrs Cirt Copt Cpmn "
    "Cprt Cyrl Cyrs Deva Diak Dogr Dsrt Dupl Egyd Egyh Egyp Elba Elym Ethi Gara Geok "
    "Geor Glag Gong Gonm Goth Gran Grek Gujr Gukh Guru Hanb Hang Hani Hano Hans Hant "
    "Hatr Hebr Hira Hluw Hmng Hmnp Hntl Hrkt Hung Inds Ital Jamo Java Jpan Jurc Kali "
    "Kana Kawi Khar Khmr Khoj Kitl Kits Knda Kore Kpel Krai Kthi Lana Laoo Latf Latg "
    "Latn Leke Lepc Limb Lina Linb Lisu Loma Lyci Lydi Mahj Maka Mand Mani Marc Maya "
    "Medf Mend Merc Mero Mlym Modi Mong Moon Mroo Mtei Mult Mymr Nagm Nand Narb Nbat "
    "Newa Nkdb Nkgb Nkoo Nshu Ogam Olck Onao Orkh Orya Osge Osma Ougr Palm Pauc Pcun "
    "Pelm Perm Phag Phli Phlp Phlv Phnx Piqd Plrd Prti Psin Ranj Rjng Rohg Roro Runr "
    "Samr Sara Sarb Saur Seal Sgnw Shaw Shrd Shui Sidd Sidt Sind Sinh Sogd Sogo Sora "
    "Soyo Sund Sunu Sylo Syrc Syre Syrj Syrn Tagb Takr Tale Talu Taml Tang Tavt Tayo "
    "Telu Teng Tfng Tglg Thaa Thai Tibt Tirh Tnsa Todr Tols Toto Tutg Ugar Vaii Visp "
    "Vith Wara Wcho Wole Xpeo Xsux Yezi Yiii Zanb Zinh Zmth Zsye Zsym Zxxx Zyyy Zzzz "
)
_REGIONS_SET = frozenset(_REGIONS.split())
_SCRIPTS_SET = frozenset(_SCRIPTS.split())


def _registry() -> tuple[dict[str, str], dict[str, str]]:
    names = {}
    aliases = {}
    for row in _LANGUAGES.splitlines():
        codes, *labels = row.split("|")
        short, *others = codes.split()
        names[short] = labels[0]
        for alias in (short, *others, *labels):
            aliases[alias.casefold()] = short
    return names, aliases


_NAMES, _ALIASES = _registry()
LANGUAGE_OPTIONS = tuple(
    (code, f"{code} - {name}") for code, name in sorted(_NAMES.items(), key=lambda entry: entry[1])
)


def language_code(value: str | None) -> str | None:
    """Accept an exact name/code or a code with a verified script and/or region."""
    if not value or len(value) > 100:
        return None
    text = value.strip().casefold()
    if text in _ALIASES:
        return _ALIASES[text]
    base, *parts = text.replace("_", "-").split("-")
    if not base.isascii() or not base.isalpha() or len(base) not in (2, 3):
        return None
    if parts and parts[0].title() in _SCRIPTS_SET:
        parts.pop(0)
    if parts and parts[0].upper() in _REGIONS_SET:
        parts.pop(0)
    return None if parts else _ALIASES.get(base)


def language_label(value: str) -> str:
    """Keep unrecognized text visible when a field needs manual review."""
    code = language_code(value)
    return f"{code} - {_NAMES[code]}" if code else value
