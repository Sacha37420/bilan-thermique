"""Lot 21 (refonte) — IA documentaire sur le compte de l'utilisateur : XML DPE sans IA, contrôles, validation.
L'extraction par l'IA du lab (chantier modal-ia) est dans test_ia_du_lab.py."""

from django.test import TestCase

from .. import documents

DPE_XML = b'''<?xml version="1.0" encoding="UTF-8"?>
<dpe><logement><caracteristique_generale><annee_construction>1978</annee_construction>
<surface_habitable_logement>92,5</surface_habitable_logement></caracteristique_generale>
<enveloppe><mur_collection>
<mur><donnee_entree><surface_paroi_opaque>40</surface_paroi_opaque></donnee_entree><donnee_intermediaire><umur>0.5</umur></donnee_intermediaire></mur>
<mur><donnee_entree><surface_paroi_opaque>60</surface_paroi_opaque></donnee_entree><donnee_intermediaire><umur>1.0</umur></donnee_intermediaire></mur>
</mur_collection></enveloppe>
<sortie><ep_conso><classe_bilan_dpe>E</classe_bilan_dpe><ep_conso_5_usages_m2>301</ep_conso_5_usages_m2></ep_conso></sortie>
</logement></dpe>'''
AUDIT = ("AUDIT ÉNERGÉTIQUE — Maison des Tilleuls\nLes murs ont une résistance faible : coefficient U des murs mesuré à "
         "1,35 W/m².K selon le relevé.\nMenuiseries : double vitrage, Uw = 2,8 W/m².K, posées en 1998.\n"
         "Ventilation : VMC simple flux autoréglable.")


def minimal_pdf(text):
    """PDF d'une page avec du texte extractible (Helvetica), construit à la main."""
    stream = f'BT /F1 11 Tf 40 760 Td ({text}) Tj ET'.encode('latin-1')
    objs = [b'<< /Type /Catalog /Pages 2 0 R >>', b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>',
            b'<< /Length ' + str(len(stream)).encode() + b' >>\nstream\n' + stream + b'\nendstream',
            b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    out, offsets = b'%PDF-1.4\n', []
    for i, o in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f'{i} 0 obj\n'.encode() + o + b'\nendobj\n'
    xref = len(out)
    out += f'xref\n0 {len(objs) + 1}\n0000000000 65535 f \n'.encode()
    out += b''.join(f'{o:010d} 00000 n \n'.encode() for o in offsets)
    out += f'trailer << /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF'.encode()
    return out


class LocalReadingTest(TestCase):
    def test_dpe_xml_read_without_ai(self):
        rows = {k: v for k, v, _ in documents.parse_dpe_xml(DPE_XML)}
        self.assertEqual(rows['identite.annee_construction'], 1978)
        self.assertEqual(rows['identite.surface_m2'], 92.5)
        self.assertEqual(rows['mur.u'], 0.8)  # (40×0,5 + 60×1,0) / 100
        self.assertEqual(rows['dpe.etiquette'], 'E')

    def test_xml_entities_refused(self):
        with self.assertRaises(documents.DocumentError):
            documents.parse_dpe_xml(b'<?xml version="1.0"?><!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>')

    def test_xml_dtd_refused_anywhere_and_in_utf16(self):
        """Nuit sécurité du 2026-12-18 : la déclaration ne se cache ni derrière un long commentaire ni en UTF-16."""
        dtd = '<!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>'
        for data in (('<?xml version="1.0"?><!--' + 'x' * 6000 + '-->' + dtd).encode(),
                     ('<?xml version="1.0" encoding="UTF-16"?>' + dtd).encode('utf-16')):
            with self.subTest(taille=len(data)), self.assertRaises(documents.DocumentError):
                documents.parse_dpe_xml(data)
        self.assertTrue(documents.parse_dpe_xml(DPE_XML))     # un XML DPE ordinaire reste lu

    def test_pdf_text_extracted_locally(self):
        pages = documents.pdf_pages(minimal_pdf('Uw = 2,8 W/m2.K double vitrage'))
        self.assertIn('Uw = 2,8', pages[0])
        with self.assertRaises(documents.DocumentError):
            documents.pdf_pages(b'%PDF-1.4 casse')

    def test_checks(self):
        pages = [AUDIT]
        self.assertEqual(documents.check('mur.u', 1.35, 1, 'coefficient U des murs mesuré à 1,35', pages, {})[1], 'ok')
        self.assertEqual(documents.check('mur.u', 1.35, 1, 'texte qui n’existe pas', pages, {})[1], 'extrait_introuvable')
        self.assertEqual(documents.check('mur.u', 40, 1, 'coefficient U des murs', pages, {})[1], 'hors_plage')
        self.assertEqual(documents.check('cle.pirate', 1, 1, 'x', pages, {})[1], 'cle_inconnue')
        chk = documents.check('baies.uw', 2.8, 1, 'Uw = 2,8 W/m².K', pages, {'baies.vitrage': 'triple'})
        self.assertEqual(chk[1], 'incoherent')


