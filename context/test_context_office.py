import pathlib
import tempfile
import unittest
import zipfile
from unittest.mock import patch

from context_office import EXTENSIONS, extract

BASE = 'http://schemas.openxmlformats.org/'
PKG_REL = BASE + 'package/2006/relationships'
DOC_REL = BASE + 'officeDocument/2006/relationships'
SP = BASE + 'spreadsheetml/2006/main'
PPT = BASE + 'presentationml/2006/main'
DRAW = BASE + 'drawingml/2006/main'

class OfficeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = pathlib.Path(self.tmp.name)

    def archive(self, suffix, entries):
        path = self.root / ('test' + suffix)
        with zipfile.ZipFile(path, 'w') as z:
            for key, value in entries.items():
                z.writestr(key, value)
        return path

    def test_excel_observes_formula_cache_shared_string_and_custom_metadata(self):
        p = self.archive('.xlsm', {
          'xl/workbook.xml': f'<workbook xmlns="{SP}" xmlns:r="{DOC_REL}"><sheets><sheet name="Totals" r:id="rId1"/></sheets></workbook>',
          'xl/_rels/workbook.xml.rels': f'<Relationships xmlns="{PKG_REL}"><Relationship Id="rId1" Type="{DOC_REL}/worksheet" Target="worksheets/sheet2.xml"/><Relationship Id="rId3" Type="{DOC_REL}/externalLink" TargetMode="External" Target="https://invalid.test"/></Relationships>',
          'xl/worksheets/sheet2.xml': f'<worksheet xmlns="{SP}"><sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1"><f>SUM(1,2)</f><v>3</v></c><c r="C1"><f>NOW()</f></c></row><row r="2"><c r="A2" t="inlineStr"><is><t>Visible</t></is></c></row></sheetData></worksheet>',
          'xl/sharedStrings.xml': f'<sst xmlns="{SP}"><si><r><t>Total</t></r><r><t> amount</t></r></si></sst>',
          'docProps/custom.xml': '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties"><property name="Project ID"><lpwstr xmlns="urn:word">300</lpwstr></property></Properties>',
          'xl/vbaProject.bin': b'must not read',
        })
        got = extract(p)
        for k, v in [('sheet_name', 'Totals'), ('cell_value', 'Total amount'), ('cell_formula', 'SUM(1,2)'), ('cell_cached_value', '3'), ('cell_formula', 'NOW()'), ('cell_value','Visible'), ('Project ID','300')]:
            self.assertIn((k, v), [(x['field'], x['value']) for x in got])
        self.assertTrue(all('B1' in x['source'] for x in got if x['value'] in ('3', 'SUM(1,2)')))
        self.assertNotIn(('cell_cached_value', ''), [(x['field'], x['value']) for x in got])

    def test_powerpoint_follows_presentation_order_and_local_notes_relation(self):
        p = self.archive('.pptx', {
          'ppt/presentation.xml': f'<p:presentation xmlns:p="{PPT}" xmlns:r="{DOC_REL}"><p:sldIdLst><p:sldId id="256" r:id="rId4"/></p:sldIdLst></p:presentation>',
          'ppt/_rels/presentation.xml.rels': f'<Relationships xmlns="{PKG_REL}"><Relationship Id="rId4" Type="{DOC_REL}/slide" Target="slides/slide9.xml"/></Relationships>',
          'ppt/slides/slide9.xml': f'<p:sld xmlns:p="{PPT}" xmlns:a="{DRAW}"><a:p><a:r><a:t>First </a:t></a:r><a:r><a:t>slide</a:t></a:r></a:p></p:sld>',
          'ppt/slides/_rels/slide9.xml.rels': f'<Relationships xmlns="{PKG_REL}"><Relationship Id="rId2" Type="{DOC_REL}/notesSlide" Target="../notesSlides/notesSlide2.xml"/></Relationships>',
          'ppt/notesSlides/notesSlide2.xml': f'<p:notes xmlns:p="{PPT}" xmlns:a="{DRAW}"><p:sp><a:p><a:r><a:t>Speaker detail</a:t></a:r></a:p></p:sp><p:sp><p:nvSpPr><p:nvPr><p:ph type="sldNum"/></p:nvPr></p:nvSpPr><a:p><a:t>9</a:t></a:p></p:sp></p:notes>'
        })
        got = extract(p)
        self.assertIn(('slide_text','First slide'), [(x['field'],x['value']) for x in got])
        self.assertIn(('speaker_note','Speaker detail'), [(x['field'],x['value']) for x in got])
        self.assertNotIn(('speaker_note','9'), [(x['field'],x['value']) for x in got])
        self.assertTrue(all('slide:1' in x['source'] for x in got))

    def test_csv_quoted_newline_and_position(self):
        p = self.root / 'test.csv'
        p.write_bytes(b'Name,Note\r\nAda,"first\r\nsecond"\r\n')
        got = extract(p)
        self.assertEqual(got[-1]['value'], 'first\r\nsecond')
        self.assertIn('row:2', got[-1]['source'])
        self.assertIn('column:2', got[-1]['source'])

    def test_text_utf16_and_html_no_active_content(self):
        p = self.root / 'test.txt'
        p.write_text('label: \u03c0', encoding='utf-16')
        self.assertEqual(extract(p)[0]['value'], 'label: \u03c0')
        p = self.root / 'test.html'
        p.write_text('<html><head><title>Title</title></head><body><script>ignore()</script><style>.ignore</style><p>Visible &amp; searchable</p><iframe src="https://invalid.test">hidden fallback</iframe></body></html>', encoding='utf-8')
        got = extract(p)
        values = [x['value'] for x in got]
        self.assertIn('Title', values)
        self.assertIn('Visible & searchable', values)
        self.assertNotIn('ignore()', ''.join(values))
        self.assertNotIn('hidden fallback', ''.join(values))

    def test_dangerous_xml_declarations_rejected(self):
        p = self.archive('.xlsx', {'xl/workbook.xml':'<!DOCTYPE workbook [<!ENTITY x SYSTEM "https://invalid.test">]><workbook>&x;</workbook>'})
        with self.assertRaisesRegex(ValueError, 'declaration'):
            extract(p)

    def test_missing_legacy_dependency_is_explicit(self):
        p = self.root / 'test.xls'
        p.write_bytes(b'\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1' + b'\0'*20)
        with patch.dict('sys.modules', {'xlrd':None}):
            with self.assertRaisesRegex(ValueError, 'xlrd'):
                extract(p)

    def test_empty_and_plain_binary_handling(self):
        p = self.root / 'test.txt'
        p.write_bytes(b'')
        self.assertEqual(extract(p), [])
        p.write_bytes(b'a\x00\xff\x00\x08')
        with self.assertRaises(ValueError):
            extract(p)

    def test_utf32_little_endian_and_budget(self):
        p = self.root / 'test.txt'
        p.write_bytes(b'\xff\xfe\x00\x00' + 'line'.encode('utf-32le'))
        self.assertEqual(extract(p)[0]['value'], 'line')
        with patch('context_office.MAX_RECORDS', 1):
            p.write_text('first\nsecond', encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'observation budget'):
                extract(p)

    def test_archive_skips_external_typed_sheet_and_checks_unsafe_reference(self):
        entries = {
          'xl/workbook.xml': f'<workbook xmlns="{SP}" xmlns:r="{DOC_REL}"><sheets><sheet name="External" r:id="rId1"/></sheets></workbook>',
          'xl/_rels/workbook.xml.rels': f'<Relationships xmlns="{PKG_REL}"><Relationship Id="rId1" Type="{DOC_REL}/worksheet" TargetMode="External" Target="https://invalid.test"/></Relationships>',
        }
        self.assertTrue(any(row['field']=='coverage_note' for row in extract(self.archive('.xlsx', entries))))
        entries['xl/_rels/workbook.xml.rels'] = entries['xl/_rels/workbook.xml.rels'].replace('TargetMode="External" ', '')
        with self.assertRaisesRegex(ValueError, 'unsafe'):
            extract(self.archive('.xlsx', entries))
