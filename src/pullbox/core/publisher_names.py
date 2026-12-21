"""Exact, reviewed publishing labels. Do not infer ownership from punctuation."""

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass, field


def label(value: str) -> str:
    return " ".join(value.split())


def key(value: str) -> str:
    return unicodedata.normalize("NFC", label(value)).casefold()


# Preferred labels and exact alternatives. The catalog pairs were reviewed against
# shared series and start years; neither title overlap nor suffixes are runtime rules.
_PUBLISHERS = {
    "12 Gauge Comics": ("12-Gauge Comics",),
    "3-D Zone": ("The 3-D Zone",),
    "A-Plus Comics": ("A-Plus",),
    "Aardvark-Vanaheim": ("Aardvark",),
    "Ablaze Publishing": ("Ablaze",),
    "AC Comics": ("AC",),
    "Academic Industries": ("Academic Industries, Inc",),
    "Academy Comics Ltd.": ("Academy Comics Ltd",),
    "Achterbahn Verlag": ("Achterbahn",),
    "Action Lab Comics": ("Action Lab",),
    "AdHouse Books": (),
    "AfterShock Comics": ("AfterShock",),
    "AHOY Comics": (),
    "Alan Class Comics": ("Alan Class",),
    "Alterna Comics": ("Alterna",),
    "Andrews McMeel Publishing": ("Andrews McMeel",),
    "Arcana Studio": ("Arcana",),
    "Archie Comics": ("Archie",),
    "Arédit-Artima": ("Arédit - Artima",),
    "Arnoldo Mondadori Editore": ("Mondadori",),
    "Aspen MLT": ("Aspen",),
    "Avery Hill Publishing": ("Avery Hill",),
    "AWA Studios": ("AWA Studios [Artists Writers & Artisans]",),
    "Awesome Comics": ("Awesome",),
    "Bad Idea Comics": ("Bad Idea",),
    "Bamboo Édition": ("Bamboo",),
    "Blank Slate Books": ("Blank Slate",),
    "Bloomsbury Publishing": ("Bloomsbury",),
    "Blue Juice Comics": ("Blue Juice",),
    "Blue Ocean Entertainment": ("Blue Ocean",),
    "BOOM! Studios": (),
    "Brainstorm Comics": ("Brainstorm",),
    "Caliber Comics": ("Caliber Press",),
    "Castle Rain Entertainment": ("Castle Rain",),
    "CBG Comics": ("CBG",),
    "CentriPress": (),
    "Chapterhouse Comics Group": ("Chapterhouse Comics",),
    "CrossGen": (),
    "Crusade Comics": ("Crusade",),
    "D.C. Thomson & Co.": ("D.C. Thomson",),
    "D.S. Publishing": ("D. S. Publishing",),
    "Darby Pop Publishing": ("Darby Pop",),
    "Dark Horse Comics": ("Dark Horse",),
    "DC Comics": ("DC",),
    "Devil's Due Publishing": ("Devil's Due",),
    "Digital Manga Publishing": ("Digital Manga, Inc.",),
    "Dork Storm Press": ("Dork Storm",),
    "Dren Productions": ("Dren Productions LLC",),
    "DrMaster Publications": ("DrMaster Publications Inc.",),
    "Ediciones Zinco": ("Zinco",),
    "Éditions Carabas": ("Editions Carabas",),
    "Éditions Glénat": ("Glénat",),
    "Éditions IMHO": ("Editions IMHO",),
    "Éditions Sandawe": ("Sandawe",),
    "Éditions Vaillant": ("Editions Vaillant",),
    "Editora JBC": ("JBC",),
    "Egmont Ehapa Verlag": ("Egmont Ehapa",),
    "Fantasy General Comics": ("Fantasy General",),
    "Fawcett Publications": ("Fawcett",),
    "Felix Comics, Inc.": ("Felix Comics Inc.",),
    "Fireman Press": ("Fireman Press LTD.",),
    "First Second Books": ("First Second",),
    "Frank Miller Presents": ("Frank Miller Presents LLC",),
    "Geisha Éditions": ("Geisha Editions",),
    "Gestalt Comics": ("Gestalt",),
    "Gilberton Publications": ("Gilberton",),
    "Greater Mercury Comics": ("Greater Mercury",),
    "GT Labs": ("G.T. Labs",),
    "Hodder & Stoughton": ("Hodder & Stoughton Ltd",),
    "Huber Editions": ("Huber",),
    "IDW Publishing": ("IDW",),
    "Image Comics": ("Image",),
    "It's Alive Press": ("It's Alive",),
    "Jademan Comics": ("Jademan",),
    "JuniorPress BV": ("Juniorpress",),
    "Ken Pierce, Inc.": ("Ken Pierce Inc.",),
    "Kickstart Comics": ("Kickstart Comics Inc.",),
    "King Features Syndicate": ("King Features",),
    "Kirby Publishing Company": ("Kirby Publishing Co.",),
    "Kitchen Sink Press": ("Kitchen Sink",),
    "Kodansha": ("講談社 [Kōdansha]",),
    "Kodansha Comics USA": ("Kodansha USA",),
    "Koralle Verlag": ("Koralle",),
    "L. Miller & Son": ("L. Miller & Son, Ltd",),
    "Legendary Comics": ("Legendary",),
    "Lehning Verlag": ("Lehning",),
    "Lion Forge Comics": ("Lion Forge",),
    "Little, Brown & Co.": ("Little, Brown",),
    "Marsupial Editora": ("Marsupial",),
    "Marvel Comics": ("Marvel",),
    "MU Press": (),
    "Narwain Publishing": ("Narwain",),
    "Night Wynd Enterprises": ("Night Wynd",),
    "Nooit Gedacht": ("Nooit Gedacht [Nooitgedacht]",),
    "Now Comics": ("Now",),
    "Nuance, Inc.": ("Nuance, Inc",),
    "Pantheon Books": ("Pantheon",),
    "Parents' Magazine Press": ("Parents Magazine Press",),
    "Penny-Farthing Press": ("Penny Farthing",),
    "PictureBox": (),
    "Pines Publishing": ("Pines",),
    "Platinum Studios Comics": ("Platinum Studios",),
    "Polystyle Publications": ("Polystyle",),
    "Print Mint": ("The Print Mint Inc",),
    "Purrsia Press": ("Purrsia",),
    "Rabén & Sjögren": ("Raben & Sjögren",),
    "Radical Publishing": ("Radical Comics",),
    "Red 5 Comics": ("Red 5 Comics, Ltd.",),
    "Salleck Publications": ("Salleck",),
    "Shogakukan": ("小学館 [Shogakukan]",),
    "Shueisha": ("集英社 [Shueisha]",),
    "Silvester Strips": ("Silvester",),
    "SLG Publishing": ("Slave Labor",),
    "St. John Publishing Co.": ("St. John",),
    "Star Reach Publications": ("Star*Reach",),
    "Street & Smith": ("Street and Smith",),
    "Superior Publishers Limited": ("Superior",),
    "The Comix Company": ("Comix Company",),
    "Titan Comics": ("Titan",),
    "TKO Studios": ("TKO",),
    "Topps Comics": ("Topps",),
    "Trident Comics": ("Trident",),
    "UDON Comics": ("UDON",),
    "Uitgeverij Bee Dee": ("Bee Dee",),
    "Uitgeverij Daedalus": ("Daedalus",),
    "Uitgeverij XTRA": ("XTRA",),
    "Vagabond Press": ("Vagabond Press, Inc",),
    "Valiant Entertainment": ("DMG/Valiant Entertainment",),
    "Vault Comics": ("Vault",),
    "Verlag Schreiber & Leser": ("Schreiber & Leser",),
    "Vital Publications": ("Vital Publications, Inc.",),
    "W. T. Grant": ("W.T. Grant",),
    "WaRP Graphics": (),
    "Western Publishing": ("Western",),
    "Zauberstern Comics": ("Zauberstern",),
    "Zenescope Entertainment": ("Zenescope",),
}
STANDARD_ALIASES = {alias: full for full, aliases in _PUBLISHERS.items() for alias in aliases}
BUILTINS = {
    key(spelling): full
    for full, alternatives in _PUBLISHERS.items()
    for spelling in (full, *alternatives)
}
_COMPOUNDS = {
    "dc comics - vertigo": ("DC Comics", "Vertigo"),
    "marvel comics - max": ("Marvel Comics", "MAX"),
    "boom! - archaia": ("BOOM! Studios", "Archaia"),
}
# Only explicit imprint fields use these aliases. A matching brand or a
# publisher of the same name is not evidence of an imprint relationship.
_IMPRINT_NAMES = {
    ("BOOM! Studios", "Archaia"): (),
    ("Dark Horse Comics", "Curious Objects"): (),
    ("DC Comics", "DC Black Label"): ("Black Label",),
    ("DC Comics", "Vertigo"): ("Vertigo Comics", "DC Vertigo"),
    ("IDW Publishing", "Top Shelf Productions"): (),
    ("Marvel Comics", "MAX"): ("MAX Comics",),
}
_IMPRINTS = {
    (key(parent), key(spelling)): name
    for (parent, name), aliases in _IMPRINT_NAMES.items()
    for spelling in (name, *aliases)
}
_IMPRINTS.update({(key(parent), token): name for token, (parent, name) in _COMPOUNDS.items()})


@dataclass(frozen=True)
class PublisherNames:
    aliases: Mapping[str, str] = field(default_factory=dict)

    def split(self, name: str) -> tuple[str, str | None]:
        token = key(name)
        if token in _COMPOUNDS:
            return _COMPOUNDS[token]
        # A saved local choice can predate the addition of a standard spelling.
        return self.aliases.get(token) or BUILTINS.get(token) or label(name), None

    def same(self, left: str, right: str) -> bool:
        return key(self.split(left)[0]) == key(self.split(right)[0])

    def standard_imprint(self, publisher: str, value: str) -> str | None:
        return _IMPRINTS.get((key(self.split(publisher)[0]), key(value)))

    def imprint(self, publisher: str, value: str) -> str:
        return self.standard_imprint(publisher, value) or label(value)
