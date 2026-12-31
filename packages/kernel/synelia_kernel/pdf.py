"""PDF texte minimal (A4, polices standard, sans dépendance) pour les documents remis à un tiers.

ponytail: Courier en chasse fixe, ni logo ni tableau tracé ; passer à une vraie bibliothèque
si une mise en page est demandée."""

from __future__ import annotations

import textwrap

_COLONNES = 92  # Courier 9 pt : 5,4 pt par signe, 497 pt utiles
_LIGNES_PAR_PAGE = 58


def _chaine(texte: str) -> bytes:
    # WinAnsi couvre le français ; un caractère hors jeu devient « ? » plutôt qu'une erreur.
    brut = texte.encode("cp1252", "replace")
    brut = brut.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")
    return b"(" + brut + b")"


def document(titre: str, lignes: list[str]) -> bytes:
    """Sortie déterministe : mêmes lignes, mêmes octets — l'empreinte a donc un sens."""
    corps: list[str] = []
    for ligne in lignes:
        for partie in ligne.splitlines() or [""]:
            corps += textwrap.wrap(partie, _COLONNES, subsequent_indent="  ") or [""]
    pages = [corps[i : i + _LIGNES_PAR_PAGE] for i in range(0, len(corps), _LIGNES_PAR_PAGE)]
    pages = pages or [[]]

    objets: list[bytes] = [
        b"<</Type/Catalog/Pages 2 0 R>>",
        b"<</Type/Pages/Kids[%s]/Count %d>>"
        % (b" ".join(b"%d 0 R" % (5 + 2 * i) for i in range(len(pages))), len(pages)),
        b"<</Type/Font/Subtype/Type1/BaseFont/Courier/Encoding/WinAnsiEncoding>>",
        b"<</Type/Font/Subtype/Type1/BaseFont/Helvetica-Bold/Encoding/WinAnsiEncoding>>",
    ]
    for i, page in enumerate(pages):
        flux = b"BT /F2 14 Tf 49 790 Td " + _chaine(titre) + b" Tj ET\n"
        flux += b"BT /F1 9 Tf 12 TL 49 760 Td\n"
        flux += b"".join(_chaine(ligne) + b" Tj T*\n" for ligne in page)
        flux += b"ET\nBT /F1 8 Tf 49 30 Td " + _chaine(f"Page {i + 1}/{len(pages)}") + b" Tj ET"
        objets += [
            b"<</Type/Page/Parent 2 0 R/MediaBox[0 0 595 842]"
            b"/Resources<</Font<</F1 3 0 R/F2 4 0 R>>>>/Contents %d 0 R>>" % (6 + 2 * i),
            b"<</Length %d>>stream\n%s\nendstream" % (len(flux), flux),
        ]

    sortie = b"%PDF-1.4\n"
    positions = []
    for n, objet in enumerate(objets, 1):
        positions.append(len(sortie))
        sortie += b"%d 0 obj\n%s\nendobj\n" % (n, objet)
    table = len(sortie)
    sortie += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objets) + 1)
    sortie += b"".join(b"%010d 00000 n \n" % p for p in positions)
    sortie += b"trailer\n<</Size %d/Root 1 0 R>>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objets) + 1,
        table,
    )
    return sortie