\
\
    def test_spreadsheetml_xml_in_xls_preserves_sparse_positions_and_formula(self):
        p = self.root / 'xml-book.xls'
        p.write_text('''<?xml version="1.0"?>
<Workbook xmlns="urn:schemas-microsoft-com:office:spreadsheet"
 xmlns:ss="urn:schemas-microsoft-com:office:spreadsheet"
 xmlns:o="urn:schemas-microsoft-com:office:office">
 <o:DocumentProperties><o:Title>Legacy XML</o:Title></o:DocumentProperties>
 <Worksheet ss:Name="Score"><Table><Row ss:Index="6">
 <Cell ss:Index="3" ss:Formula="=SUM(R[-2]C:R[-1]C)" ss:MergeAcross="1"><Data ss:Type="Number">7</Data></Cell>
 <Cell><Data ss:Type="String">Next</Data></Cell></Row></Table></Worksheet>
</Workbook>''', encoding='utf-8')
        got = extract(p)
        triples = {(x['field'], x['value'], x['source'].split(':')[-1]) for x in got}
        self.assertIn(('cell_formula', '=SUM(R[-2]C:R[-1]C)', 'C6'), triples)
        self.assertIn(('cell_cached_value', '7', 'C6'), triples)
        self.assertIn(('cell_value', 'Next', 'E6'), triples)
        self.assertIn(('Title', 'Legacy XML'), {(x['field'], x['value']) for x in got})

if __name__ == '__main__':
    unittest.main()
