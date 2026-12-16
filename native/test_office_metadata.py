import unittest, zipfile, tempfile
from pathlib import Path
from office_metadata import extract, validate_and_route, proposal_ok, CORE, CUSTOM
class GateTests(unittest.TestCase):
 def document(self,path,unknown=True):
  with zipfile.ZipFile(path,"w") as z:
   z.writestr("[Content_Types].xml",'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
   z.writestr("word/document.xml","not parsed")
   z.writestr("docProps/core.xml",f'<coreProperties xmlns="{CORE}" xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:creator>Example Author</dc:creator><lastModifiedBy>Example Editor</lastModifiedBy></coreProperties>')
   if unknown:
    z.writestr("docProps/custom.xml",f'<Properties xmlns="{CUSTOM}" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><property name="Connector voltage (UK)"><vt:lpwstr>230 V</vt:lpwstr></property></Properties>')
 def test_gate(self):
  with tempfile.TemporaryDirectory() as p:
   f=Path(p)/"example.docx";self.document(f)
   family,rows=extract(f)
   routed=validate_and_route(family,rows)
   self.assertEqual([r["mapping"] for r in routed[:2]],["creator","last_editor"])
   self.assertEqual(routed[-1]["gate"],"review")
   self.assertEqual(routed[-1]["value"],"230 V")
   self.assertEqual(routed[-1]["label"],"Connector voltage (UK)")
 def test_disguised_zip(self):
  with tempfile.TemporaryDirectory() as p:
   f=Path(p)/"fake.docx"
   with zipfile.ZipFile(f,"w") as z:z.writestr("docProps/core.xml","<notAnOfficeDocument/>")
   with self.assertRaises(ValueError):extract(f)
 def test_conflict_never_promotes(self):
  a={"member":"docProps/core.xml","namespace":CORE,"label":"lastModifiedBy","type":"text","value":"A"}
  rows=validate_and_route("office-word",[a,{**a,"value":"B"}])
  self.assertEqual([r["gate"] for r in rows],["conflict","conflict"])
 def test_windows_high_precision_time_is_valid_without_losing_raw_text(self):
  from office_metadata import DCT
  dt="2024-08-06T10:30:00.1234567Z"
  row={"member":"docProps/core.xml","namespace":DCT,"label":"created","type":"text","value":dt}
  result=validate_and_route("office-word",[row])[0]
  self.assertEqual(result["gate"],"known")
  self.assertEqual(result["value"],dt)
 def test_proposal_guard(self):
  self.assertTrue(proposal_ok({"id":"x","action":"new_term","term":"electricalVoltage"},["x"]))
  self.assertFalse(proposal_ok({"id":"x","action":"map_existing","term":"owner"},["x"]))
