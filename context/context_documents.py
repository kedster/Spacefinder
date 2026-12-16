"""Use the existing local PDF/Word engine with no automatic ownership inference."""
EXTENSIONS={'.pdf','.docx','.docm','.dotx','.dotm'}
def extract(path):
 try:
  from context_document_engine import pdf, word
 except ImportError as exc:
  raise ValueError("PDF and Word content needs PyMuPDF and pypdf. Install the SpaceFinder readers and retry.") from exc
 r=pdf(path,[]) if path.suffix.lower()=='.pdf' else word(path)
 for x in r['metadata']+r['visible']:
  yield dict(field=x['key'],value=x['value'],source=x['source'],kind=x.get('type','text'))
 for x in r['warnings']:
  yield dict(field='Extraction note',value=x,source='extractor status',kind='warning')
